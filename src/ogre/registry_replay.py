"""Associate registry logs and prepare a verified copy for registry readers."""

import hashlib
import json
import os
import stat
import tempfile
import time
from collections import defaultdict
from collections.abc import Callable, Iterable, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Literal

from dfir_ogre_common import resolve_getthis_sample


_LOG_SUFFIXES = (".log", ".log1", ".log2")
_HEADER_SIZE = 512
_READ_SIZE = 1024 * 1024


class RegistryInputError(OSError):
    def __init__(self, reason: str, message: str):
        super().__init__(message)
        self.reason = reason


@dataclass(frozen=True)
class RegistryEvidence:
    path: Path
    source_kind: Literal["folder", "orc", "plugin"]
    source_id: str
    container_member: str | None
    index_member: str | None
    member_path: str
    original_path: str | None = None
    volume_id: str | None = None
    snapshot_id: str | None = None
    parent_frn: str | None = None
    attribute_type: str | None = None
    attribute_name: str | None = None
    root: Path | None = field(default=None, repr=False)
    provenance_error: str | None = None
    declared_size: int | None = field(default=None, repr=False)
    extract: Callable[[Sequence["RegistryEvidence"]], None] | None = field(default=None, repr=False, compare=False)

    @property
    def identity(self) -> tuple[str, str, str | None, str]:
        return self.source_kind, self.source_id, self.container_member, self.member_path

    @property
    def capture_scope(self) -> tuple[str, str, str | None]:
        # A folder may contain several independent GetThis exports. An ORC
        # archive, by contrast, can split one collection across subarchives.
        index = self.index_member if self.source_kind == "folder" else None
        return self.source_kind, self.source_id, index

    @property
    def indexed(self) -> bool:
        return self.index_member is not None or self.original_path is not None

    @property
    def log_candidate(self) -> bool:
        return any(_log_name(name) is not None for name in _names(self))

    def report(self, digest: str | None) -> dict[str, Any]:
        return {
            "source_kind": self.source_kind,
            "source_id": self.source_id,
            "container_member": self.container_member,
            "index_member": self.index_member,
            "member_path": self.member_path,
            "original_path": self.original_path,
            "volume_id": self.volume_id,
            "snapshot_id": self.snapshot_id,
            "parent_frn": self.parent_frn,
            "attribute_type": self.attribute_type,
            "attribute_name": self.attribute_name,
            "sha256": digest,
        }


@dataclass
class RegistryLogSelection:
    logs: dict[str, RegistryEvidence] = field(default_factory=dict)
    rejected: list[tuple[RegistryEvidence, str]] = field(default_factory=list)
    reason: str | None = None


@dataclass
class PreparedRegistryHive:
    effective_path: Path
    report: dict[str, Any]


def _member_name(evidence: RegistryEvidence) -> str:
    return PurePosixPath(evidence.member_path.replace("\\", "/")).name.casefold()


def _index_identifiers(
    evidence: RegistryEvidence, *, check_member: bool
) -> tuple[str, str] | None:
    """Index by the declared IDs, then check the candidate filename during selection."""
    volume = (evidence.volume_id or "").strip()
    snapshot = (evidence.snapshot_id or "").strip()
    if not volume or not snapshot:
        return None
    member = _member_name(evidence) if check_member else ""
    try:
        _, volume, snapshot = resolve_getthis_sample(member, volume, snapshot)
    except ValueError:
        return None
    return volume, snapshot


def _names(evidence: RegistryEvidence) -> tuple[str, ...]:
    member = _member_name(evidence)
    if evidence.original_path is None:
        return (member,)
    logical = PureWindowsPath(evidence.original_path).name.partition(":")[0].casefold()
    return (logical,) if logical == member else (logical, member)


def _log_name(name: str) -> tuple[str, str] | None:
    for suffix in _LOG_SUFFIXES:
        if name.endswith(suffix) and len(name) > len(suffix):
            return name[:-len(suffix)], suffix[1:]
    return None


