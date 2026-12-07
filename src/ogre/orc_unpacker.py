import hashlib
import logging
import os
import tempfile
from collections import Counter, defaultdict
from dataclasses import replace
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Collection, Dict, List, Optional, Sequence

import py7zr
from dfir_ogre_common import FilesToExtract, extract_7z_file, extract_7z_files

from .configuration import Mapping
from .orc_mapping import (
    FILE_NAME_MAPPING,
    INNER_TEMP_ARCHIVE,
    WINDOWS_SHORT_FILE_PATTERN,
    FileMapping,
    NestedArchive,
    OriginalFileMappingResult,
    OriginalNameMapping,
    UnpackResult,
    build_original_lookup,
    compile_mapping_pattern,
    partition_mappings,
    read_getthis_mappings,
    registry_evidence_for_member,
    source_relative_parent,
)
from .registry_replay import RegistryEvidence, RegistryEvidenceIndex, RegistryInputError
from .sevenzip_rename_factory import (
    MAX_FILE_NAME_BYTE_LENGTH,
    need_rename,
    rename_file,
)
from .source_timezone_evidence import SourceTimezoneEvidenceIndex
from .sqlite_wal_evidence import SQLiteWalEvidenceIndex

logger = logging.getLogger(__name__)


class UnsafeArchivePathError(ValueError):
    pass


def _archive_member_parts(member_path: str) -> tuple[str, ...]:
    normalized = member_path.replace("\\", "/")
    posix_path = PurePosixPath(normalized)
    windows_path = PureWindowsPath(member_path)
    if (
        not member_path
        or "\x00" in member_path
        or posix_path.is_absolute()
        or windows_path.is_absolute()
        or windows_path.drive
    ):
        raise UnsafeArchivePathError(
            f"Unsafe archive member path '{member_path}'"
        )

    parts = posix_path.parts
    if not parts or any(part == ".." for part in parts):
        raise UnsafeArchivePathError(
            f"Unsafe archive member path '{member_path}'"
        )
    return parts


def _safe_archive_member_path(member_path: str, extraction_root: str) -> str:
    parts = _archive_member_parts(member_path)
    output_path = os.path.normpath(os.path.join(extraction_root, *parts))
    root_abs = os.path.realpath(extraction_root)
    output_abs = os.path.realpath(output_path)
    try:
        inside_root = os.path.commonpath([root_abs, output_abs]) == root_abs
    except ValueError:
        inside_root = False
    if not inside_root:
        raise UnsafeArchivePathError(
            f"Unsafe archive member path '{member_path}'"
        )
    return output_path


def _inner_archive_extract_folder(archive: str, extraction_root: str) -> str:
    """Keep each nested archive's full identity in a separate staging area."""
    member = Path(archive).relative_to(Path(extraction_root) / INNER_TEMP_ARCHIVE)
    return _safe_archive_member_path(
        member.as_posix(), os.path.join(extraction_root, ".contents")
    )


def _registry_member_path(member: str) -> str:
    parts = _archive_member_parts(member)
    if any(":" in part or part.endswith((".", " ")) for part in parts):
        raise UnsafeArchivePathError(f"Unsafe archive member path '{member}'")
    return PurePosixPath(*parts).as_posix()


def _archive_signature(path: str) -> tuple[int, ...]:
    metadata = os.stat(path)
    return metadata.st_dev, metadata.st_ino, metadata.st_size, metadata.st_mtime_ns, metadata.st_ctime_ns


