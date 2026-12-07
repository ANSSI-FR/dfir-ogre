"""Select collected files using member names and GetThis original paths."""

import csv
import os
import re
from collections import defaultdict
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import TYPE_CHECKING, Sequence

from .configuration import Configuration, Mapping
from .logging import configured_log_paths
from .orc_mapping import (
    FILE_NAME_MAPPING,
    WINDOWS_SHORT_FILE_PATTERN,
    FileMapping,
    OriginalNameMapping,
    UnpackResult,
    build_original_lookup,
    compile_mapping_pattern,
    read_getthis_mappings,
    registry_evidence_for_member,
)
from .registry_replay import RegistryEvidence, RegistryEvidenceIndex
from .source_timezone_evidence import SourceTimezoneEvidenceIndex
from .sqlite_wal_evidence import SQLiteWalEvidenceIndex

if TYPE_CHECKING:
    from .run_preparation import RunConfigGrouper, VariableResolver


_DYNAMIC_OUTPUT_VALUE = re.compile(r"\$(?:relative_path|file_name|parser)\b")


def validate_folder_root(folder: str) -> Path:
    """Resolve and establish that the source directory can be enumerated."""
    if not folder:
        raise ValueError("Folder path is empty")
    root = Path(folder).resolve(strict=True)
    if not root.is_dir():
        raise ValueError(f"'{folder}' is not a directory")
    if not root.name:
        raise ValueError(f"'{folder}' has no usable folder name")
    with os.scandir(root) as entries:
        next(entries, None)
    return root


def _classify_destination(root: Path, destination: Path, label: str) -> Path | None:
    resolved = destination.resolve(strict=False)
    if resolved == root or resolved in root.parents:
        raise ValueError(f"{label} '{destination}' contains the input folder")
    if root in resolved.parents:
        return resolved
    return None


def _classify_output_template(root: Path, template: str) -> Path | None:
    parts = Path(template).parts
    first_dynamic = next(
        (index for index, component in enumerate(parts) if _DYNAMIC_OUTPUT_VALUE.search(component)),
        None,
    )
    if first_dynamic is None:
        return _classify_destination(root, Path(template), "Output folder")
    if ".." in parts:
        raise ValueError(f"Dynamic output folder '{template}' cannot contain '..'")

    fixed_prefix = Path(*parts[:first_dynamic]).resolve(strict=False)
    if fixed_prefix == root:
        raise ValueError(
            f"Dynamic output folder '{template}' has no separate area to exclude"
        )
    if root in fixed_prefix.parents:
        return fixed_prefix
    if fixed_prefix in root.parents:
        next_root_component = root.relative_to(fixed_prefix).parts[0]
        dynamic_component = parts[first_dynamic]
        matches = list(_DYNAMIC_OUTPUT_VALUE.finditer(dynamic_component))
        literal_start = dynamic_component[: matches[0].start()]
        literal_end = dynamic_component[matches[-1].end() :]
        if next_root_component.startswith(literal_start) and next_root_component.endswith(
            literal_end
        ):
            raise ValueError(
                f"Dynamic output folder '{template}' could overlap the input folder"
            )
    return None


def plan_folder_exclusions(
    root: Path,
    configuration: Configuration,
    resolver: "VariableResolver",
    conf_file: str,
) -> tuple[Path, ...]:
    """Validate write areas and reserve those strictly inside the source."""
    excluded: list[Path] = []

    def reserve(destination: Path, label: str) -> None:
        inside = _classify_destination(root, destination, label)
        if inside is not None:
            excluded.append(inside)

    source_name = root.name
    base_output = (
        configuration.output_folder.replace("$computer_name", resolver.outcome.computer_name)
        .replace("$archive_name", source_name)
        .replace("$timestamp", resolver.timestamp)
    )
    base_area = _classify_output_template(root, base_output)
    if base_area is not None:
        excluded.append(base_area)
    reserve(Path(resolver.resolve_report_folder()), "Report folder")
    reserve(Path(configuration.temp_folder).parent, "Temporary root")
    reserve(Path(configuration.temp_folder), "Temporary run folder")
    for log_path in configured_log_paths(conf_file):
        reserve(log_path, "Log file")

    for mapping in configuration.mapping:
        for output_name in mapping.output:
            output = resolver.resolve_archive_output(
                configuration.output[output_name], str(root), source_name=source_name
            )
            template = (
                output.output_folder.replace("$mapping_label", mapping.mapping_label)
                .replace("$computer_name", resolver.outcome.computer_name)
            )
            inside = _classify_output_template(root, template)
            if inside is not None:
                excluded.append(inside)

    return tuple(dict.fromkeys(excluded))


