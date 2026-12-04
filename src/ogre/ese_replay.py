"""Associate collected ESE logs and prepare a verified recovery copy."""

import hashlib
import logging
import re
import shutil
import stat
import tempfile
import time
from collections import defaultdict
from pathlib import Path, PureWindowsPath
from typing import Any

from .ese_backend import EseBackendError, run_ese_replay
from .ese_headers import (
    EseDatabaseHeader,
    EseLogHeader,
    read_checkpoint,
    read_database_header,
    read_log_header,
)
from .registry_replay import (
    RegistryEvidence,
    RegistryInputError,
    _physical_parent,
    _stable_file,
    _windows_path,
)

logger = logging.getLogger(__name__)
_CLEAN = 3
_DIRTY = 2
_MAX_LOG_BYTES = 4096 * 65535  # Log header geometry uses a 16-bit sector count.
_MAX_CHECKPOINT_BYTES = 8192


class EseEvidenceIndex:
    def __init__(self, prefixes: tuple[str, ...]):
        bases = "|".join(
            re.escape(prefix.casefold()) for prefix in sorted(set(prefixes))
        )
        self._companion = (
            re.compile(
                rf"(?P<base>{bases})(?:\.chk|(?P<generation>[0-9a-f]{{5}}|[0-9a-f]{{8}})?\.log)"
            )
            if bases
            else None
        )
        self._groups: dict[tuple, list[tuple[str, RegistryEvidence]]] = defaultdict(
            list
        )

    def match(self, evidence: RegistryEvidence) -> re.Match | None:
        if self._companion is None:
            return None
        name = PureWindowsPath(
            evidence.original_path or evidence.member_path
        ).name.casefold()
        return self._companion.fullmatch(name)

    @staticmethod
    def _key(evidence: RegistryEvidence, base: str) -> tuple | None:
        capture = (
            evidence.source_kind,
            evidence.source_id,
            evidence.container_member,
            base,
        )
        if evidence.indexed:
            path = _windows_path(evidence)
            if path is None or not evidence.volume_id or not evidence.snapshot_id:
                return None
            return (
                *capture,
                path.parent,
                evidence.volume_id.casefold(),
                evidence.snapshot_id.casefold(),
            )
        if evidence.source_kind != "orc":
            return (*capture, _physical_parent(evidence))
        return None

    def add(self, evidence: RegistryEvidence) -> None:
        if match := self.match(evidence):
            key = self._key(evidence, match["base"])
            if key is not None:
                self._groups[key].append((match[0], evidence))

    def select(
        self, primary: RegistryEvidence, prefix: str
    ) -> dict[str, RegistryEvidence]:
        key = self._key(primary, prefix.casefold())
        if primary.provenance_error or key is None:
            raise RegistryInputError(
                primary.provenance_error or "incomplete_provenance",
                "Cannot establish ESE database provenance",
            )
        selected = {}
        for name, evidence in self._groups.get(key, ()):
            if (
                primary.parent_frn
                and evidence.parent_frn
                and primary.parent_frn.casefold() != evidence.parent_frn.casefold()
            ):
                continue
            if evidence.provenance_error or name in selected:
                raise RegistryInputError(
                    evidence.provenance_error or "ambiguous",
                    f"Cannot identify a unique ESE companion {name}",
                )
            selected[name] = evidence
        if not any(name.endswith(".log") for name in selected):
            raise RegistryInputError(
                "no_logs", "No ESE logs for this database and snapshot"
            )
        return selected


def _copy_input(
    evidence: RegistryEvidence, destination: Path, limit: int | None = None
) -> str:
    digest = hashlib.sha256()
    with (
        _stable_file(evidence, label="ESE") as (source, size),
        destination.open("xb") as target,
    ):
        if limit is not None and size > limit:
            raise RegistryInputError(
                "invalid_log_size",
                f"ESE companion {destination.name} exceeds {limit} bytes",
            )
        if evidence.declared_size not in (None, size):
            raise RegistryInputError(
                "input_changed", "ESE input size differs from the archive"
            )
        remaining = size
        while remaining:
            chunk = source.read(min(1024 * 1024, remaining))
            if not chunk:
                break
            target.write(chunk)
            digest.update(chunk)
            remaining -= len(chunk)
        if remaining or source.read(1):
            raise RegistryInputError("input_changed", "ESE input size changed")
    return digest.hexdigest()