def _companion_extractor(
    archive: str, password: str | None, archive_signature: tuple[int, ...],
    extraction_root: str,
):
    extracted: dict[Path, tuple[int, ...]] = {}

    def extract(evidence: Sequence[RegistryEvidence]) -> None:
        if _archive_signature(archive) != archive_signature:
            raise RegistryInputError("input_changed", f"Companion archive changed: {archive}")
        pending = []
        for log in evidence:
            target = log.path
            target_name = target.relative_to(extraction_root).as_posix()
            try:
                _safe_archive_member_path(target_name, extraction_root)
                if target.resolve() != target:
                    raise UnsafeArchivePathError(f"Companion extraction path traverses a link: {target_name}")
            except (UnsafeArchivePathError, RuntimeError) as error:
                raise RegistryInputError("input_changed", str(error)) from error
            if os.path.lexists(target):
                if target not in extracted or _archive_signature(str(target)) != extracted[target]:
                    raise RegistryInputError("ambiguous", f"Companion extraction target already exists: {target_name}")
            else:
                pending.append((log, target_name))
        if not pending:
            return

        try:
            os.makedirs(extraction_root, exist_ok=True)
            first, target_name = pending[0]
            if len(pending) == 1 and first.member_path == target_name:
                extract_7z_file(archive, first.member_path, extraction_root, password)
            else:
                selected = FilesToExtract()
                for log, target_name in pending:
                    selected.add(log.member_path, target_name)
                extract_7z_files(archive, selected, extraction_root, password)
            if _archive_signature(archive) != archive_signature:
                raise RegistryInputError("input_changed", f"Companion archive changed: {archive}")
            extracted.update({log.path: _archive_signature(str(log.path)) for log, _ in pending})
        except Exception as error:
            for log, _ in pending:
                log.path.unlink(missing_ok=True)
            if isinstance(error, RegistryInputError):
                raise
            raise RegistryInputError("io_error", f"Cannot extract companions from '{archive}': {error}") from error

    return extract


class _ArchiveEvidenceInventory:
    def __init__(
        self, source: str, source_signature: tuple[int, ...], extraction_root: str,
        nested_members: dict[str, str], *, registry_replay: bool, sqlite_wal: bool,
        source_timezone: bool,
    ):
        self.source = source
        self.source_signature = source_signature
        self.extraction_root = extraction_root
        self.nested_members = nested_members
        self.registry_index = RegistryEvidenceIndex() if registry_replay else None
        self.sqlite_wal_index = SQLiteWalEvidenceIndex() if sqlite_wal else None
        self.source_timezone_index = SourceTimezoneEvidenceIndex() if source_timezone else None
        self.timezone_hives: list[RegistryEvidence] = []
        self.by_destination: dict[tuple[Path, str], RegistryEvidence] = {}
        self.signatures = {source: source_signature}

    def collect(
        self, archive: str, password: str | None, archive_signature: tuple[int, ...],
        members, rows: list[OriginalNameMapping], unreadable: set[PurePosixPath],
    ) -> None:
        container = self.nested_members.get(archive)
        if container is None:
            content_root = os.path.join(self.extraction_root, ".files")
            log_root = os.path.join(self.extraction_root, ".registry-logs", ".files")
        else:
            content_root = _inner_archive_extract_folder(archive, self.extraction_root)
            log_root = _safe_archive_member_path(
                container, os.path.join(self.extraction_root, ".registry-logs", ".contents"),
            )
            self.signatures[archive] = archive_signature

        destinations: Counter[str] = Counter()
        available = []
        for member in members:
            try:
                name = _registry_member_path(member.filename)
                target = rename_file(name) if need_rename(name) else name
            except UnsafeArchivePathError:
                continue
            destinations[os.path.normcase(target)] += 1
            available.append((member, name, target))
        by_sample = defaultdict(list)
        for row in rows:
            by_sample[row.sample_name].append(row)
        extract_logs = _companion_extractor(archive, password, archive_signature, log_root)
        extract_hives = None

        for member, name, target in available:
            raw_member = member.filename
            evidence_rows = by_sample.get(name, ())
            reason = None
            if destinations[os.path.normcase(target)] > 1:
                reason = "ambiguous"
            elif not member.is_file or member.uncompressed is None or member.uncompressed < 0:
                reason = "io_error"
            elif not evidence_rows and any(parent in unreadable for parent in PurePosixPath(name).parents):
                reason = "incomplete_provenance"
            basename = target if container is not None else name
            path = Path(content_root, *PurePosixPath(basename).parts)
            evidence = registry_evidence_for_member(
                RegistryEvidence(
                    path, "orc", self.source, container, None, raw_member,
                    root=Path(self.extraction_root), provenance_error=reason,
                ),
                evidence_rows,
            )
            self.by_destination.setdefault((path, name), evidence[0])
            for candidate in evidence:
                if self.source_timezone_index is not None and self.source_timezone_index.match(candidate):
                    if extract_hives is None:
                        hive_root = Path(
                            self.extraction_root, ".source-timezone",
                            Path(content_root).relative_to(self.extraction_root),
                        )
                        extract_hives = _companion_extractor(
                            archive, password, archive_signature, str(hive_root),
                        )
                    self.timezone_hives.append(replace(
                        candidate, path=hive_root.joinpath(*PurePosixPath(target).parts),
                        declared_size=member.uncompressed, extract=extract_hives,
                    ))
                registry_log = self.registry_index is not None and candidate.log_candidate
                sqlite_log = self.sqlite_wal_index is not None and self.sqlite_wal_index.match(candidate)
                if not (registry_log or sqlite_log):
                    continue
                destination = Path(log_root, *PurePosixPath(target).parts)
                companion = replace(
                    candidate, path=destination, declared_size=member.uncompressed,
                    extract=extract_logs,
                )
                if registry_log:
                    self.registry_index.add(companion)
                if sqlite_log:
                    self.sqlite_wal_index.add(companion)

    def attach(self, mappings: list[FileMapping]) -> None:
        changed = set()
        for archive, signature in self.signatures.items():
            try:
                unchanged = _archive_signature(archive) == signature
            except OSError:
                unchanged = False
            if not unchanged:
                changed.add(self.nested_members.get(archive))
        selected = {}
        for mapping in mappings:
            name = PurePosixPath(mapping.archive_file.replace("\\", "/")).as_posix()
            mapping.registry_evidence = self.by_destination.get((Path(mapping.file), name))
            evidence = mapping.registry_evidence
            if evidence is not None:
                if None in changed or evidence.container_member in changed:
                    mapping.registry_evidence = replace(evidence, provenance_error="input_changed")
                elif self.source_timezone_index is not None and self.source_timezone_index.match(evidence):
                    selected[evidence.identity] = evidence

        if self.source_timezone_index is not None:
            for hive in self.timezone_hives:
                if None in changed or hive.container_member in changed:
                    hive = replace(hive, provenance_error="input_changed")
                elif (mapped := selected.get(hive.identity)) is not None and mapped.path.is_file():
                    hive = replace(hive, path=mapped.path, extract=None)
                self.source_timezone_index.add(hive)


