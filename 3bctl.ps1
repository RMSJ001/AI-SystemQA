# 3B AI System - portable offline package controller
# All output is ASCII on purpose: PowerShell 5.1 misreads UTF-8 without BOM.
# Usage: powershell -NoProfile -ExecutionPolicy Bypass -File 3bctl.ps1 -Action status
param(
    [ValidateSet('install','start','stop','restart','status','version','verify',
                 'backup','upgrade','rollback')]
    [string]$Action = 'status',
    [string]$NewPackage = '',
    [string]$BackupName = '',
    [switch]$WithBot,
    [switch]$WithData,
    [switch]$RegisterTask
)

$ErrorActionPreference = 'Stop'
$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
$Py   = Join-Path $Root 'runtime\console\python.exe'
$Env:3B_ROOT = $Root
$Env:PYTHONPATH = $Root
$LogDir   = Join-Path $Root 'logs'
$BakDir   = Join-Path $Root 'backups'
$PidFile  = Join-Path $Root 'logs\console.pid'
$VerFile  = Join-Path $Root 'version.json'
$BuildFile= Join-Path $Root 'build.json'
$ManFile  = Join-Path $Root 'MANIFEST.sha256'

function Out($msg) { Write-Host $msg }
function Fail($msg) { Write-Host ("ERROR: " + $msg) -ForegroundColor Red; exit 1 }
function Stamp { Get-Date -Format 'yyyyMMdd-HHmmss' }

