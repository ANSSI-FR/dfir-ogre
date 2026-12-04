"""Find SQLite WAL companions with matching collection provenance."""

import os
import re
from collections import defaultdict
from collections.abc import Callable
from pathlib import Path, PureWindowsPath

from .registry_replay import (
    RegistryEvidence,
    RegistryInputError,
    _member_name,
    _physical_parent,
    _windows_path,
)

_WAL_SUFFIX = "-wal"
_GETTHIS_MEMBER = re.compile(
    r"(?P<volume>[0-9a-f]+)_[0-9a-f]+_[0-9a-f]+_[0-9]+_.+_"
    r"\{(?P<snapshot>[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12})\}\.data"
)


def _snapshot(evidence: RegistryEvidence) -> str:
    return (evidence.snapshot_id or "").strip("{}").casefold()


def _volume(value: str | None) -> str:
    hex_volume = (value or "").casefold().removeprefix("0x")
    return hex_volume.lstrip("0") or ("0" if hex_volume else "")


def _filename(evidence: RegistryEvidence) -> str:
    if evidence.original_path is not None:
        return PureWindowsPath(evidence.original_path).name.partition(":")[0].casefold()
    return _member_name(evidence)


def _wal_base(evidence: RegistryEvidence) -> str | None:
    name = _filename(evidence)
    if name.endswith(_WAL_SUFFIX) and len(name) > len(_WAL_SUFFIX):
        return name[: -len(_WAL_SUFFIX)]
    return None


def _check_provenance(evidence: RegistryEvidence) -> None:
    if evidence.provenance_error:
        raise RegistryInputError(
            evidence.provenance_error,
            f"Cannot establish provenance of {evidence.member_path}",
        )
    snapshot = _snapshot(evidence)
    encoded = _GETTHIS_MEMBER.fullmatch(_member_name(evidence))
    if evidence.indexed and not (
        _windows_path(evidence) and _volume(evidence.volume_id) and snapshot
    ):
        raise RegistryInputError(
            "incomplete_provenance",
            f"Incomplete SQLite GetThis provenance: {evidence.member_path}",
        )
    if encoded and (
        encoded["snapshot"] != snapshot
        or _volume(encoded["volume"]) != _volume(evidence.volume_id)
    ):
        raise RegistryInputError(
            "incomplete_provenance",
            f"SQLite volume or snapshot conflicts with GetThis member: {evidence.member_path}",
        )


class SQLiteWalEvidenceIndex:
    def __init__(self) -> None:
        self._candidates: dict[tuple[object, ...], list[RegistryEvidence]] = (
            defaultdict(list)
        )

    @staticmethod
    def match(evidence: RegistryEvidence) -> bool:
        return _wal_base(evidence) is not None

    @staticmethod
    def _key(evidence: RegistryEvidence, name: str) -> tuple[object, ...]:
        capture = (evidence.source_kind, evidence.source_id)
        if evidence.indexed:
            return (
                *capture,
                name,
                PureWindowsPath(evidence.original_path or "").parent,
                _volume(evidence.volume_id),
                _snapshot(evidence),
            )
        return (*capture, name, evidence.container_member, _physical_parent(evidence))

    def add(self, evidence: RegistryEvidence) -> None:
        base = _wal_base(evidence)
        if base is not None:
            self._candidates[self._key(evidence, base)].append(evidence)

    def select(self, primary: RegistryEvidence) -> RegistryEvidence | None:
        _check_provenance(primary)
        candidates = [
            candidate
            for candidate in dict.fromkeys(
                self._candidates.get(self._key(primary, _filename(primary)), ())
            )
            if not (primary.parent_frn and candidate.parent_frn)
            or primary.parent_frn.casefold() == candidate.parent_frn.casefold()
        ]
        if len(candidates) > 1:
            raise RegistryInputError(
                "ambiguous", f"Multiple SQLite WAL candidates for {primary.member_path}"
            )
        if candidates:
            wal = candidates[0]
            _check_provenance(wal)
            return wal
        return None


def plugin_sqlite_evidence(
    path: Path,
) -> tuple[RegistryEvidence, Callable[[], RegistryEvidence | None]]:
    root = path.absolute().parent.resolve()
    primary = RegistryEvidence(
        root / path.name, "plugin", str(root), None, None, path.name, root=root
    )

    def select() -> RegistryEvidence | None:
        expected = path.name.casefold() + _WAL_SUFFIX
        index = SQLiteWalEvidenceIndex()
        with os.scandir(root) as entries:
            for entry in entries:
                if entry.name.casefold() == expected:
                    index.add(
                        RegistryEvidence(
                            Path(entry.path),
                            "plugin",
                            str(root),
                            None,
                            None,
                            entry.name,
                            root=root,
                            provenance_error=None
                            if entry.is_file(follow_symlinks=False)
                            else "io_error",
                        )
                    )
        return index.select(primary)

    return primary, select
