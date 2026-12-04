import csv
import re
from dataclasses import dataclass, field, replace
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Collection, Optional

from .configuration import Mapping
from .ese_replay import EseEvidenceIndex
from .registry_replay import RegistryEvidence, RegistryEvidenceIndex


WINDOWS_SHORT_FILE_PATTERN = re.compile(".*~[0-9]+\\.[a-zA-Z0-9_]+", re.IGNORECASE)
EXTRACT_BATCH_SIZE = 10000
FILE_NAME_MAPPING = "GetThis.csv"
INNER_TEMP_ARCHIVE = ".inner"


@dataclass
class OriginalNameMapping:
    archive: str
    sample_name: str
    original_name: str
    creation_date: Optional[str]
    modification_date: Optional[str]
    vss: str
    index_member: str | None = None
    volume_id: str | None = None
    parent_frn: str | None = None
    attribute_type: str | None = None
    attribute_name: str | None = None


@dataclass
class FileMapping:
    file: str
    archive_name: str
    archive_file: str
    original_file: Optional[str]
    original_creation_date: Optional[str]
    original_modification_date: Optional[str]
    mapping: Mapping
    vss: Optional[str]
    error: Optional[str]
    relative_path: str = ""
    registry_evidence: RegistryEvidence | None = None


@dataclass
class UnpackResult:
    valid_mapping: list[FileMapping]
    errors: list[str]
    registry_evidence: RegistryEvidenceIndex | None = None
    ese_evidence: EseEvidenceIndex | None = None


@dataclass
class NestedArchive:
    path: str
    error: Optional[str]
    member: str | None = None


@dataclass
class OriginalFileMappingResult:
    name_mapping: list[OriginalNameMapping]
    errors: list[str]
    evidence_mapping: list[OriginalNameMapping] = field(default_factory=list)


def read_getthis_mappings(
    csv_file: str | Path, archive: str, sample_parent: str = "", *,
    index_member: str | None = None, registry_replay: bool = False,
) -> OriginalFileMappingResult:
    """Read original names, resolving samples relative to their collection CSV."""
    result = OriginalFileMappingResult([], [])
    required = {"SampleName", "FullName", "CreationDate", "LastModificationDate", "SnapshotID"}
    with open(csv_file, encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream)
        if reader.fieldnames is None:
            raise ValueError(
                "Empty GetThis index: original file metadata is unavailable."
            )
        missing = required - set(reader.fieldnames)
        if missing:
            raise ValueError(f"Missing columns in '{csv_file}': {', '.join(sorted(missing))}")
        for row_number, row in enumerate(reader, start=2):
            sample = row["SampleName"]
            if not sample:
                continue
            skip_mapping = row.get("AttrType") == "$EA" or row.get("SizeInBytes") == "0"
            if skip_mapping and not registry_replay:
                continue
            relative = PurePosixPath(sample.replace("\\", "/"))
            if (
                "\x00" in sample
                or relative.is_absolute()
                or PureWindowsPath(sample).drive
                or not relative.parts
                or ".." in relative.parts
            ):
                result.errors.append(
                    f"Unsafe SampleName '{sample}' in '{csv_file}', row {row_number}"
                )
                continue
            if any(row[column] is None for column in required):
                result.errors.append(f"Incomplete row {row_number} in '{csv_file}'")
                continue
            original = OriginalNameMapping(
                archive,
                (PurePosixPath(sample_parent) / relative).as_posix(),
                row["FullName"],
                row["CreationDate"] or None,
                row["LastModificationDate"] or None,
                row["SnapshotID"],
                index_member if index_member is not None else str(csv_file),
                row.get("VolumeID"),
                row.get("ParentFRN"),
                row.get("AttrType"),
                row.get("AttrName"),
            )
            if not skip_mapping:
                result.name_mapping.append(original)
            if registry_replay:
                result.evidence_mapping.append(original)
    return result


def registry_evidence_for_member(
    base: RegistryEvidence, rows: Collection[OriginalNameMapping],
) -> tuple[RegistryEvidence, ...]:
    """Keep every competing identity for a collected member."""
    if not rows:
        return (base,)
    evidence = {}
    for row in rows:
        key = (
            row.original_name.replace("/", "\\").casefold(), row.index_member,
            (row.volume_id or "").casefold(), row.vss.casefold(),
            (row.parent_frn or "").casefold(),
            (row.attribute_type.casefold() if row.attribute_type is not None else None),
            (row.attribute_name or "").casefold(),
        )
        evidence.setdefault(key, replace(
            base, index_member=row.index_member, original_path=row.original_name,
            volume_id=row.volume_id, snapshot_id=row.vss, parent_frn=row.parent_frn,
            attribute_type=row.attribute_type, attribute_name=row.attribute_name,
        ))
    result = tuple(evidence.values())
    if len(result) <= 1:
        return result

    # GetThis can report the NTFS 8.3 alias and long name for the same sample.
    # Require the directory and all other provenance to agree.
    paths = [PureWindowsPath(item.original_path) for item in result]
    long_names = [
        (item, path) for item, path in zip(result, paths)
        if not WINDOWS_SHORT_FILE_PATTERN.fullmatch(path.name)
    ]
    if len(long_names) == 1:
        preferred, long_path = long_names[0]
        if all(
            item is preferred or (
                path.parent == long_path.parent
                and re.fullmatch(r"[a-z0-9_]{1,6}~[0-9]+", path.stem, re.IGNORECASE)
                and path.suffix.casefold() == long_path.suffix.casefold()
                and long_path.stem.casefold().startswith(path.stem.casefold().rsplit("~", 1)[0])
                and replace(item, original_path=preferred.original_path) == preferred
            )
            for item, path in zip(result, paths)
        ):
            return (preferred,)
    return tuple(replace(item, provenance_error="ambiguous") for item in result)


def source_relative_parent(
    member_path: str, nested_archive_member: str | None = None
) -> str:
    """Return the logical parent of an archive member, without temp paths."""
    parent = PurePosixPath(member_path.replace("\\", "/")).parent
    parts = []
    if nested_archive_member:
        nested = PurePosixPath(nested_archive_member.replace("\\", "/"))
        parts.append(nested.with_suffix("").as_posix())
    if parent != PurePosixPath("."):
        parts.append(parent.as_posix())
    return "/".join(parts)


def partition_mappings(
    mappings: Collection[Mapping],
) -> tuple[list[Mapping], list[Mapping]]:
    archive_file_mapping: list[Mapping] = []
    original_file_mapping: list[Mapping] = []

    for mapping in mappings:
        if mapping.archive_file_pattern:
            archive_file_mapping.append(mapping)
        elif mapping.original_file_pattern:
            original_file_mapping.append(mapping)

    return archive_file_mapping, original_file_mapping


def compile_mapping_pattern(mapping: Mapping, field_name: str) -> re.Pattern:
    pattern_text = getattr(mapping, field_name)
    try:
        return re.compile(pattern_text, re.IGNORECASE)
    except Exception as error:
        raise Exception(
            f"{error} in {field_name} regex:'{pattern_text}', mapping_label:'{mapping.mapping_label}'"
        )


def build_original_lookup(
    original_files: list[OriginalNameMapping],
) -> dict[str, OriginalNameMapping]:
    file_dict: dict[str, OriginalNameMapping] = {}
    for original in original_files:
        inserted = file_dict.get(original.sample_name, None)
        if inserted:
            if WINDOWS_SHORT_FILE_PATTERN.match(inserted.original_name):
                file_dict[original.sample_name] = original
        else:
            file_dict[original.sample_name] = original
    return file_dict