class RegistryEvidenceIndex:
    def __init__(self, candidates: Iterable[RegistryEvidence] = ()):
        self._physical = defaultdict(list)
        self._indexed = defaultdict(list)
        self._logical_example = {}
        self._capture_example = {}
        for candidate in candidates:
            self.add(candidate)

    def add(self, candidate: RegistryEvidence) -> None:
        physical_log = _log_name(_member_name(candidate))
        if physical_log:
            self._physical[self._physical_key(candidate, physical_log[0])].append(candidate)
        if candidate.original_path is not None:
            logical_log = _log_name(_names(candidate)[0])
            if logical_log:
                base, _ = logical_log
                self._indexed[self._indexed_key(candidate, base)].append(candidate)
                self._logical_example.setdefault(self._logical_key(candidate, base), candidate)
                self._capture_example.setdefault(self._capture_key(candidate, base), candidate)

    def select(self, primary: RegistryEvidence) -> RegistryLogSelection:
        base = _names(primary)[0]
        physical = self._physical.get(self._physical_key(primary, base), ())
        if not primary.indexed:
            return find_registry_logs(primary, physical)
        indexed = self._indexed.get(self._indexed_key(primary, base), ())
        candidates = [*indexed, *physical]
        if not candidates:
            # Keep one witness of missing provenance without visiting other volumes,
            # snapshots or profiles for every primary.
            example = self._logical_example.get(self._logical_key(primary, base))
            if example is None:
                example = self._capture_example.get(self._capture_key(primary, base))
            if example is not None:
                candidates.append(example)
        return find_registry_logs(primary, candidates)

    @staticmethod
    def _capture_key(evidence: RegistryEvidence, base: str) -> tuple:
        return (*evidence.capture_scope, base)

    def _physical_key(self, evidence: RegistryEvidence, base: str) -> tuple:
        return (*self._capture_key(evidence, base), evidence.container_member, _physical_parent(evidence))

    def _logical_key(self, evidence: RegistryEvidence, base: str) -> tuple:
        return (*self._capture_key(evidence, base), PureWindowsPath(evidence.original_path or "").parent)

    def _indexed_key(self, evidence: RegistryEvidence, base: str) -> tuple:
        return (*self._logical_key(evidence, base), _index_identifiers(evidence, check_member=False))


def _windows_path(evidence: RegistryEvidence) -> PureWindowsPath | None:
    original = evidence.original_path or ""
    path = PureWindowsPath(original)
    components = original.replace("/", "\\").split("\\")
    if not path.root:
        return None
    if path.drive and not path.drive.startswith("\\"):
        components = components[1:]
    if (
        not path.name
        or any(part in (".", "..") or part.endswith((".", " ")) for part in components)
        or any(ord(char) < 32 or char in ':*?"<>|' for part in components for char in part)
        or (evidence.attribute_type is not None and evidence.attribute_type.casefold() != "$data")
        or evidence.attribute_name
    ):
        return None
    return path


def _physical_parent(evidence: RegistryEvidence) -> PurePosixPath:
    return PurePosixPath(evidence.member_path.replace("\\", "/")).parent


def _casefold(value: str | None) -> str:
    return value.casefold() if value is not None else ""


def _candidate_slot(base: str, candidate: RegistryEvidence) -> str | None:
    return next((log[1] for name in _names(candidate) if (log := _log_name(name)) and log[0] == base), None)