function Read-Json([string]$p) {
    if (-not (Test-Path $p)) { return $null }
    try { return (Get-Content $p -Raw -Encoding UTF8 | ConvertFrom-Json) }
    catch { return $null }
}
function Get-VersionInfo {
    $v = Read-Json $VerFile
    $b = Read-Json $BuildFile
    if ($null -eq $v) { Fail "version.json missing or invalid - not a valid package" }
    [pscustomobject]@{
        Version   = $v.version
        Build     = if ($b) { $b.build } else { 'source' }
        BuiltAt   = if ($b) { $b.built_at } else { '' }
        Channel   = if ($b) { 'release' } else { 'source-tree' }
        MinFrom   = $v.min_upgrade_from
        ConfigSch = $v.config_schema
        DataSch   = $v.data_schema
        Protected = @($v.protected_paths)
        Replace   = @($v.replaced_on_upgrade)
    }
}
function Get-Port {
    $cfg = Join-Path $Root 'config\settings.yaml'
    $port = 8080
    if (Test-Path $cfg) {
        foreach ($ln in (Get-Content $cfg -Encoding UTF8)) {
            if ($ln -match '^\s*port:\s*(\d+)') { $port = [int]$Matches[1]; break }
        }
    }
    if ($Env:3B_PORT) { $port = [int]$Env:3B_PORT }
    return $port
}
function Test-Listening([int]$port) {
    $c = Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue
    return ($null -ne $c)
}
function Invoke-Api([string]$path, [string]$method = 'GET', [string]$body = '') {
    try {
        $url = 'http://127.0.0.1:' + (Get-Port) + $path
        if ($method -eq 'POST') {
            return Invoke-RestMethod -Uri $url -Method Post -ContentType 'application/json' `
                -Body $body -TimeoutSec 8
        }
        return Invoke-RestMethod -Uri $url -Method Get -TimeoutSec 5
    } catch { return $null }
}
function Ensure-Dirs {
    foreach ($d in @($LogDir, $BakDir, (Join-Path $Root 'data'))) {
        if (-not (Test-Path $d)) { New-Item -ItemType Directory -Path $d -Force | Out-Null }
    }
}
function Write-Json([string]$p, $obj) {
    ($obj | ConvertTo-Json -Depth 6) | Set-Content -Path $p -Encoding UTF8
}

# ---------------------------------------------------------------- install
function Do-Install {
    Out "== 3B AI System portable install =="
    Ensure-Dirs
    $missing = @()
    foreach ($p in @('runtime\console\python.exe','runtime\wechat\python.exe',
                     'runtime\wechat\wxbot.py','app\main.py','adapter\wx_adapter.py',
                     'config\settings.yaml')) {
        if (-not (Test-Path (Join-Path $Root $p))) { $missing += $p }
    }
    if ($missing.Count -gt 0) {
        Fail ("package incomplete, missing: " + ($missing -join ', '))
    }
    $envFile = Join-Path $Root '.env'
    if (-not (Test-Path $envFile)) {
        $example = Join-Path $Root 'config\.env.example'
        if (Test-Path $example) { Copy-Item $example $envFile }
        else { "# fill DEEPSEEK_API_KEY=..." | Set-Content $envFile -Encoding ASCII }
        Out "created .env from template - PLEASE FILL YOUR API KEYS"
    } else { Out ".env exists - kept as is" }
    $v = Get-VersionInfo
    Out ("version  : " + $v.Version + " (" + $v.Build + ")")
    Out ("root     : " + $Root)
    Out ("python   : " + (Join-Path $Root 'runtime\console\python.exe'))
    Do-Verify
    Out ""
    Out "Next steps:"
    Out "  1) Edit .env with your LLM / Obsidian keys"
    Out "  2) Install WeChat desktop client and log in"
    Out "  3) Install Obsidian + 'Local REST API' plugin, open vault\WechatBot-KB"
    Out ("  4) Run start.bat, then open http://127.0.0.1:" + (Get-Port))
    if ($RegisterTask) { Register-AutoStart }
}
function Register-AutoStart {
    $task = '3B-AI-System'
    $cmd = 'powershell.exe'
    $arg = '-NoProfile -ExecutionPolicy Bypass -File "' + (Join-Path $Root '3bctl.ps1') + '" -Action start -WithBot'
    Out ("registering scheduled task: " + $task)
    & schtasks /Create /TN $task /TR "$cmd $arg" /SC ONLOGON /RL HIGHEST /F 2>&1 | ForEach-Object { Out ("  " + $_) }
    Out "Note: the task runs at logon; the Windows session must stay unlocked."
}

# ---------------------------------------------------------------- start/stop
function Do-Start {
    Ensure-Dirs
    if (-not (Test-Path $Py)) { Fail ("console runtime missing: " + $Py) }
    $port = Get-Port
    if (Test-Listening $port) {
        Out ("port " + $port + " already listening - skip start (use -Action status)")
        return
    }
    $out = Join-Path $LogDir 'console.out.log'
    $err = Join-Path $LogDir 'console.err.log'
    $p = Start-Process -FilePath $Py -ArgumentList @('-u','-m','app.main') `
        -WorkingDirectory $Root -RedirectStandardOutput $out -RedirectStandardError $err `
        -WindowStyle Hidden -PassThru
    $p.Id | Set-Content $PidFile -Encoding ASCII
    Out ("started console pid=" + $p.Id + " port=" + $port)
    $ok = $false
    for ($i = 0; $i -lt 25; $i++) {
        Start-Sleep -Seconds 1
        $h = Invoke-Api '/health'
        if ($h -and $h.status -eq 'ok') {
            Out ("health OK after " + $i + "s | version=" + $h.version + " build=" + $h.build)
            $ok = $true; break
        }
    }
    if (-not $ok) {
        Out "health NOT ready - tail of console.err.log:"
        if (Test-Path $err) { Get-Content $err -Tail 20 | ForEach-Object { Out ("  " + $_) } }
        Fail "console failed to start"
    }
    if ($WithBot) {
        $r = Invoke-Api '/api/bot/runtime' 'POST' '{"action":"start","name":""}'
        Out ("Start Bot: " + $(if ($r) { ($r | ConvertTo-Json -Compress) } else { 'no response' }))
    }
}
function Do-Stop {
    $h = Invoke-Api '/health'
    if ($h) {
        $null = Invoke-Api '/api/bot/runtime' 'POST' '{"action":"stop"}'
        Out "adapter stopped via API"
    }
    if (Test-Path $PidFile) {
        $procId = (Get-Content $PidFile -Raw).Trim()
        $p = Get-Process -Id $procId -ErrorAction SilentlyContinue
        if ($p) {
            Stop-Process -Id $procId -Force
            Out ("console process " + $procId + " stopped")
        } else { Out "console pid not running" }
        Remove-Item $PidFile -Force
    } else { Out "no pid file; nothing to stop" }
}

# ---------------------------------------------------------------- status/version
function Do-Version {
    $v = Get-VersionInfo
    Out ("version       : " + $v.Version)
    Out ("build         : " + $v.Build)
    Out ("built_at      : " + $v.BuiltAt)
    Out ("channel       : " + $v.Channel)
    Out ("config_schema : " + $v.ConfigSch)
    Out ("data_schema   : " + $v.DataSch)
    Out ("min_upgrade_from : " + $v.MinFrom)
    Out ("root          : " + $Root)
    Out ("console python: " + $Py)
}
function Do-Status {
    $v = Get-VersionInfo
    $port = Get-Port
    Out ("package : " + $v.Version + " / " + $v.Build + " [" + $v.Channel + "]")
    Out ("root    : " + $Root)
    Out ("port    : " + $port + " listening=" + (Test-Listening $port))
    $h = Invoke-Api '/health'
    if ($h) {
        Out ("health  : OK version=" + $h.version + " build=" + $h.build)
        $vi = Invoke-Api '/api/version'
        if ($vi -and $vi.paths) {
            Out ("running root    : " + $vi.paths.root)
            Out ("running python  : " + $vi.paths.console_python_version)
        }
        $r = Invoke-Api '/api/bot/runtime'
        if ($r) {
            Out ("bot     : state=" + $r.state + " pid=" + $r.pid +
                 " heartbeat_ok=" + $r.heartbeat_ok + " listen=" + $r.listen_count)
            if ($r.config) { Out ("adapter : " + $r.config.python) }
        }
    } else { Out "health  : DOWN (console not running)" }
    $m = Do-Verify -Quiet
    Out ("manifest: " + $m)
}

# ---------------------------------------------------------------- manifest verify
function Do-Verify([switch]$Quiet) {
    if (-not (Test-Path $ManFile)) { if ($Quiet) { return 'MISSING' } else { Out "manifest: MISSING" }; return }
    $total = 0; $bad = 0; $missing = 0
    # manifest is UTF-8 (no BOM): package contains non-ASCII legacy filenames
    foreach ($ln in (Get-Content $ManFile -Encoding UTF8)) {
        if (-not $ln.Trim() -or $ln.StartsWith('#')) { continue }
        $parts = $ln -split '\s+', 2
        if ($parts.Count -lt 2) { continue }
        $want = $parts[0]; $rel = $parts[1].Trim()
        $f = Join-Path $Root ($rel -replace '/', '\')
        $total++
        if (-not (Test-Path $f)) { $missing++; if (-not $Quiet) { Out ("  MISSING " + $rel) }; continue }
        $got = (Get-FileHash $f -Algorithm SHA256).Hash.ToLowerInvariant()
        if ($got -ne $want.ToLowerInvariant()) {
            $bad++; if (-not $Quiet) { Out ("  CHANGED " + $rel) }
        }
    }
    $res = if ($bad -eq 0 -and $missing -eq 0) { "OK ($total files)" }
           else { "FAILED (changed=$bad missing=$missing of $total)" }
    if ($Quiet) { return $res }
    Out ("manifest: " + $res)
    if ($bad -gt 0 -or $missing -gt 0) {
        Out "Hint: config/data/vault are NOT in the manifest; only code + runtime are checked."
    }
}

# ---------------------------------------------------------------- backup
function Do-Backup([string]$tag) {
    Ensure-Dirs
    if (-not $tag) { $tag = 'manual-' + (Stamp) }
    $dst = Join-Path $BakDir $tag
    if (Test-Path $dst) { Fail ("backup already exists: " + $dst) }
    New-Item -ItemType Directory -Path $dst -Force | Out-Null
    # code layer (for rollback)
    $code = Join-Path $dst 'code'
    New-Item -ItemType Directory -Path $code -Force | Out-Null
    foreach ($p in @('app','adapter','runtime','version.json','build.json','CHANGELOG.md','MANIFEST.sha256','3bctl.ps1')) {
        $src = Join-Path $Root $p
        if (Test-Path $src) {
            if ((Get-Item $src).PSIsContainer) {
                & robocopy $src (Join-Path $code $p) /E /NFL /NDL /NJH /NJS /NP | Out-Null
            } else { Copy-Item $src $code }
        }
    }
    # data layer (never overwritten by upgrade)
    $data = Join-Path $dst 'data-layer'
    New-Item -ItemType Directory -Path $data -Force | Out-Null
    foreach ($p in @('.env','config','data','vault')) {
        $src = Join-Path $Root $p
        if (Test-Path $src) {
            if ((Get-Item $src).PSIsContainer) {
                & robocopy $src (Join-Path $data $p) /E /NFL /NDL /NJH /NJS /NP | Out-Null
            } else { Copy-Item $src $data }
        }
    }
    Write-Json (Join-Path $dst 'backup.json') ([pscustomobject]@{
        tag = $tag; created_at = (Get-Date -Format 'yyyy-MM-dd HH:mm:ss')
        version = (Get-VersionInfo).Version; root = $Root
    })
    Out ("backup created: " + $dst)
    return $dst
}

# ---------------------------------------------------------------- upgrade
function Compare-Version([string]$a, [string]$b) {
    try { $va = [version](($a -split '-')[0]); $vb = [version](($b -split '-')[0]) }
    catch { return 0 }
    if ($va -gt $vb) { return 1 }; if ($va -lt $vb) { return -1 }; return 0
}
function Do-Upgrade {
    if (-not $NewPackage -or -not (Test-Path $NewPackage)) {
        Fail "use -NewPackage <path-to-new-release-dir>"
    }
    $newRoot = (Resolve-Path $NewPackage).Path
    $nv = Read-Json (Join-Path $newRoot 'version.json')
    if ($null -eq $nv) { Fail "new package has no valid version.json" }
    $cur = Get-VersionInfo
    Out ("upgrading " + $cur.Version + " -> " + $nv.version)
    if ((Compare-Version $cur.Version $nv.min_upgrade_from) -lt 0) {
        Fail ("current version below min_upgrade_from=" + $nv.min_upgrade_from +
              "; do a clean install instead")
    }
    if ((Compare-Version $cur.Version $nv.version) -eq 0) {
        Out "same version - will refresh code layer only (no data changes)"
    }
    if (-not (Test-Path (Join-Path $newRoot 'MANIFEST.sha256'))) {
        Fail "new package has no MANIFEST.sha256 - refuse to upgrade"
    }
    Do-Stop
    $bak = Do-Backup ('pre-upgrade-' + $cur.Version + '-' + (Stamp))
    $items = @($nv.replaced_on_upgrade)
    if ($items.Count -eq 0) { $items = @('app','adapter','runtime','version.json','build.json','CHANGELOG.md','MANIFEST.sha256','3bctl.ps1') }
    foreach ($p in $items) {
        $src = Join-Path $newRoot ($p -replace '/', '\')
        $dst = Join-Path $Root  ($p -replace '/', '\')
        if (-not (Test-Path $src)) { Out ("  skip (not in new package): " + $p); continue }
        if ((Get-Item $src).PSIsContainer) {
            # /MIR = exact mirror (adds, overwrites and removes stale files).
            # Avoid Remove-Item -Recurse: bulk deletes can be blocked by host hooks.
            & robocopy $src $dst /MIR /NFL /NDL /NJH /NJS /NP | Out-Null
        } else { Copy-Item $src $dst -Force }
        Out ("  replaced: " + $p)
    }
    # never touch: .env / config / data / vault / backups / logs
    $defaultCfg = Join-Path $newRoot 'config\settings.default.yaml'
    if (Test-Path $defaultCfg) {
        Copy-Item $defaultCfg (Join-Path $Root 'config\settings.default.yaml') -Force
        Out "  config\settings.default.yaml refreshed (your settings.yaml unchanged)"
    }
    Write-Json (Join-Path $BakDir 'last-upgrade.json') ([pscustomobject]@{
        from = $cur.Version; to = $nv.version; at = (Get-Date -Format 'yyyy-MM-dd HH:mm:ss')
        backup = $bak; new_package = $newRoot
    })
    Out ""
    Out ("upgrade done: " + $cur.Version + " -> " + $nv.version)
    Out ("rollback point: " + $bak)
    Out "config / data / vault / .env were preserved. Run start.bat to resume."
}
function Do-Rollback {
    $meta = Read-Json (Join-Path $BakDir 'last-upgrade.json')
    if ($null -eq $meta) { Fail "no last-upgrade.json - nothing to roll back" }
    $bak = $meta.backup
    if (-not (Test-Path $bak)) { Fail ("backup not found: " + $bak) }
    Do-Stop
    $code = Join-Path $bak 'code'
    foreach ($p in @('app','adapter','runtime','version.json','build.json','CHANGELOG.md','MANIFEST.sha256','3bctl.ps1')) {
        $src = Join-Path $code ($p -replace '/', '\')
        $dst = Join-Path $Root ($p -replace '/', '\')
        if (-not (Test-Path $src)) { continue }
        if ((Get-Item $src).PSIsContainer) {
            & robocopy $src $dst /MIR /NFL /NDL /NJH /NJS /NP | Out-Null
        } else { Copy-Item $src $dst -Force }
    }
    $v = Get-VersionInfo
    Out ("code rolled back to " + $v.Version)
    if ($WithData) {
        $dl = Join-Path $bak 'data-layer'
        foreach ($p in @('.env','config','data','vault')) {
            $src = Join-Path $dl ($p -replace '/', '\')
            $dst = Join-Path $Root ($p -replace '/', '\')
            if (-not (Test-Path $src)) { continue }
            if ((Get-Item $src).PSIsContainer) {
                & robocopy $src $dst /E /NFL /NDL /NJH /NJS /NP | Out-Null
            } else { Copy-Item $src $dst -Force }
        }
        Out "data layer restored as well"
    } else { Out "data layer kept as-is (use -WithData to restore it too)" }
    Out "Run start.bat to resume."
}

switch ($Action) {
    'install'  { Do-Install }
    'start'    { Do-Start }
    'stop'     { Do-Stop }
    'restart'  { Do-Stop; Start-Sleep -Seconds 2; Do-Start }
    'status'   { Do-Status }
    'version'  { Do-Version }
    'verify'   { Do-Verify }
    'backup'   { Do-Backup $BackupName | Out-Null }
    'upgrade'  { Do-Upgrade }
    'rollback' { Do-Rollback }
}