def validate_concrete_folder_outputs(
    root: Path,
    runs: "RunConfigGrouper",
    exclusions: Sequence[Path] | None = None,
) -> None:
    """Keep mapped output folders and basenames inside validated write areas."""
    for run in runs.map.values():
        for entry in run.batch_entries:
            for output in entry.run_config.output:
                folder = Path(output.output_folder)
                # Writers append data-type/format suffixes before joining the basename.
                file_parent = (folder / f"{output.base_file_name}.output").parent
                for destination in (folder, file_parent):
                    inside = _classify_destination(
                        root, destination, "Mapped output folder"
                    )
                    if inside is not None and exclusions is not None and not any(
                        inside == area or area in inside.parents for area in exclusions
                    ):
                        raise ValueError(
                            f"Mapped output folder '{destination}' was not excluded before scanning"
                        )


def _folder_originals(
    root: Path, files: Sequence[Path], errors: list[str],
    evidence_rows: dict[str, list[OriginalNameMapping]] | None = None,
    unreadable_indexes: set[PurePosixPath] | None = None,
) -> tuple[dict[str, list[OriginalNameMapping]], set[str]]:
    available = {path.relative_to(root).as_posix() for path in files}
    originals: dict[str, list[OriginalNameMapping]] = {}
    owners: dict[str, Path] = {}
    ambiguous: set[str] = set()
    seen: set[tuple] = set()
    for index in files:
        if index.name.casefold() != FILE_NAME_MAPPING.casefold():
            continue
        relative = index.relative_to(root).as_posix()
        parent = PurePosixPath(relative).parent
        try:
            loaded = read_getthis_mappings(
                index, str(index), parent.as_posix(), index_member=relative,
                registry_replay=evidence_rows is not None,
            )
        except (OSError, ValueError, csv.Error) as error:
            errors.append(f"Cannot read '{index}': {error}")
            if unreadable_indexes is not None:
                unreadable_indexes.add(parent)
            continue
        errors.extend(loaded.errors)
        if loaded.errors and unreadable_indexes is not None:
            unreadable_indexes.add(parent)
        if evidence_rows is not None:
            for original in loaded.evidence_mapping:
                if original.sample_name in available:
                    evidence_rows[original.sample_name].append(original)
        for original in loaded.name_mapping:
            sample = original.sample_name
            if sample not in available:
                errors.append(f"Sample '{sample}' from '{index}' is missing or excluded")
                continue
            if sample in ambiguous:
                continue
            if sample in owners and owners[sample] != index:
                errors.append(f"Ambiguous GetThis.csv indices for sample '{sample}'")
                ambiguous.add(sample)
                originals.pop(sample, None)
                continue
            owners[sample] = index
            identity = (
                sample,
                original.original_name,
                original.creation_date,
                original.modification_date,
                original.vss,
            )
            if identity not in seen:
                seen.add(identity)
                originals.setdefault(sample, []).append(original)
    return originals, ambiguous