def find_registry_logs(
    primary: RegistryEvidence, candidates: Sequence[RegistryEvidence]
) -> RegistryLogSelection:
    """Select unique slots in the same capture, with GetThis provenance when present."""
    result = RegistryLogSelection()
    windows_primary = _windows_path(primary) if primary.indexed else None
    primary_reason = primary.provenance_error
    identifiers = _index_identifiers(primary, check_member=True) if primary.indexed else None
    if primary.indexed and not (windows_primary and identifiers):
        primary_reason = primary_reason or "incomplete_provenance"
    base = _names(primary)[0]
    matching: dict[str, list[RegistryEvidence]] = defaultdict(list)
    ambiguous = False
    primary_parent = _physical_parent(primary)
    for candidate in dict.fromkeys(candidates):
        candidate_slot = _candidate_slot(base, candidate)
        if candidate_slot is None:
            continue
        same_capture = candidate.capture_scope == primary.capture_scope
        same_container = same_capture and candidate.container_member == primary.container_member
        same_parent = same_container and _physical_parent(candidate) == primary_parent
        if primary.indexed:
            windows_log = _windows_path(candidate) if candidate.indexed else None
            comparable = (
                same_capture and windows_primary is not None and windows_log is not None
                and windows_log.parent == windows_primary.parent
                and _log_name(windows_log.name.casefold()) == (base, candidate_slot)
                and identifiers is not None
                and identifiers == _index_identifiers(candidate, check_member=True)
                and (not (primary.parent_frn and candidate.parent_frn)
                     or _casefold(primary.parent_frn) == _casefold(candidate.parent_frn))
            )
        else:
            if not same_parent:
                continue
            comparable = not candidate.indexed
        reason = primary_reason or candidate.provenance_error
        if not comparable:
            reason = reason or "incomplete_provenance"
        elif reason == "ambiguous":
            ambiguous = True
        if reason:
            result.rejected.append((candidate, reason))
        else:
            matching[candidate_slot].append(candidate)

    if ambiguous or any(len(group) > 1 for group in matching.values()):
        result.reason = "ambiguous"
        for group in matching.values():
            result.rejected.extend((candidate, "ambiguous") for candidate in group)
    else:
        result.logs = {slot: matching[slot][0] for slot in sorted(matching)}
        if not result.logs:
            reasons = {reason for _, reason in result.rejected}
            result.reason = primary_reason or next((
                reason for reason in ("ambiguous", "input_changed", "limit_exceeded", "io_error", "incomplete_provenance")
                if reason in reasons
            ), None)
    return result


def plugin_registry_evidence(path: Path) -> tuple[RegistryEvidence, Callable[[], RegistryLogSelection]]:
    path = path.absolute()
    root = path.parent.resolve()
    primary = RegistryEvidence(root / path.name, "plugin", str(root), None, None, path.name, root=root)

    def select() -> RegistryLogSelection:
        with os.scandir(root) as entries:
            candidates = [
                RegistryEvidence(Path(entry.path), "plugin", str(root), None, None, entry.name, root=root)
                for entry in entries
                if _log_name(entry.name.casefold()) and entry.is_file(follow_symlinks=False)
            ]
        return find_registry_logs(primary, candidates)

    return primary, select


def _stat_key(value: os.stat_result) -> tuple[int, ...]:
    return value.st_dev, value.st_ino, value.st_mode, value.st_size, value.st_mtime_ns, value.st_ctime_ns


@contextmanager
def _stable_file(evidence: RegistryEvidence):
    path = evidence.path.absolute()
    root = evidence.root.absolute() if evidence.root is not None else path.parent
    try:
        relative = path.relative_to(root)
    except ValueError as error:
        raise RegistryInputError("input_changed", f"Registry input escapes its source root: {path}") from error
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0)
    nofollow = getattr(os, "O_NOFOLLOW", 0)

    def verify_path() -> os.stat_result:
        try:
            resolved = path.resolve(strict=True)
        except RuntimeError as error:
            raise RegistryInputError("input_changed", f"Registry input traverses a link: {path}") from error
        if resolved != path:
            raise RegistryInputError("input_changed", f"Registry input path traverses a link: {path}")
        current = path.lstat()
        if not stat.S_ISREG(current.st_mode):
            raise RegistryInputError("io_error", f"Registry input is not a regular file: {path}")
        return current

    before = verify_path()
    with ExitStack() as stack:
        if os.open in os.supports_dir_fd and nofollow and hasattr(os, "O_DIRECTORY"):
            directory_flags = os.O_RDONLY | os.O_DIRECTORY | nofollow
            directory = os.open(root, directory_flags)
            stack.callback(os.close, directory)
            for component in relative.parts[:-1]:
                directory = os.open(component, directory_flags, dir_fd=directory)
                stack.callback(os.close, directory)
            fd = os.open(relative.name, flags | nofollow, dir_fd=directory)
        else:
            fd = os.open(path, flags | nofollow)
        stream = stack.enter_context(os.fdopen(fd, "rb"))
        opened = os.fstat(fd)
        signature = _stat_key(before)
        if _stat_key(opened) != signature:
            raise RegistryInputError("input_changed", f"Registry input changed before reading: {path}")
        yield stream, before.st_size
        try:
            unchanged = _stat_key(verify_path()) == signature and _stat_key(os.fstat(fd)) == signature
        except OSError:
            unchanged = False
        if not unchanged:
            raise RegistryInputError("input_changed", f"Registry input changed during reading: {path}")