def unpack_dfir_orc(
    archive: str,
    password: Optional[str],
    inner_archive_password: Optional[str],
    mapping: Collection[Mapping],
    temp_folder: str,
    *,
    registry_replay: bool = False,
    sqlite_wal: bool = False,
    source_timezone: bool = False,
) -> UnpackResult:
    """
    Selectively extract files from a 7z archive based on mapping rules.

    Args:
        archive (str): Path to the 7z archive file.
        password (Optional[str]): Password for the archive (if encrypted).
        inner_archive_password (Optional[str]): Password for nested archives.
        mapping (Collection[Mapping]): Rules to select files for extraction.
        temp_folder (str): Directory to store extracted files.
        source_timezone (bool): Inventory matching SYSTEM hives for timezone detection.

    Returns:
        UnpackResult: A result object containing:
            - List of successfully extracted file mappings.
            - List of errors encountered during extraction.

    Raises:
        None directly, but exceptions during extraction are caught and returned
        as error messages in the UnpackResult.
    """
    os.makedirs(temp_folder, exist_ok=True)

    #remove p7b extension. if the filename comes from output.json, it references encrypted files
    if archive.endswith("p7b"):
        archive = os.path.splitext(archive)[0]

    if not os.path.isfile(archive):
        return UnpackResult([], [f"'{archive}' not found or is not a file"])

    if not archive.endswith(".7z"):
        return UnpackResult([], [f"'{archive}' is not a 7z file"])

    archive_name = Path(archive).stem
    inventory_enabled = registry_replay or sqlite_wal or source_timezone
    if inventory_enabled:
        archive = str(Path(archive).resolve())
        source_hash = hashlib.sha256(os.fsencode(archive)).hexdigest()[:16]
        prefix = "registry-orc" if registry_replay else "sqlite-orc" if sqlite_wal else "timezone-orc"
        archive_extract_folder = tempfile.mkdtemp(
            prefix=f"{prefix}-{source_hash}-", dir=Path(temp_folder).resolve(),
        )
    else:
        archive_extract_folder = os.path.join(temp_folder, archive_name)
        os.makedirs(archive_extract_folder, exist_ok=True)

    # Extract nested archives (sub-archives) from the main archive
    try:
        source_signature = _archive_signature(archive) if inventory_enabled else None
        sub_archives_list = _extract_nested_archives(
            archive, password, archive_extract_folder, registry_replay=inventory_enabled,
        )
    except Exception as e:
        return UnpackResult(
            [],
            [
                f"An error occured while extracting sub archives for '{archive}' error:{e}"
            ],
        )
    errors: List[str] = []
    sub_archives = []
    nested_members = {}

    for sub_archive in sub_archives_list:
        if sub_archive.error:
            errors.append(sub_archive.error)
        else:
            sub_archives.append(sub_archive.path)
            if inventory_enabled:
                nested_members[sub_archive.path] = sub_archive.member

    evidence_inventory = (
        _ArchiveEvidenceInventory(
            archive, source_signature, archive_extract_folder, nested_members,
            registry_replay=registry_replay, sqlite_wal=sqlite_wal, source_timezone=source_timezone,
        )
        if source_signature is not None else None
    )

    # Build file mapping for original files in the archive
    original_files = _build_file_mapping(
        archive, sub_archives, inner_archive_password, archive_extract_folder,
        evidence_inventory=evidence_inventory, main_password=password,
    )
    errors = errors + original_files.errors

    archive_file_mapping, original_file_mapping = partition_mappings(mapping)

    valid_map = []
    valid_archive_mapping = []
    valid_original_mapping = []
    try:
        # Match files against archive-based patterns
        archive_mapping = _match_archive_files(
            archive,
            sub_archives,
            archive_file_mapping,
            original_files.name_mapping,
            password,
            inner_archive_password,
            archive_extract_folder,
        )

        for mapping_candidate in archive_mapping:
            if mapping_candidate.error:
                errors.append(mapping_candidate.error)
            else:
                valid_archive_mapping.append(mapping_candidate)

    except Exception as e:
        errors.append(
            f"An error occured while extracting files from archive match for '{archive}' error:{e}"
        )
    try:
        # Match files against original file patterns
        original_mapping = _match_original_files(
            original_files.name_mapping,
            original_file_mapping,
            inner_archive_password,
            archive_extract_folder,
        )

        for mapping_candidate in original_mapping:
            if mapping_candidate.error:
                errors.append(mapping_candidate.error)
            else:
                valid_original_mapping.append(mapping_candidate)

    except Exception as e:
        errors.append(
            f"An error occured while extracting files from original files match for '{archive}' error:{e}"
        )
     # Combine valid mappings from both strategies
    valid_map = valid_archive_mapping + valid_original_mapping
    if evidence_inventory is None:
        return UnpackResult(valid_map, errors)
    evidence_inventory.attach(valid_map)
    return UnpackResult(
        valid_map, errors, evidence_inventory.registry_index, evidence_inventory.sqlite_wal_index,
        evidence_inventory.source_timezone_index,
    )