def scan_folder(
    root: Path, mappings: Sequence[Mapping], exclusions: Sequence[Path], *,
    registry_replay: bool = False,
    sqlite_wal: bool = False,
    source_timezone: bool = False,
) -> UnpackResult:
    """Snapshot regular files without following links, then apply mapping regexes."""
    patterns = [
        (
            mapping,
            compile_mapping_pattern(
                mapping,
                "archive_file_pattern" if mapping.archive_file_pattern else "original_file_pattern",
            ),
        )
        for mapping in mappings
    ]
    errors: list[str] = []
    files: list[Path] = []
    unreadable_indexes: set[PurePosixPath] = set()
    inventory_enabled = registry_replay or sqlite_wal or source_timezone

    def excluded(path: Path) -> bool:
        return any(path == area or area in path.parents for area in exclusions)

    def collect(directory: Path) -> None:
        try:
            with os.scandir(directory) as iterator:
                entries = sorted(iterator, key=lambda entry: entry.name)
        except OSError as error:
            if directory == root:
                raise
            errors.append(f"Cannot scan '{directory}': {error}")
            return

        for entry in entries:
            path = Path(entry.path)
            if excluded(path):
                continue
            try:
                if entry.is_symlink():
                    if inventory_enabled and entry.name.casefold() == FILE_NAME_MAPPING.casefold():
                        unreadable_indexes.add(PurePosixPath(directory.relative_to(root).as_posix()))
                    continue
                if entry.is_dir(follow_symlinks=False):
                    collect(path)
                elif entry.is_file(follow_symlinks=False):
                    files.append(path)
            except OSError as error:
                errors.append(f"Cannot inspect '{path}': {error}")

    collect(root)
    files.sort(key=lambda path: path.relative_to(root).as_posix())
    evidence_rows = defaultdict(list) if inventory_enabled else None
    registry_inventory = RegistryEvidenceIndex() if registry_replay else None
    sqlite_inventory = SQLiteWalEvidenceIndex() if sqlite_wal else None
    timezone_inventory = SourceTimezoneEvidenceIndex() if source_timezone else None
    originals, ambiguous = _folder_originals(
        root, files, errors, evidence_rows, unreadable_indexes if inventory_enabled else None,
    )
    preferred = build_original_lookup(
        [original for group in originals.values() for original in group]
    )
    selected: list[FileMapping] = []
    for source in files:
        relative = source.relative_to(root).as_posix()
        parent = PurePosixPath(relative).parent.as_posix()
        if parent == ".":
            parent = ""
        primary = None
        if evidence_rows is not None:
            rows = evidence_rows.get(relative, ())
            blocked = not rows and any(
                parent in unreadable_indexes for parent in PurePosixPath(relative).parents
            )
            evidence = registry_evidence_for_member(
                RegistryEvidence(
                    source, "folder", str(root), None, None, relative, root=root,
                    provenance_error="incomplete_provenance" if blocked else None,
                ),
                rows,
            )
            for candidate in evidence:
                if registry_inventory is not None:
                    registry_inventory.add(candidate)
                if sqlite_inventory is not None:
                    sqlite_inventory.add(candidate)
                if timezone_inventory is not None:
                    timezone_inventory.add(candidate)
            primary = evidence[0]
        for mapping, pattern in patterns:
            candidates = (
                originals.get(relative, [])
                if mapping.original_file_pattern
                else [preferred.get(relative)]
            )
            if not candidates and mapping.match_folder_path and relative not in ambiguous:
                candidates = [None]
            for original in candidates:
                if mapping.original_file_pattern:
                    if original is None:
                        name = str(PureWindowsPath(relative))
                    else:
                        name = original.original_name
                    if mapping.skip_short_name and WINDOWS_SHORT_FILE_PATTERN.match(name):
                        continue
                else:
                    name = relative
                if not pattern.match(name):
                    continue
                selected.append(
                    FileMapping(
                        file=str(source),
                        archive_name="",
                        archive_file=relative,
                        original_file=original.original_name if original else None,
                        original_creation_date=(
                            original.creation_date if original else None
                        ),
                        original_modification_date=(
                            original.modification_date if original else None
                        ),
                        mapping=mapping,
                        vss=original.vss if original else None,
                        error=None,
                        relative_path=parent,
                        registry_evidence=primary,
                        volume_id=original.volume_id if original else None,
                        index_member=original.index_member if original else None,
                    )
                )
    return UnpackResult(selected, errors, registry_inventory, sqlite_inventory, timezone_inventory)