def _verify_log_chain(
    directory: Path,
    selected: dict[str, RegistryEvidence],
    prefix: str,
    database: EseDatabaseHeader,
) -> list[int]:
    checkpoint = None
    logs: dict[int, EseLogHeader] = {}
    current = None
    for name in selected:
        path = directory / name
        if name.endswith(".chk"):
            checkpoint = read_checkpoint(path)
            if checkpoint.log_signature != database.log_signature:
                raise RegistryInputError(
                    "log_signature_mismatch",
                    f"ESE checkpoint {name} has a different signature",
                )
            continue
        header = read_log_header(path)
        if (
            header.log_signature != database.log_signature
            or header.page_size != database.page_size
        ):
            raise RegistryInputError(
                "log_signature_mismatch",
                f"ESE log {name} belongs to a different stream",
            )
        if name == f"{prefix}.log":
            current = header.generation
        elif int(name[len(prefix) : -4], 16) != header.generation:
            raise RegistryInputError(
                "incomplete_log_chain", f"ESE log {name} has an unexpected generation"
            )
        if header.generation in logs:
            raise RegistryInputError(
                "ambiguous", f"Duplicate ESE log generation {header.generation}"
            )
        logs[header.generation] = header

    generations = sorted(logs)
    first, last = generations[0], generations[-1]
    required_last = max(database.max_generation, database.max_committed_generation)
    if (
        database.min_generation < 1
        or required_last < database.min_generation
        or first > database.min_generation
        or last < required_last
        or (current is not None and current != last)
        or (
            checkpoint is not None
            and not first <= checkpoint.generation <= database.min_generation
        )
        or last - first + 1 != len(logs)
        or any(
            logs[left].created != logs[right].previous_created
            for left, right in zip(generations, generations[1:])
        )
    ):
        raise RegistryInputError(
            "incomplete_log_chain",
            "ESE logs do not form the required consecutive sequence",
        )
    return generations


def plugin_ese_evidence(
    path: Path, prefix: str
) -> tuple[RegistryEvidence, EseEvidenceIndex]:
    path = path.absolute()
    root = path.parent.resolve()
    primary = RegistryEvidence(
        root / path.name, "plugin", str(root), None, None, path.name, root=root
    )
    index = EseEvidenceIndex((prefix,))
    for sibling in root.iterdir():
        index.add(
            RegistryEvidence(
                sibling, "plugin", str(root), None, None, sibling.name, root=root
            )
        )
    return primary, index