def _extract_nested_archives(
    archive: str, password: Optional[str], temp_folder: str, *, registry_replay: bool = False,
) -> List[NestedArchive]:
    """
    Extracts nested 7z archives from the main archive and returns their file paths.

    Args:
        archive (str): Path to the main archive file to extract from.
        password (Optional[str]): Optional password for decrypting the archive.
        temp_folder (str): Directory path where extracted files will be stored.

    Returns:
        List[str]: List of file paths to the extracted nested archives.
    """
    inner_archive_folder = os.path.join(temp_folder, INNER_TEMP_ARCHIVE)
    os.makedirs(inner_archive_folder, exist_ok=True)
    files_to_extract = []
    inner_archive_path = []
    with py7zr.SevenZipFile(archive, password=password) as file7z:
        if registry_replay:
            nested = []
            for member in file7z.files:
                file = member.filename
                if not file.lower().endswith(".7z"):
                    continue
                try:
                    name = _registry_member_path(file)
                    if not member.is_file:
                        raise UnsafeArchivePathError(f"Nested archive member '{file}' is not a regular file")
                except UnsafeArchivePathError as error:
                    inner_archive_path.append(NestedArchive("", str(error)))
                    continue
                nested.append((file, os.path.normcase(name)))
            counts = Counter(name for _, name in nested)
            for file, name in nested:
                if counts[name] > 1:
                    inner_archive_path.append(NestedArchive("", f"Ambiguous nested archive member '{file}'"))
                else:
                    files_to_extract.append(file)
        else:
            files_to_extract = [file for file in file7z.getnames() if file.lower().endswith(".7z")]

    # extract inner archive one by one to avoid errors
    for file in files_to_extract:
        try:
            inner_file = _safe_archive_member_path(file, inner_archive_folder)
        except UnsafeArchivePathError as e:
            inner_archive_path.append(NestedArchive("", str(e)))
            continue
        try:
            extract_7z_file(archive, file, inner_archive_folder, password)
            inner_archive_path.append(NestedArchive(inner_file, None, file if registry_replay else None))
        except Exception as e:
            error = f"An error occured while extracting inner_archive:'{file}' from archive:'{archive}' , target: '{inner_file}', error:'{e}'"
            inner_archive_path.append(NestedArchive(inner_file, error))

    return inner_archive_path

