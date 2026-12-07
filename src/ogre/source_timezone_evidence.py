"""Find the SYSTEM hive for an artifact's installation and snapshot."""

from collections import defaultdict
from dataclasses import dataclass
from pathlib import PurePosixPath, PureWindowsPath
from uuid import UUID

from .getthis_evidence import (
    getthis_member_identifiers,
    normalize_snapshot,
    normalize_volume,
)
from .registry_replay import RegistryEvidence, _member_name, _windows_path


_SYSTEM_PATH = ("windows", "system32", "config", "system")
_LOOSE_WINDOWS_DIRS = {"windows", "users", "programdata", "documents and settings"}


def _local_windows_path(evidence: RegistryEvidence) -> PureWindowsPath | None:
    path = _windows_path(evidence)
    if path and not path.drive.startswith("\\"):
        return path
    return None


def _loose_parts(evidence: RegistryEvidence) -> tuple[str, ...]:
    if evidence.source_kind != "folder" or evidence.indexed:
        return ()
    return PurePosixPath(evidence.member_path).parts


@dataclass(frozen=True)
class _Capture:
    snapshot: UUID
    volume: str
    drive: str

    def matches(self, other: "_Capture") -> bool:
        if self.volume and other.volume and self.volume != other.volume:
            return False
        if self.drive and other.drive and self.drive != other.drive:
            return False
        # A VSS ID identifies a particular volume snapshot. For the live
        # sentinel, require positive evidence of a shared volume or drive.
        return (
            self.snapshot.int != 0
            or bool(self.volume and other.volume)
            or bool(self.drive and other.drive)
        )


def _capture(evidence: RegistryEvidence) -> _Capture | None:
    windows_path = _local_windows_path(evidence)
    encoded = getthis_member_identifiers(_member_name(evidence))
    if windows_path is None and (
        evidence.original_path
        or evidence.source_kind != "orc"
        or encoded is None
        or evidence.attribute_name
        or (
            evidence.attribute_type is not None
            and evidence.attribute_type.casefold() != "$data"
        )
    ):
        return None
    raw_snapshot = (evidence.snapshot_id or "").strip()
    raw_volume = (evidence.volume_id or "").strip()
    snapshot = normalize_snapshot(raw_snapshot)
    volume = normalize_volume(raw_volume)
    if (raw_snapshot and not snapshot) or (raw_volume and not volume):
        return None
    if encoded is not None:
        encoded_volume, encoded_snapshot = encoded
        if (volume and volume != encoded_volume) or (
            snapshot and snapshot != encoded_snapshot
        ):
            return None
        volume = volume or encoded_volume
        snapshot = snapshot or encoded_snapshot
    try:
        snapshot_id = UUID(snapshot)
    except ValueError:
        return None
    drive = windows_path.drive.casefold() if windows_path else ""
    return _Capture(snapshot_id, volume, drive)


class SourceTimezoneEvidenceIndex:
    def __init__(self) -> None:
        self._indexed: dict[tuple, list[tuple[_Capture, RegistryEvidence]]] = (
            defaultdict(list)
        )
        self._loose: dict[tuple, list[RegistryEvidence]] = defaultdict(list)

    @staticmethod
    def match(evidence: RegistryEvidence) -> bool:
        if evidence.indexed:
            path = _local_windows_path(evidence)
            return (
                path is not None
                and tuple(part.casefold() for part in path.parts[1:]) == _SYSTEM_PATH
            )
        return (
            tuple(part.casefold() for part in _loose_parts(evidence)[-4:])
            == _SYSTEM_PATH
        )

    @staticmethod
    def _index_key(evidence: RegistryEvidence, snapshot: UUID) -> tuple:
        # A folder can hold multiple images. A collection index ties samples
        # together without assuming that independent GetThis exports share a host.
        folder_index = (
            evidence.index_member if evidence.source_kind == "folder" else None
        )
        return evidence.source_kind, evidence.source_id, folder_index, snapshot

    def add(self, evidence: RegistryEvidence) -> None:
        if not self.match(evidence):
            return
        if evidence.indexed:
            capture = _capture(evidence)
            if capture is not None:
                self._indexed[self._index_key(evidence, capture.snapshot)].append(
                    (capture, evidence)
                )
        else:
            installation = _loose_parts(evidence)[:-4]
            self._loose[evidence.source_id, installation].append(evidence)

    def select(self, primary: RegistryEvidence) -> RegistryEvidence | None:
        if primary.provenance_error:
            return None
        if primary.indexed or primary.source_kind == "orc":
            capture = _capture(primary)
            if capture is None:
                return None
            candidates = [
                candidate
                for candidate_capture, candidate in self._indexed.get(
                    self._index_key(primary, capture.snapshot), ()
                )
                if capture.matches(candidate_capture)
            ]
        else:
            parts = _loose_parts(primary)
            installation = next(
                (
                    parts[:index]
                    for index, part in enumerate(parts[:-1])
                    if part.casefold() in _LOOSE_WINDOWS_DIRS
                ),
                None,
            )
            if installation is None:
                return None
            candidates = self._loose.get((primary.source_id, installation), ())
        unique = tuple(dict.fromkeys(candidates))
        if len(unique) == 1 and not unique[0].provenance_error:
            return unique[0]
        return None