class EseReplayPreparation:
    """Recover a dirty database once and share its result across its consumers."""

    def __init__(
        self,
        work_dir: Path,
        command: tuple[str, ...] | None,
        timeout: int,
        *,
        deadline: float | None = None,
    ):
        self.work_dir = work_dir
        self.command = command
        self.timeout = timeout
        self.deadline = deadline
        self._prepared: dict[tuple, tuple[Path, dict[str, Any] | None]] = {}

    def path_for(
        self,
        primary: RegistryEvidence,
        index: EseEvidenceIndex | None,
        prefix: str,
        mapping_label: str,
    ) -> Path:
        identity = primary.identity
        if identity not in self._prepared:
            self._prepared[identity] = self._prepare(primary, index, prefix.casefold())
            _, report = self._prepared[identity]
            if report is not None:
                logger.info(
                    "ESE replay database=%r volume=%r snapshot=%r status=%s reason=%s preparation_ms=%.3f",
                    primary.original_path or primary.member_path,
                    primary.volume_id,
                    primary.snapshot_id,
                    report["status"],
                    report["reason"] or "-",
                    report["preparation_ms"],
                )
        path, report = self._prepared[identity]
        if report is not None and mapping_label not in report["mappings"]:
            report["mappings"].append(mapping_label)
        return path

    def reports(self) -> list[dict[str, Any]]:
        return [report for _, report in self._prepared.values() if report is not None]

    def _prepare(
        self,
        primary: RegistryEvidence,
        index: EseEvidenceIndex | None,
        prefix: str,
    ) -> tuple[Path, dict[str, Any] | None]:
        started = time.perf_counter_ns()
        report: dict[str, Any] = {
            "status": "unrecovered",
            "reason": None,
            "primary": primary.report(None),
            "copy_sha256": None,
            "logs": [],
            "generations": [],
            "mappings": [],
            "engine_ms": 0.0,
        }
        effective = primary.path
        directory = None
        try:
            with _stable_file(primary, label="ESE") as (stream, _):
                database = read_database_header(primary.path, stream=stream)
            if database is None:
                return primary.path, None
            report["database_state"] = database.state
            if database.state == _CLEAN:
                report["status"] = "clean"
            elif database.state != _DIRTY:
                report["reason"] = "unsupported_database_state"
            elif self.command is None:
                report["reason"] = "backend_unavailable"
            elif index is None:
                report["reason"] = "incomplete_provenance"
            else:
                selected = index.select(primary, prefix)
                self.work_dir.mkdir(parents=True, exist_ok=True)
                directory = Path(tempfile.mkdtemp(prefix="ese-", dir=self.work_dir))
                database_name = PureWindowsPath(
                    primary.original_path or primary.member_path
                ).name
                destination = directory / database_name
                report["primary"]["sha256"] = _copy_input(primary, destination)
                if read_database_header(destination) != database:
                    raise RegistryInputError(
                        "input_changed", "ESE database header changed before staging"
                    )

                batches = defaultdict(list)
                for name, companion in selected.items():
                    limit = (
                        _MAX_CHECKPOINT_BYTES
                        if name.endswith(".chk")
                        else _MAX_LOG_BYTES
                    )
                    if (
                        companion.declared_size is not None
                        and companion.declared_size > limit
                    ):
                        raise RegistryInputError(
                            "invalid_log_size",
                            f"ESE companion {name} exceeds {limit} bytes",
                        )
                    if companion.extract is not None:
                        batches[companion.extract].append(companion)
                for extract, batch in batches.items():
                    extract(batch)
                for name, evidence in selected.items():
                    limit = (
                        _MAX_CHECKPOINT_BYTES
                        if name.endswith(".chk")
                        else _MAX_LOG_BYTES
                    )
                    digest = _copy_input(evidence, directory / name, limit)
                    report["logs"].append({**evidence.report(digest), "filename": name})
                report["generations"] = _verify_log_chain(
                    directory, selected, prefix, database
                )

                timeout = self.timeout
                if self.deadline is not None:
                    timeout = min(timeout, self.deadline - time.monotonic())
                    if timeout <= 0:
                        raise EseBackendError(
                            "backend_timeout", "No time remains for ESE recovery"
                        )
                engine_start = time.perf_counter_ns()
                try:
                    run_ese_replay(directory, prefix, self.command, timeout)
                finally:
                    report["engine_ms"] = (
                        time.perf_counter_ns() - engine_start
                    ) / 1_000_000

                if not stat.S_ISREG(destination.lstat().st_mode):
                    raise RegistryInputError(
                        "invalid_recovered_database",
                        "ESE recovery output is not a regular file",
                    )
                recovered = read_database_header(destination)
                if (
                    recovered is None
                    or recovered.state != _CLEAN
                    or recovered.database_signature != database.database_signature
                    or recovered.page_size != database.page_size
                ):
                    raise RegistryInputError(
                        "invalid_recovered_database",
                        "ESE engine did not yield the expected clean database",
                    )
                with destination.open("rb") as stream:
                    digest = hashlib.sha256()
                    while chunk := stream.read(1024 * 1024):
                        digest.update(chunk)
                report.update(status="recovered", copy_sha256=digest.hexdigest())
                effective = destination
        except (OSError, ValueError, EseBackendError) as error:
            report.update(reason=getattr(error, "reason", "io_error"), error=str(error))
        finally:
            if directory is not None and effective == primary.path:
                shutil.rmtree(directory, ignore_errors=True)
        report["preparation_ms"] = (time.perf_counter_ns() - started) / 1_000_000
        return effective, report