def _build_file_mapping(
    main_archive,
    sub_archives: Collection[str],
    password: Optional[str],
    temp_folder: str,
    *,
    evidence_inventory: _ArchiveEvidenceInventory | None = None,
    main_password: str | None = None,
) -> OriginalFileMappingResult:
    """
    Read collection CSVs at any depth in each sub-archive.
    SampleName paths are relative to the directory containing GetThis.csv.

    Args:
        main_archive: Main archive path
        sub_archives: Collection of sub-archive paths to search
        password: Optional password for archive decryption
        temp_folder: Temporary folder for extraction

    Returns:
        OriginalFileMappingResult containing:
        - List of OriginalNameMapping entries
        - List of error messages for failed archives
    """
    mapping: List[OriginalNameMapping] = []
    errors = []
    archives = [*sub_archives, main_archive] if evidence_inventory is not None else sub_archives
    for archive in archives:
        is_main = archive == main_archive
        archive_password = main_password if is_main else password
        inner_folder = (
            os.path.join(temp_folder, ".files") if is_main else _inner_archive_extract_folder(archive, temp_folder)
        )
        rows: list[OriginalNameMapping] = []
        unreadable: set[PurePosixPath] = set()
        try:
            signature = _archive_signature(archive) if evidence_inventory is not None else None
            with py7zr.SevenZipFile(archive, password=archive_password) as file7z:
                archive_members = list(file7z.files) if evidence_inventory is not None else None
                if archive_members is None:
                    file_list = file7z.getnames()
                else:
                    file_list = [member.filename for member in archive_members]
                    regular = {member.filename for member in archive_members if member.is_file}
                    counts = Counter(os.path.normcase(PurePosixPath(
                        member.replace("\\", "/")
                    ).as_posix()) for member in file_list)
                for file in file_list:
                    normalized = PurePosixPath(file.replace("\\", "/"))
                    if normalized.name.casefold() != FILE_NAME_MAPPING.casefold():
                        continue
                    try:
                        get_this_file = _safe_archive_member_path(file, inner_folder)
                        if evidence_inventory is not None:
                            name = _registry_member_path(file)
                            if file not in regular or counts[os.path.normcase(name)] > 1:
                                raise UnsafeArchivePathError(f"GetThis member '{file}' is not a unique regular file")
                        file7z.reset()
                        file7z.extract(inner_folder, [file])
                        loaded = read_getthis_mappings(
                            get_this_file, archive, normalized.parent.as_posix(),
                            index_member=file, registry_replay=evidence_inventory is not None,
                        )
                        if not is_main:
                            mapping.extend(loaded.name_mapping)
                        rows.extend(loaded.evidence_mapping)
                        if loaded.errors:
                            unreadable.add(normalized.parent)
                        errors.extend(loaded.errors)
                    except Exception as error:
                        unreadable.add(normalized.parent)
                        errors.append(
                            f"Cannot read '{file}' in archive '{archive}': {error}"
                        )

                if evidence_inventory is not None:
                    evidence_inventory.collect(archive, archive_password, signature, archive_members, rows, unreadable)
        except Exception as e:
            errors.append(
                f"An error occured while searching for {FILE_NAME_MAPPING} in archive {main_archive}/{archive}. Error: {e}"
            )

    return OriginalFileMappingResult(mapping, errors)


