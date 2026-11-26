"""统一日志。"""
import logging
import sys

_logger = None


def setup_logging(level: str = "INFO") -> logging.Logger:
    global _logger
    if _logger is None:
        logging.basicConfig(
            level=getattr(logging, level, logging.INFO),
            format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
            stream=sys.stdout,
        )
        _logger = logging.getLogger("3b")
    return _logger


logger = setup_logging()
