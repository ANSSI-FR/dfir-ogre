"""Materialize SQLite WAL snapshots in a private workspace for parser runs."""

import hashlib
import logging
import shutil
import sqlite3
import tempfile
import time
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO

from .registry_replay import RegistryEvidence, RegistryInputError, _stable_file


logger = logging.getLogger(__name__)
_SQLITE_HEADER = b"SQLite format 3\x00"
_WAL_VERSION = 3007000
_READ_SIZE = 1024 * 1024


@dataclass(frozen=True)
class _PreparedDatabase:
    path: Path | None
    report: dict[str, Any]


def _copy(
    evidence: RegistryEvidence,
    stream: BinaryIO,
    size: int,
    header: bytes,
    destination: Path,
) -> str:
    if size < len(header) or evidence.declared_size not in (None, size):
        raise RegistryInputError(
            "input_changed", "SQLite input size differs from the inventory"
        )
    digest = hashlib.sha256(header)
    remaining = size - len(header)
    with destination.open("xb") as target:
        target.write(header)
        while remaining:
            chunk = stream.read(min(_READ_SIZE, remaining))
            if not chunk:
                break
            target.write(chunk)
            digest.update(chunk)
            remaining -= len(chunk)
        if remaining or stream.read(1):
            raise RegistryInputError(
                "input_changed", "SQLite input size changed while copying"
            )
    return digest.hexdigest()


def _validate_wal(header: bytes, page_size: int) -> None:
    magic = int.from_bytes(header[:4], "big")
    if len(header) != 32 or magic not in (0x377F0682, 0x377F0683):
        raise RegistryInputError("invalid_wal", "Invalid SQLite WAL header")
    if (
        int.from_bytes(header[4:8], "big") != _WAL_VERSION
        or int.from_bytes(header[8:12], "big") != page_size
    ):
        raise RegistryInputError(
            "incompatible_wal", "SQLite WAL version or page size does not match"
        )
    byte_order = "little" if magic == 0x377F0682 else "big"
    first = second = 0
    for offset in range(0, 24, 8):
        first = (
            first + second + int.from_bytes(header[offset : offset + 4], byte_order)
        ) & 0xFFFFFFFF
        second = (
            second + first + int.from_bytes(header[offset + 4 : offset + 8], byte_order)
        ) & 0xFFFFFFFF
    if (first, second) != (
        int.from_bytes(header[24:28], "big"),
        int.from_bytes(header[28:32], "big"),
    ):
        raise RegistryInputError("invalid_wal", "Invalid SQLite WAL header checksum")


def _checkpoint(path: Path) -> int:
    # Native SQLite verifies the WAL frame chain through its last valid commit.
    # Keep the frame count before journal_mode discards the copied sidecars.
    with closing(
        sqlite3.connect(f"{path.as_uri()}?mode=rw", uri=True, timeout=0)
    ) as connection:
        connection.execute("PRAGMA trusted_schema=OFF")
        connection.execute("PRAGMA wal_autocheckpoint=0")
        busy, frames, checkpointed = connection.execute(
            "PRAGMA wal_checkpoint(PASSIVE)"
        ).fetchone()
        if busy or frames != checkpointed:
            raise sqlite3.DatabaseError("SQLite WAL checkpoint was incomplete")
        if connection.execute("PRAGMA journal_mode=DELETE").fetchone() != ("delete",):
            raise sqlite3.DatabaseError("SQLite did not finalize a standalone database")
    return max(0, frames)


def _stage_wal(
    select_wal: Callable[[], RegistryEvidence | None],
    path: Path,
    page_size: int,
    report: dict[str, Any],
) -> bool:
    try:
        candidate = select_wal()
        if candidate is None:
            report["reason"] = "no_wal"
            return False
        report["wal"] = candidate.report(None)
        if candidate.extract:
            candidate.extract([candidate])
        with _stable_file(candidate) as (source, size):
            if candidate.declared_size not in (None, size):
                raise RegistryInputError(
                    "input_changed", "SQLite WAL size differs from the inventory"
                )
            if size == 0:
                report["reason"] = "empty_wal"
                report["wal"]["sha256"] = hashlib.sha256().hexdigest()
                return False
            header = source.read(32)
            _validate_wal(header, page_size)
            report["wal"]["sha256"] = _copy(candidate, source, size, header, path)
    except OSError as error:
        path.unlink(missing_ok=True)
        report.update(reason=getattr(error, "reason", "io_error"), error=str(error))
        return False
    return True


def _timed_checkpoint(path: Path, report: dict[str, Any]) -> int:
    start = time.perf_counter_ns()
    try:
        return _checkpoint(path)
    finally:
        report["engine_ms"] += (time.perf_counter_ns() - start) / 1_000_000