def _match_original_files(
    original_files: List[OriginalNameMapping],
    original_file_mapping: List[Mapping],
    inner_archive_password: Optional[str],
    archive_extract_folder: str,
) -> List[FileMapping]:
    """
    Match patterns in `original_file_mapping` against original file names.

    This function:
    1. Filters out Windows short names (e.g., `SVA592~1.PF`) based on `skip_short_name` flags.
    2. Matches original file names against pattern-matched mappings using case-insensitive
       pattern matching.
    3. Builds a list of `ValidMapping` objects for files that match.
    4. Extracts matched files from archives using `py7zr` with the provided password.

    Args:
        original_files: List of `OriginalNameMapping` objects representing files
            to be matched.
        original_file_mapping: List of `Mapping` objects containing pattern rules
            for matching.
        inner_archive_password: Optional password for decrypting archives.
        archive_extract_folder: Base directory for extracting matched files.

    Returns:
        List of `ValidMapping` objects containing extracted file paths and metadata.
    """

    file_mappings: List[FileMapping] = []
    file_to_extract: Dict[str, FilesToExtract] = {}


    for original_file in original_files:
        nested_member = Path(original_file.archive).relative_to(
            Path(archive_extract_folder) / INNER_TEMP_ARCHIVE
        ).as_posix()
        for mapping in original_file_mapping:
            if mapping.original_file_pattern:
                # skip windows short name ex: \SVA592~1.PF short names are duplicates in the GetThis.csv file
                if mapping.skip_short_name and WINDOWS_SHORT_FILE_PATTERN.match(
                    original_file.original_name,
                ):
                    continue

                pattern = compile_mapping_pattern(
                    mapping, "original_file_pattern"
                )

                if pattern.match(
                    original_file.original_name,
                ):

                    extraction_path = _inner_archive_extract_folder(
                        original_file.archive, archive_extract_folder
                    )
                    try:
                        extracted_file = _safe_archive_member_path(
                            original_file.sample_name,
                            extraction_path,
                        )
                    except UnsafeArchivePathError as e:
                        file_mappings.append(
                            FileMapping(
                                "",
                                original_file.archive,
                                original_file.sample_name,
                                original_file.original_name,
                                original_file.creation_date,
                                original_file.modification_date,
                                mapping,
                                original_file.vss,
                                str(e),
                                source_relative_parent(
                                    original_file.sample_name, nested_member
                                ),
                            )
                        )
                        continue

                    mapping = FileMapping(
                        extracted_file,
                        original_file.archive,
                        original_file.sample_name,
                        original_file.original_name,
                        original_file.creation_date,
                        original_file.modification_date,
                        mapping,
                        original_file.vss,
                        None,
                        source_relative_parent(
                            original_file.sample_name, nested_member
                        ),
                        volume_id=original_file.volume_id,
                    )

                    to_extract = file_to_extract.get(original_file.archive, FilesToExtract())

                    if need_rename(original_file.sample_name):
                        # if file_name is too long, change its output name to its hex hash
                        renamed_path = rename_file(original_file.sample_name)
                        to_extract.add(original_file.sample_name, renamed_path)
                        mapping.file = _safe_archive_member_path(
                            renamed_path,
                            extraction_path,
                        )
                    else:
                        to_extract.add(original_file.sample_name,original_file.sample_name)

                    file_to_extract[original_file.archive] = to_extract

                    file_mappings.append(mapping)

    for arch, to_extract in file_to_extract.items():
        extract_folder = _inner_archive_extract_folder(arch, archive_extract_folder)

        if to_extract.len() > 0:
            try:
                logger.info(
                    f"Extracting {to_extract.len()} files that match an original file pattern, from archive:'{arch}'"
                )
                extract_7z_files(arch, to_extract, extract_folder, inner_archive_password )
            except Exception as e:
                logger.info(
                    f"An error occured while extracting {to_extract.len()} files from archive:'{arch}', error: {e} "
                )
    return file_mappings