def _read_log(evidence: RegistryEvidence, limit: int) -> bytes:
    with _stable_file(evidence) as (stream, size):
        if size > limit:
            raise RegistryInputError("limit_exceeded", "Registry log size exceeds the read limit")
        data = stream.read(size + 1)
        if len(data) != size or evidence.declared_size not in (None, size):
            raise RegistryInputError("input_changed", "Registry log size changed")
    return data


def _read_digest(stream, initial: bytes, size: int) -> str:
    digest = hashlib.sha256(initial)
    remaining = size - len(initial)
    while remaining > 0:
        chunk = stream.read(min(_READ_SIZE, remaining))
        if not chunk:
            break
        digest.update(chunk)
        remaining -= len(chunk)
    if remaining != 0 or stream.read(1):
        raise RegistryInputError("input_changed", "Registry hive size changed")
    return digest.hexdigest()


def _publish_copy(primary: RegistryEvidence, copy: bytes, work_dir: Path) -> Path:
    identity = hashlib.sha256(repr(primary.identity).encode()).hexdigest()[:16]
    work_dir.mkdir(parents=True, exist_ok=True)
    folder = Path(tempfile.mkdtemp(prefix=f"registry-{identity}-", dir=work_dir))
    destination = folder / primary.path.name
    provisional = None
    try:
        with tempfile.NamedTemporaryFile(dir=folder, delete=False) as stream:
            provisional = Path(stream.name)
            if stream.write(copy) != len(copy):
                raise OSError("Incomplete write of recovered registry hive")
        os.replace(provisional, destination)
    except BaseException:
        if provisional is not None:
            provisional.unlink(missing_ok=True)
        folder.rmdir()
        raise
    return destination


def _log_report(evidence: RegistryEvidence, digest: str | None = None, **diagnostic: Any) -> dict[str, Any]:
    return {**evidence.report(digest), "format": None, "reason": None, **diagnostic}


def _read_logs(
    selected: dict[str, RegistryEvidence], records: dict[str, dict[str, Any]],
    log_limit: int, budget: int, include_hashes: bool,
) -> tuple[list[tuple[str, bytes]], str | None]:
    declared = 0
    batches = defaultdict(list)
    for slot, evidence in selected.items():
        if evidence.declared_size is not None:
            declared += evidence.declared_size
            if evidence.declared_size > log_limit or declared > budget:
                records[slot].update(disposition="rejected", reason="limit_exceeded")
                return [], "limit_exceeded"
        if evidence.extract is not None:
            batches[evidence.extract].append((slot, evidence))

    for extract, batch in batches.items():
        try:
            extract([evidence for _, evidence in batch])
        except OSError as error:
            reason = getattr(error, "reason", "io_error")
            for slot, _ in batch:
                records[slot].update(disposition="rejected", reason=reason, error=str(error))
            return [], reason

    logs = []
    for slot, evidence in selected.items():
        try:
            data = _read_log(evidence, min(log_limit, budget))
        except OSError as error:
            reason = getattr(error, "reason", "io_error")
            records[slot].update(disposition="rejected", reason=reason, error=str(error))
            return [], reason
        budget -= len(data)
        if include_hashes:
            records[slot]["sha256"] = hashlib.sha256(data).hexdigest()
        logs.append((slot, data))
    return logs, None