class SQLiteWalPreparation:
    """Share one isolated SQLite database across mappings in a run."""

    def __init__(self, work_dir: Path):
        self.work_dir = work_dir.resolve()
        self._prepared: dict[
            tuple[str, str, str | None, str], _PreparedDatabase | None
        ] = {}

    def path_for(
        self,
        primary: RegistryEvidence,
        select_wal: Callable[[], RegistryEvidence | None],
        mapping_label: str,
    ) -> Path | None:
        """Return the input view, or None when SQLite evidence could not be isolated."""
        identity = primary.identity
        if identity not in self._prepared:
            prepared = self._prepare(primary, select_wal)
            self._prepared[identity] = prepared
            if prepared is not None:
                report = prepared.report
                logger.info(
                    "SQLite WAL database=%r volume=%r snapshot=%r status=%s "
                    "frames=%d reason=%s preparation_ms=%.3f",
                    primary.original_path or primary.member_path,
                    primary.volume_id,
                    primary.snapshot_id,
                    report["status"],
                    report["frames_applied"],
                    report["reason"] or "-",
                    report["preparation_ms"],
                )
        prepared = self._prepared[identity]
        if prepared is None:
            return primary.path
        if mapping_label not in prepared.report["mappings"]:
            prepared.report["mappings"].append(mapping_label)
        return prepared.path

    def reports(self) -> list[dict[str, Any]]:
        return [
            prepared.report
            for prepared in self._prepared.values()
            if prepared is not None
        ]

    def _stage_path(self, primary: RegistryEvidence) -> Path:
        self.work_dir.mkdir(parents=True, exist_ok=True)
        return (
            Path(tempfile.mkdtemp(prefix="sqlite-", dir=self.work_dir))
            / primary.path.name
        )

    def _prepare(
        self,
        primary: RegistryEvidence,
        select_wal: Callable[[], RegistryEvidence | None],
    ) -> _PreparedDatabase | None:
        start = time.perf_counter_ns()
        report: dict[str, Any] = {
            "primary": primary.report(None),
            "association": "getthis" if primary.indexed else "physical_siblings",
            "status": "not_wal",
            "reason": None,
            "wal": None,
            "frames_applied": 0,
            "engine_ms": 0.0,
            "mappings": [],
        }
        effective: Path | None = primary.path
        staged = None
        try:
            with _stable_file(primary) as (source, size):
                header = source.read(100)
                if not header.startswith(_SQLITE_HEADER):
                    return None
                if len(header) < 100:
                    raise RegistryInputError(
                        "invalid_database_header", "Truncated SQLite database header"
                    )
                versions = header[18:20]
                if versions not in (b"\x01\x01", b"\x02\x02"):
                    raise RegistryInputError(
                        "invalid_database_header", "Inconsistent SQLite journal versions"
                    )
                if versions == b"\x02\x02":
                    page_size = int.from_bytes(header[16:18], "big")
                    page_size = 65536 if page_size == 1 else page_size
                    if not (
                        512 <= page_size <= 65536 and page_size & (page_size - 1) == 0
                    ):
                        raise RegistryInputError(
                            "invalid_database_header",
                            "Invalid SQLite database page size",
                        )
                    staged = self._stage_path(primary)
                    report["primary"]["sha256"] = _copy(
                        primary, source, size, header, staged
                    )
                    report["status"] = "database_only"
                    had_wal = _stage_wal(
                        select_wal,
                        staged.with_name(staged.name + "-wal"),
                        page_size,
                        report,
                    )

            if staged is not None:
                try:
                    report["frames_applied"] = _timed_checkpoint(staged, report)
                except sqlite3.Error as error:
                    # A failed checkpoint can leave pages written. Recopy the
                    # verified primary before trying the base without the WAL.
                    if not had_wal:
                        raise
                    report.update(reason="checkpoint_failed", error=str(error))
                    shutil.rmtree(staged.parent)
                    staged = self._stage_path(primary)
                    with _stable_file(primary) as (source, size):
                        digest = _copy(primary, source, size, b"", staged)
                    if digest != report["primary"]["sha256"]:
                        raise RegistryInputError(
                            "input_changed", "SQLite database changed before fallback"
                        )
                    _timed_checkpoint(staged, report)
                else:
                    if report["frames_applied"]:
                        report["status"] = "applied"
                    elif had_wal:
                        report["reason"] = "no_committed_frames"
                effective = staged
        except (OSError, sqlite3.Error) as error:
            effective = None
            report.update(
                status="unrecovered",
                reason=getattr(
                    error,
                    "reason",
                    "checkpoint_failed"
                    if isinstance(error, sqlite3.Error)
                    else "io_error",
                ),
                error=str(error),
            )
        finally:
            if staged is not None and effective != staged:
                shutil.rmtree(staged.parent, ignore_errors=True)
        report["preparation_ms"] = (time.perf_counter_ns() - start) / 1_000_000
        return _PreparedDatabase(effective, report)