def _match_archive_files(
    archive: str,
    sub_archives: List[str],
    archive_file_mapping: List[Mapping],
    original_files: List[OriginalNameMapping],
    password: Optional[str],
    inner_archive_password: Optional[str],
    archive_extract_folder: str,
) -> List[FileMapping]:

    """
    Match file patterns from mappings against files in the main archive and sub-archives.
    Processes:
        1. Extracts files from the main archive matching patterns in `archive_file_mapping`.
        2. Processes sub-archives, matching files against the same patterns.
        3. Associates extracted files with original metadata from `original_files`.
        4. Returns a list of `ValidMapping` objects for further processing.

    Args:
        archive: Path to the main archive file.
        sub_archives: List of paths to sub-archive files.
        archive_file_mapping: List of mappings defining file patterns to match against archive contents.
        original_files: List of original file metadata for mapping against extracted files.
        password: Password for the main archive.
        inner_archive_password: Password for sub-archives.
        archive_extract_folder: Directory to extract matched files to.

    Returns:
        List[ValidMapping]: List of valid file extraction mappings, including
            extracted paths, archive sources, and original file metadata.
    """

    valid_mapping: List[FileMapping] = []
    main_extract_folder = os.path.join(archive_extract_folder, ".files")

    # Match pattern from main archive
    with py7zr.SevenZipFile(archive, password=password) as f:
        file_list = f.getnames()
        to_extract: List[str] = []

        for file in file_list:
            for mapping in archive_file_mapping:
                if mapping.archive_file_pattern:
                    pattern = compile_mapping_pattern(
                        mapping, "archive_file_pattern"
                    )

                    if pattern.match(
                        file,
                    ):
                        try:
                            extracted_file = _safe_archive_member_path(
                                file,
                                main_extract_folder,
                            )
                        except UnsafeArchivePathError as e:
                            valid_mapping.append(
                                FileMapping(
                                    "",
                                    "",
                                    file,
                                    None,
                                    None,
                                    None,
                                    mapping,
                                    None,
                                    str(e),
                                    source_relative_parent(file),
                                )
                            )
                            continue

                        sample_file_name = file.split("/").pop()

                        file_mapping = FileMapping(
                            extracted_file,
                            "",
                            file,
                            None,
                            None,
                            None,
                            mapping,
                            None,
                            None,
                            source_relative_parent(file),
                        )
                        if len(sample_file_name) > MAX_FILE_NAME_BYTE_LENGTH:
                            file_mapping.error = f"File name is too long '{file}', length:{len(sample_file_name)}, maximum allowed:{MAX_FILE_NAME_BYTE_LENGTH}, , archive: '{archive}'"
                        else:
                            to_extract.append(file)

                        valid_mapping.append(file_mapping)

        if len(to_extract) > 0:
            logger.info(f"Extracting {len(to_extract)} files from archive:'{archive}' ")
            try:
                f.extract(main_extract_folder, to_extract)
            except Exception as e:
                logger.info(
                    f"An error occured while extracting files from archive:'{archive}', error: {e} "
                )

    # match pattern from sub archives
    for sub_archive in sub_archives:
        file_dict = build_original_lookup(
            [original for original in original_files if original.archive == sub_archive]
        )
        try:
            _match_inner_archive_files(
                archive,
                archive_file_mapping,
                inner_archive_password,
                archive_extract_folder,
                valid_mapping,
                file_dict,
                sub_archive,
            )
        except Exception as e:
            logger.info(
                f"An error occured while trying to match archive file pattern from sub archive :'{archive}/{sub_archive}', error: {e} "
            )
    return valid_mapping