def prepare_registry_hive(
    primary: RegistryEvidence,
    selection: RegistryLogSelection | Callable[[], RegistryLogSelection],
    work_dir: Path,
    *,
    include_hashes: bool = True,
) -> PreparedRegistryHive | None:
    """Probe selected evidence, then read logs and stage a copy for a dirty hive."""
    import dfir_ogre_common

    started = time.perf_counter_ns()
    hive_limit = getattr(dfir_ogre_common, "REGISTRY_REPLAY_MAX_HIVE_BYTES", 256 * 1024 * 1024)
    log_limit = getattr(dfir_ogre_common, "REGISTRY_REPLAY_MAX_LOG_BYTES", 128 * 1024 * 1024)
    input_limit = getattr(dfir_ogre_common, "REGISTRY_REPLAY_MAX_INPUT_BYTES", 512 * 1024 * 1024)
    report: dict[str, Any] = {
        "engine_ms": 0.0, "entries_applied": 0, "logs": [], "primary_sequences": None,
        "last_applied_sequence": None, "recovered_sequences": None, "reason": None,
    }
    primary_digest = copy_digest = None
    effective = primary.path
    recognized = False
    try:
        with _stable_file(primary) as (stream, size):
            header = stream.read(_HEADER_SIZE)
            if header[:4] != b"regf":
                return None
            recognized = True
            probe = getattr(dfir_ogre_common, "probe_registry_hive", None)
            if probe is None:
                raise RegistryInputError("unsupported", "The installed common library has no registry replay support")
            diagnostic = json.loads(probe(header, size))
            if diagnostic["status"] == "not_hive":
                return None
            report.update(diagnostic)
            native_logs = []
            if report["status"] == "dirty":
                try:
                    selected = selection() if callable(selection) else selection
                except OSError as error:
                    selected = RegistryLogSelection(reason=getattr(error, "reason", "io_error"))
                    report["error"] = str(error)
                basename = _names(primary)[0]
                report["logs"] = [
                    _log_report(evidence, slot=_candidate_slot(basename, evidence), disposition="rejected", reason=reason)
                    for evidence, reason in selected.rejected
                ]
                records = {
                    slot: _log_report(evidence, slot=slot, disposition="ignored")
                    for slot, evidence in selected.logs.items()
                }
                report["logs"].extend(records.values())
                if not selected.logs:
                    reason = selected.reason or "no_logs"
                elif size > min(hive_limit, input_limit):
                    reason = "limit_exceeded"
                else:
                    native_logs, reason = _read_logs(
                        selected.logs, records, log_limit, input_limit - size, include_hashes
                    )
                if reason is not None:
                    report.update(status="unrecovered", reason=reason)
                    for record in records.values():
                        if record["reason"] is None:
                            record["reason"] = reason
            digest = None
            if native_logs:
                stream.seek(0)
                body = stream.read(size + 1)
                if len(body) != size or body[:len(header)] != header:
                    raise RegistryInputError("input_changed", "Registry hive size changed")
                if include_hashes:
                    digest = hashlib.sha256(body).hexdigest()
            elif include_hashes:
                digest = _read_digest(stream, header, size)
        primary_digest = digest
        if native_logs:
            recover = getattr(dfir_ogre_common, "recover_registry_hive", None)
            if recover is None:
                raise RegistryInputError("unsupported", "The installed common library has no registry replay support")
            engine_start = time.perf_counter_ns()
            try:
                copy, native_report = recover(body, native_logs)
            finally:
                report["engine_ms"] = (time.perf_counter_ns() - engine_start) / 1_000_000
            diagnostic = json.loads(native_report)
            for log in diagnostic.pop("logs", []):
                records[log["slot"]].update(log)
            report.update(diagnostic)
            if copy is not None:
                effective = _publish_copy(primary, copy, work_dir)
                if include_hashes:
                    copy_digest = hashlib.sha256(copy).hexdigest()
    except OSError as error:
        if not recognized:
            return None
        report.update(status="unrecovered", reason=getattr(error, "reason", "io_error"), error=str(error))
    except MemoryError:
        report.update(status="unrecovered", reason="limit_exceeded")
    report.update(
        primary=primary.report(primary_digest),
        association="getthis" if primary.indexed else "physical_siblings",
        copy_sha256=copy_digest,
        effective_sha256=copy_digest or primary_digest,
        preparation_ms=(time.perf_counter_ns() - started) / 1_000_000,
    )
    return PreparedRegistryHive(effective, report)
