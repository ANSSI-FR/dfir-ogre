
import logging
import logging.handlers
import os
import sys
from pathlib import Path
import yaml


_LOG_CONTROL_CHARACTERS = {
    ord(character): ascii(character)[1:-1]
    for character in map(chr, (*range(32), *range(127, 160), 0x2028, 0x2029))
}


class _SingleLineFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        return super().format(record).translate(_LOG_CONTROL_CHARACTERS)


def _read_log_settings(conf_file: str) -> dict:
    with open(conf_file) as conf:
        return yaml.safe_load(conf) or {}


def configured_log_paths(conf_file: str) -> tuple[Path, ...]:
    """Paths a rotating file handler may write for this configuration."""
    settings = _read_log_settings(conf_file)
    filename = settings.get("log_file_name")
    if not filename:
        return ()
    log_dir = settings.get("log_file_path", "./")
    active = Path(os.path.join(log_dir, filename))
    backup_count = settings.get("log_backup_count", 3)
    return (active,) + tuple(
        Path(f"{active}.{number}") for number in range(1, backup_count + 1)
    )



def init_logger(conf_file: str|None=None):
    """
    Initialise the root logger for the CLI.

    When a config file is provided the logger uses a ``RotatingFileHandler``
    (rotating at ``log_max_bytes`` with ``log_backup_count`` backups) and a
    ``StreamHandler`` on stdout.  Without a config file a basic ``INFO``
    handler is configured instead.
    """

    # Guard against re-initialization: if handlers are already configured,
    # return early to prevent duplicate handler registration.
    root_logger = logging.getLogger()
    if root_logger.handlers:
        return

    # Suppress noisy output from evtx in all code paths
    logging.getLogger("evtx").setLevel(logging.ERROR)

    formatter = _SingleLineFormatter("%(asctime)s - %(levelname)s - %(message)s")

    # Stdout handler
    stdout_handler = logging.StreamHandler()
    stdout_handler.setFormatter(formatter)

    # Configure root logger
    root_logger = logging.getLogger()
    root_logger.addHandler(stdout_handler)
    root_logger.setLevel(logging.INFO)
    if not conf_file:
      return

    config_dict = _read_log_settings(conf_file)
    log_filename = config_dict.get("log_file_name", None)
    if not log_filename:
      return

    log_level = getattr(logging, config_dict.get("log_level", "INFO").upper(), logging.INFO)
    # Rotating file handler
    log_dir = config_dict.get("log_file_path", "./")
    log_file = os.path.join(log_dir, log_filename)
    max_bytes = config_dict.get("log_max_bytes", 5242880)
    backup_count = config_dict.get("log_backup_count", 3)
    os.makedirs(log_dir, exist_ok=True)
    file_handler = logging.handlers.RotatingFileHandler(
        log_file,
        maxBytes=max_bytes,
        backupCount=backup_count,
        encoding="utf-8",
        errors="backslashreplace",
    )
    file_handler.setFormatter(formatter)
    root_logger.addHandler(file_handler)
    root_logger.setLevel(log_level)
