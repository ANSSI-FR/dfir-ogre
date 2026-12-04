"""Run strict ESE soft recovery in a private staging directory."""

import ctypes
import os
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from tempfile import TemporaryFile

_DIAGNOSTIC_LIMIT = 4096


class EseBackendError(Exception):
    def __init__(self, reason: str, message: str):
        super().__init__(message)
        self.reason = reason


def default_ese_command() -> tuple[str, ...] | None:
    if sys.platform != "win32":
        return None

    buffer = ctypes.create_unicode_buffer(260)
    length = ctypes.windll.kernel32.GetSystemDirectoryW(buffer, len(buffer))
    if not 0 < length < len(buffer):
        return None

    executable = Path(buffer.value) / "esentutl.exe"
    try:
        if executable.is_absolute() and executable.is_file():
            return (str(executable),)
    except OSError:
        pass
    return None


def run_ese_replay(
    work_directory: Path, prefix: str, command: Sequence[str], timeout: float
) -> None:
    # Bare /d selects the working directory for databases too. Otherwise ESE
    # uses their original directories from the logs. Logs and system files
    # already default to the working directory.
    with TemporaryFile(dir=work_directory) as output:
        try:
            result = subprocess.run(
                [*command, "/r", prefix, "/d"],
                cwd=work_directory,
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=subprocess.STDOUT,
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise EseBackendError(
                "backend_timeout", f"ESE recovery timed out after {timeout} seconds"
            ) from exc
        except OSError as exc:
            raise EseBackendError(
                "backend_unavailable", f"Could not start ESE recovery: {exc.strerror}"
            ) from exc

        if result.returncode:
            size = output.seek(0, os.SEEK_END)
            output.seek(max(0, size - _DIAGNOSTIC_LIMIT))
            decoded = output.read(_DIAGNOSTIC_LIMIT).decode(errors="replace")
            diagnostic = " ".join(
                "".join(char if char.isprintable() else " " for char in decoded).split()
            )
            message = f"ESE recovery exited with status {result.returncode}"
            if diagnostic:
                message += f": {diagnostic}"
            raise EseBackendError("backend_failed", message)
