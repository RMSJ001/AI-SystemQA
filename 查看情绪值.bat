@echo off
chcp 65001 >nul 2>&1
setlocal
rem === 情绪值账本主目录：改 view_emotion.path 一行，不要改本文件 ===
rem 手动双击 / 触发词自动刷新 / 每笔账实时写入，都读同一份配置。
set "3B_VAULT_PATH="
set "VAULT_DIR="
if exist "view_emotion.path" (
  for /f "usebackq eol=# delims=" %%A in ("view_emotion.path") do set "VAULT_DIR=%%A"
)
if not defined VAULT_DIR set "VAULT_DIR=D:\Obsdian Vault\WechatBot-KB\Rule"
set "3B_VAULT_PATH=%VAULT_DIR%"
cd /d "%~dp0"
echo ==========================================================
echo  3B Emotion Ledger (single doc: 情绪值账本.md)
echo  DIR: %CD%
echo  DOC: %VAULT_DIR%\情绪值账本.md
echo ==========================================================
if not exist "runtime\console\python.exe" goto NOPY
if not exist "view_emotion.py" goto NOSCRIPT
echo [1/3] python found, running viewer ...
"runtime\console\python.exe" "view_emotion.py" > "view_emotion.log" 2>&1
set RC=%ERRORLEVEL%
echo [2/3] viewer exit code = %RC%
echo -------- viewer output --------
if exist "view_emotion.log" type "view_emotion.log"
echo --------------------------------
if exist "%VAULT_DIR%\情绪值账本.md" goto OPENREPORT
echo [3/3] WARN: 账本文档未生成，请看上面的输出。
goto DONE
:OPENREPORT
echo [3/3] 账本已刷新，正在打开 ...
start "" notepad "%VAULT_DIR%\情绪值账本.md"
goto DONE
:NOPY
echo ERROR: runtime\console\python.exe NOT FOUND in this folder.
echo        Put BOTH this bat AND view_emotion.py into the PACKAGE ROOT,
echo        e.g. D:\3B-AI-System-1.2.0-win-x64
goto DONE
:NOSCRIPT
echo ERROR: view_emotion.py NOT FOUND next to this bat.
echo        It must sit in the SAME folder as this bat.
goto DONE
:DONE
echo.
echo ==========================================================
echo  FINISHED - this window stays open.
echo  If it failed, copy view_emotion.log or this window text.
echo  Press any key to close.
echo ==========================================================
pause
endlocal
exit /b 0
