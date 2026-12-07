"""Find the SYSTEM hive for an artifact's installation and snapshot."""

from collections import defaultdict
from dataclasses import dataclass
from pathlib import PurePosixPath, PureWindowsPath
from uuid import UUID

from dfir_ogre_common import resolve_getthis_sample

from .registry_replay import RegistryEvidence, _member_name, _windows_path


_SYSTEM_PATH = ("windows", "system32", "config", "system")
_LOOSE_WINDOWS_DIRS = {"windows", "users", "programdata", "documents and settings"}
_PROFILE_HIVES = {"ntuser.dat", "ntuser.man"}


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
    try:
        encoded_name, volume, snapshot = resolve_getthis_sample(
            _member_name(evidence), evidence.volume_id, evidence.snapshot_id
        )
        snapshot_id = UUID(snapshot)
    except ValueError:
        return None
    if windows_path is None and (
        evidence.original_path
        or evidence.source_kind != "orc"
        or encoded_name is None
        or evidence.attribute_name
        or (
            evidence.attribute_type is not None
            and evidence.attribute_type.casefold() != "$data"
        )
    ):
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
        return (*evidence.capture_scope, snapshot)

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

    def select(
        self,
        primary: RegistryEvidence,
        *,
        allow_profile_volume: bool = False,
    ) -> RegistryEvidence | None:
        if primary.provenance_error:
            return None
        if primary.indexed or primary.source_kind == "orc":
            capture = _capture(primary)
            if capture is None:
                return None
            same_snapshot = self._indexed.get(
                self._index_key(primary, capture.snapshot), ()
            )
            candidates: list[RegistryEvidence] | tuple[RegistryEvidence, ...] = [
                candidate
                for candidate_capture, candidate in same_snapshot
                if capture.matches(candidate_capture)
            ]
            if not candidates and allow_profile_volume and primary.indexed:
                path = _local_windows_path(primary)
                if path is not None and path.name.casefold() in _PROFILE_HIVES:
                    candidates = [candidate for _, candidate in same_snapshot]
        else:
            parts = _loose_parts(primary)
            candidates = ()
            for index in range(len(parts) - 2, -1, -1):
                directory = parts[index].casefold()
                if directory not in _LOOSE_WINDOWS_DIRS:
                    continue
                candidates = self._loose.get((primary.source_id, parts[:index]), ())
                if candidates or (
                    directory == "windows"
                    and index == len(parts) - 3
                    and parts[index + 1].casefold() == "inf"
                ):
                    # Windows/INF anchors its own installation even when SYSTEM is absent.
                    break
        unique = tuple(dict.fromkeys(candidates))
        if len(unique) == 1 and not unique[0].provenance_error:
            return unique[0]
        return None