def _match_inner_archive_files(
    archive: str,
    archive_file_mapping: List[Mapping],
    inner_archive_password: Optional[str],
    archive_extract_folder: str,
    valid_mapping: List[FileMapping],
    file_dict: Dict[str, OriginalNameMapping],
    inner_archive: str,
):
    """
    Match archive name pattern in inner archives and extract related files
    """
    extract_folder = _inner_archive_extract_folder(inner_archive, archive_extract_folder)
    os.makedirs(extract_folder, exist_ok=True)

    to_extract = _process_inner_archive_file_names(
        inner_archive,inner_archive_password,archive_file_mapping, file_dict,archive_extract_folder, valid_mapping
    )

    if to_extract.len() > 0:
        try:
            logger.info(f"Extracting {to_extract.len()} files from archive:'{archive}' ")
            extract_7z_files(inner_archive, to_extract, extract_folder, inner_archive_password )
        except Exception as e:
            logger.info(
                f"An error occured while extracting {to_extract.len()} files from archive:'{archive}', error: {e} "
            )



def _process_inner_archive_file_names(
    inner_archive: str,
    inner_archive_password: Optional[str],
    archive_file_mapping: List[Mapping],
    file_dict: Dict[str, OriginalNameMapping],
    archive_extract_folder: str,
    valid_mapping: List[FileMapping],
) -> FilesToExtract:
    """Create ``FileMapping`` objects for files that match a pattern.

    Returns the subset of *file_list* that should be extracted.
    """
    to_extract = FilesToExtract()
    nested_member = Path(inner_archive).relative_to(
        Path(archive_extract_folder) / INNER_TEMP_ARCHIVE
    ).as_posix()

    # match files in the archive agains a regexp
    with py7zr.SevenZipFile(inner_archive, password=inner_archive_password) as f:
        file_list = f.getnames()

        archive_name = Path(inner_archive).stem
        extraction_path = _inner_archive_extract_folder(inner_archive, archive_extract_folder)
        for file in file_list:
            for mapping in archive_file_mapping:
                if mapping.archive_file_pattern:
                    pattern = compile_mapping_pattern(
                        mapping, "archive_file_pattern"
                    )

                    if pattern.match(
                        file,
                    ):
                        try:
                            extracted_file = _safe_archive_member_path(
                                file,
                                extraction_path,
                            )
                        except UnsafeArchivePathError as e:
                            valid_mapping.append(
                                FileMapping(
                                    "",
                                    archive_name,
                                    file,
                                    None,
                                    None,
                                    None,
                                    mapping,
                                    None,
                                    str(e),
                                    source_relative_parent(file, nested_member),
                                )
                            )
                            continue
                        file_mapping = FileMapping(
                            extracted_file,
                            archive_name,
                            file,
                            None,
                            None,
                            None,
                            mapping,
                            None,
                            None,
                            source_relative_parent(file, nested_member),
                        )

                        original = file_dict.get(file)
                        if original:
                            file_mapping.original_file = original.original_name
                            file_mapping.original_creation_date = original.creation_date
                            file_mapping.original_modification_date = (
                                original.modification_date
                            )
                            file_mapping.vss = original.vss
                            file_mapping.volume_id = original.volume_id

                        if need_rename(file):
                            renamed_path = rename_file(file)
                            to_extract.add(file, renamed_path)
                            file_mapping.file = _safe_archive_member_path(
                                renamed_path,
                                extraction_path,
                            )
                        else:
                            to_extract.add(file, file)

                        valid_mapping.append(file_mapping)

    return to_extract
