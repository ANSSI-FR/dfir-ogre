from __future__ import annotations

import copy
import importlib
import logging
import os
import pkgutil
import shutil
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Literal, Sequence

import dateutil.parser
import yaml
from dfir_ogre_common import (
    BatchEntry,
    Metadata,
    REGISTRY_REPLAY_MAX_HIVE_BYTES,
    OgreBatchedPlugin,
    OgrePlugin,
    OutputConfiguration,
    RunConfiguration,
)

from .configuration import Configuration, Mapping, build_configuration
from .dfir_orc_unpack import (
    FileMapping,
    OrcOutcome,
    UnpackResult,
    load_archive_metadata,
    unpack_dfir_orc,
)
from .orc_mapping import compile_mapping_pattern
from .folder_input import (
    plan_folder_exclusions,
    scan_folder,
    validate_concrete_folder_outputs,
    validate_folder_root,
)
from .logging import init_logger
from .output_naming import OutputNameRegistry, expand_relative_path
from .process_runner import read_source_timezone_with_timeout
from .registry_replay import (
    PreparedRegistryHive,
    RegistryEvidence,
    RegistryEvidenceIndex,
    RegistryInputError,
    RegistryLogSelection,
    _stable_file,
    prepare_registry_hive,
)
from .sqlite_wal import SQLiteWalPreparation
from .sqlite_wal_evidence import SQLiteWalEvidenceIndex

if TYPE_CHECKING:
    from .source_timezone_evidence import SourceTimezoneEvidenceIndex

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class RunVariables:
    computer_name: str
    date: datetime
    dir_tree: str | None


def _set_original_metadata(metadata: Metadata, file_mapping: FileMapping) -> None:
    metadata.original_filename = file_mapping.original_file
    metadata.vss = file_mapping.vss
    if file_mapping.original_creation_date:
        metadata.creation_date = dateutil.parser.isoparse(
            file_mapping.original_creation_date
        ).astimezone(timezone.utc)
    if file_mapping.original_modification_date:
        metadata.modif_date = dateutil.parser.isoparse(
            file_mapping.original_modification_date
        ).astimezone(timezone.utc)


class VariableResolver:
    def __init__(self, configuration: Configuration, outcome: OrcOutcome | RunVariables):
        self.configuration = configuration
        self.outcome = outcome

    @property
    def timestamp(self) -> str:
        return self.outcome.date.strftime("%Y%m%d_%H%M%S")

    def resolve_report_folder(self) -> str:
        report_folder = self.configuration.report_folder.replace(
            "$case", self.configuration.case
        ).replace("$timestamp", self.timestamp)
        if self.outcome.dir_tree:
            return report_folder.replace("$dir_tree", self.outcome.dir_tree)
        return report_folder.replace("/$dir_tree", self.configuration.dir_tree)

    def resolve_archive_output(
        self,
        output: OutputConfiguration,
        archive: str,
        *,
        source_name: str | None = None,
    ) -> OutputConfiguration:
        resolved = copy.deepcopy(output)
        archive_name = source_name if source_name is not None else Path(archive).stem
        output_folder = (
            resolved.output_folder.replace(
                "$output_folder", self.configuration.output_folder
            )
            .replace("$archive_name", archive_name)
            .replace("$case", self.configuration.case)
            .replace("$timestamp", self.timestamp)
        )
        if self.outcome.dir_tree:
            output_folder = output_folder.replace("$dir_tree", self.outcome.dir_tree)
        else:
            output_folder = output_folder.replace(
                "/$dir_tree", self.configuration.dir_tree
            )
        resolved.output_folder = output_folder

        resolved.base_file_name = (
            resolved.base_file_name.replace(
                "$output_folder", self.configuration.output_folder
            )
            .replace("$archive_name", archive_name)
            .replace("$case", self.configuration.case)
            .replace("$timestamp", self.timestamp)
        )
        return resolved

    def resolve_run_output(
        self,
        output: OutputConfiguration,
        mapping_label: str,
        parser: str,
        file_path: str,
        relative_path: str = "",
    ) -> OutputConfiguration:
        resolved = copy.deepcopy(output)
        file_name = Path(file_path).stem
        resolved.output_folder = (
            resolved.output_folder.replace("$mapping_label", mapping_label)
            .replace("$parser", parser)
            .replace("$file_name", file_name)
            .replace("$computer_name", self.outcome.computer_name)
        )
        resolved.base_file_name = (
            resolved.base_file_name.replace("$mapping_label", mapping_label)
            .replace("$parser", parser)
            .replace("$file_name", file_name)
            .replace("$computer_name", self.outcome.computer_name)
        )
        resolved.output_folder = expand_relative_path(
            resolved.output_folder, relative_path, filename=False
        )
        resolved.base_file_name = expand_relative_path(
            resolved.base_file_name, relative_path, filename=True
        )
        if not resolved.output_folder:
            raise ValueError("Resolved output folder is empty")
        return resolved

    def resolve_plugin_file(
        self, mapping: Mapping, archive: str, *, source_name: str | None = None
    ) -> str:
        archive_name = source_name if source_name is not None else Path(archive).stem
        return (
            mapping.plugin_file.replace(
                "$output_folder", self.configuration.output_folder
            )
            .replace("$archive_name", archive_name)
            .replace("$case", self.configuration.case)
            .replace("$plugin_folder", self.configuration.plugin_folder)
        )

    def resolve_mapping_params(
        self,
        mapping: Mapping,
        archive: str,
        *,
        source_name: str | None = None,
    ) -> dict[str, str | None]:
        archive_name = source_name if source_name is not None else Path(archive).stem
        additional_params: dict[str, str | None] = {}
        for key, value in mapping.params.items():
            if isinstance(value, str):
                additional_params[key] = (
                    value.replace("$output_folder", self.configuration.output_folder)
                    .replace("$archive_name", archive_name)
                    .replace("$case", self.configuration.case)
                    .replace("$plugin_folder", self.configuration.plugin_folder)
                )
            else:
                additional_params[key] = str(value)
        return additional_params


@dataclass(frozen=True)
class ParserSelection:
    plugin_file: str
    parser: str
    module: str
    batch: bool
    accepts_recovered_registry: bool = False


class BatchEntryBuilder:
    def __init__(
        self,
        configuration: Configuration,
        outcome: OrcOutcome | RunVariables,
        resolver: VariableResolver,
        *,
        metadata_factory: Callable[[str, FileMapping], Metadata] | None = None,
        name_registry: OutputNameRegistry | None = None,
    ):
        self.configuration = configuration
        self.outcome = outcome
        self.resolver = resolver
        self.metadata_factory = metadata_factory
        self.name_registry = name_registry
        self._pending_output_refresh: list[
            tuple[BatchEntry, list[OutputConfiguration], bool, dict[str, str | None]]
        ] = []

    def build(
        self,
        archive: str,
        archive_outputs: dict[str, OutputConfiguration],
        file_mapping: FileMapping,
        selection: ParserSelection,
        *,
        source_name: str | None = None,
        effective_path: str | None = None,
        source_timezone_prepared: bool = False,
    ) -> BatchEntry:
        mapping = file_mapping.mapping
        output = []
        for out_name in mapping.output:
            resolved = self.resolver.resolve_run_output(
                archive_outputs[out_name],
                mapping.mapping_label,
                selection.parser,
                file_mapping.file,
                relative_path=file_mapping.relative_path,
            )
            output.append(resolved)
            if self.name_registry is not None:
                source_key = "\0".join(
                    (
                        str(Path(archive).resolve(strict=False)),
                        file_mapping.relative_path,
                        file_mapping.archive_file,
                    )
                )
                self.name_registry.register(
                    resolved,
                    source_key=source_key,
                    mapping_label=mapping.mapping_label,
                    output_name=out_name,
                    uses_relative_path=(
                        "$relative_path" in self.configuration.output[out_name].base_file_name
                    ),
                )
        params = self.resolver.resolve_mapping_params(
            mapping, archive, source_name=source_name
        )
        if source_timezone_prepared:
            params["source_timezone_prepared"] = "true"
        run_config = RunConfiguration(
            output,
            mapping.force_nake_case,
            params,
        )
        metadata = (
            self.metadata_factory(archive, file_mapping)
            if self.metadata_factory is not None
            else self._build_metadata(archive, file_mapping)
        )
        entry = BatchEntry(
            os.path.abspath(effective_path or file_mapping.file), run_config, metadata
        )
        entry.volume_id = file_mapping.volume_id
        if source_name is not None and file_mapping.index_member is not None:
            entry.capture_id = str(Path(archive, file_mapping.index_member))
        if self.name_registry is not None:
            self._pending_output_refresh.append(
                (entry, output, mapping.force_nake_case, params)
            )
        return entry

    def finalize_output_names(self) -> None:
        if self.name_registry is None:
            return
        self.name_registry.finalize()
        for entry, output, force_snake_case, params in self._pending_output_refresh:
            entry.run_config = RunConfiguration(output, force_snake_case, params)

    def _build_metadata(self, archive: str, file_mapping: FileMapping) -> Metadata:
        metadata = Metadata(self.outcome.computer_name)
        archive_abs_path = os.path.abspath(archive)
        folder = os.path.basename(os.path.dirname(archive_abs_path))
        archive_name = os.path.basename(archive)
        subarchive_name = Path(file_mapping.archive_name).stem

        metadata.folder = folder
        metadata.archive = archive_name
        if archive != subarchive_name and subarchive_name:
            metadata.subarchive = subarchive_name + ".7z"

        metadata.orc_start_date = self.outcome.date
        metadata.orc_id = self.outcome.id
        metadata.archive_filename = file_mapping.archive_file
        _set_original_metadata(metadata, file_mapping)
        return metadata


@dataclass(frozen=True)
class PluginDefinition:
    parser_name: str
    module: str
    batch: bool
    accepts_recovered_registry: bool = False
    accepts_sqlite_wal: bool = False
    accepts_source_timezone: bool = False
    accepts_system_hive: bool = False

    @property
    def module_name(self) -> str:
        return self.module


@dataclass
class OgreRunConfiguration:
    batch_entries: list[BatchEntry]
    plugin_file: str
    mapping_label: str
    module: str
    parser: str
    batch: bool
    timeout: int


class RunConfigGrouper:
    def __init__(self):
        self.map: dict[tuple[str, str, int], OgreRunConfiguration] = {}

    def add(
        self,
        batch_entry: BatchEntry,
        plugin_file: str,
        mapping_label: str,
        module: str,
        parser: str,
        batch: bool,
        timeout: int,
    ) -> None:
        key = (plugin_file, mapping_label, timeout)
        entry = self.map.get(key)
        if entry:
            entry.batch_entries.append(batch_entry)
            return
        self.map[key] = OgreRunConfiguration(
            [batch_entry],
            plugin_file,
            mapping_label,
            module,
            parser,
            batch,
            timeout,
        )

    def add_configuration(
        self,
        batch_entry: BatchEntry,
        plugin_file: str,
        mapping_label: str,
        module: str,
        parser: str,
        batch: bool,
        timeout: int,
    ) -> None:
        self.add(
            batch_entry,
            plugin_file,
            mapping_label,
            module,
            parser,
            batch,
            timeout,
        )


@dataclass
class ArchivePlanResult:
    runs: RunConfigGrouper
    errors: list[str]
    last_archive: str
    registry_replay: list[dict[str, Any]] | None = None
    sqlite_wal: list[dict[str, Any]] | None = None


class RegistryReplayPreparation:
    """Prepare selected registry hives once and track their consuming mappings."""

    def __init__(self, work_dir: Path):
        self.work_dir = work_dir
        self._prepared: dict[
            tuple[str, str, str | None, str], PreparedRegistryHive | None
        ] = {}

    def path_for(
        self,
        primary: RegistryEvidence,
        select_logs: Callable[[], RegistryLogSelection],
        mapping_label: str,
    ) -> Path:
        identity = primary.identity
        if identity not in self._prepared:
            prepared = prepare_registry_hive(primary, select_logs, self.work_dir)
            self._prepared[identity] = prepared
            if prepared is not None:
                report = prepared.report
                report["mappings"] = []
                logger.info(
                    "Registry replay hive=%r volume=%r snapshot=%r "
                    "status=%s entries=%d reason=%s preparation_ms=%.3f",
                    primary.original_path or primary.member_path,
                    primary.volume_id,
                    primary.snapshot_id,
                    report["status"],
                    report["entries_applied"],
                    report.get("reason") or "-",
                    report["preparation_ms"],
                )
        prepared = self._prepared[identity]
        if prepared is None:
            return primary.path
        mappings = prepared.report["mappings"]
        if mapping_label not in mappings:
            mappings.append(mapping_label)
        return prepared.effective_path

    def reports(self) -> list[dict[str, Any]]:
        return [result.report for result in self._prepared.values() if result is not None]


class MappingRunPlanner:
    """Turn selected file mappings from either source into parser entries."""

    def __init__(
        self,
        configuration: Configuration,
        parsers: dict[str, PluginDefinition],
        resolver: VariableResolver,
        builder: BatchEntryBuilder,
        load_parser: Callable[[str], tuple[str, bool]],
        *,
        registry_replay: RegistryReplayPreparation | None = None,
        sqlite_wal: SQLiteWalPreparation | None = None,
    ):
        self.configuration = configuration
        self.parsers = parsers
        self.resolver = resolver
        self.builder = builder
        self.load_parser = load_parser
        self.registry_replay = registry_replay
        self.sqlite_wal = sqlite_wal
        self.system_hives: dict[tuple[str, str, str | None, str], Path | None] = {}
        self.source_timezones: dict[tuple[str, str, str | None, str], str | None] = {}

    def inventory_options(
        self, source: str, *, source_name: str | None = None
    ) -> dict[str, bool]:
        options = {}
        seen = set()
        for mapping in self.configuration.mapping:
            plugin_file = self.resolver.resolve_plugin_file(
                mapping, source, source_name=source_name
            )
            if plugin_file in seen:
                continue
            seen.add(plugin_file)
            try:
                parser_name, _ = self.load_parser(plugin_file)
            except Exception:
                # The descriptor will be validated normally if it is selected.
                continue
            definition = self.parsers.get(parser_name)
            if definition is None:
                continue
            needs_system = definition.accepts_source_timezone or definition.accepts_system_hive
            if needs_system:
                options["source_timezone"] = True
            if self.registry_replay is not None and (definition.accepts_recovered_registry or needs_system):
                options["registry_replay"] = True
            if self.sqlite_wal is not None and definition.accepts_sqlite_wal:
                options["sqlite_wal"] = True
        return options

    @staticmethod
    def _check_system_hive_size(hive: RegistryEvidence, size: int) -> None:
        if size > REGISTRY_REPLAY_MAX_HIVE_BYTES:
            raise RegistryInputError(
                "limit_exceeded", "SYSTEM hive exceeds the registry size limit"
            )
        if hive.declared_size not in (None, size):
            raise RegistryInputError(
                "input_changed", "SYSTEM hive size differs from the inventory"
            )

    def _prepare_system_hive(
        self,
        hive: RegistryEvidence,
        registry_evidence: RegistryEvidenceIndex | None,
        mapping_label: str,
    ) -> Path | None:
        if hive.identity not in self.system_hives:
            path = None
            try:
                if hive.declared_size is not None:
                    self._check_system_hive_size(hive, hive.declared_size)
                if hive.extract is not None:
                    hive.extract([hive])
                with _stable_file(hive) as (_, size):
                    self._check_system_hive_size(hive, size)
                    effective = hive.path
                    if self.registry_replay is not None and registry_evidence is not None:
                        effective = self.registry_replay.path_for(
                            hive, lambda: registry_evidence.select(hive), mapping_label
                        )
                path = effective
            except (OSError, RuntimeError) as error:
                logger.warning("Cannot prepare SYSTEM hive %s: %s", hive.member_path, error)
            self.system_hives[hive.identity] = path
        return self.system_hives[hive.identity]

    def _resolve_source_timezone(self, hive: RegistryEvidence, path: Path | None) -> None:
        if hive.identity in self.source_timezones:
            return
        timezone_name = None
        if path is not None:
            try:
                with _stable_file(hive) as (_, size):
                    self._check_system_hive_size(hive, size)
                    resolved = read_source_timezone_with_timeout(
                        path, self.configuration.default_timeout
                    )
                timezone_name = resolved
            except (OSError, RuntimeError) as error:
                logger.warning(
                    "Cannot resolve source timezone from %s: %s", hive.member_path, error
                )
        self.source_timezones[hive.identity] = timezone_name

    def add_source(
        self,
        source: str,
        file_mappings: Sequence[FileMapping],
        runs: RunConfigGrouper,
        *,
        source_name: str | None = None,
        registry_evidence: RegistryEvidenceIndex | None = None,
        sqlite_wal_evidence: SQLiteWalEvidenceIndex | None = None,
        source_timezone_evidence: SourceTimezoneEvidenceIndex | None = None,
    ) -> list[str]:
        errors = []
        timezone_inputs = []
        archive_outputs = {
            name: self.resolver.resolve_archive_output(
                output, source, source_name=source_name
            )
            for name, output in self.configuration.output.items()
        }
        for file_mapping in file_mappings:
            mapping = file_mapping.mapping
            plugin_file = self.resolver.resolve_plugin_file(
                mapping, source, source_name=source_name
            )
            parser_name, is_batched = self.load_parser(plugin_file)
            parser_definition = self.parsers.get(parser_name)
            if not parser_definition:
                raise Exception(
                    f"plugin '{(parser_name, is_batched)}' not found in the loaded plugins"
                )
            selection = ParserSelection(
                plugin_file,
                parser_name,
                parser_definition.module,
                is_batched,
                parser_definition.accepts_recovered_registry,
            )
            effective_path = None
            if (
                selection.accepts_recovered_registry
                and self.registry_replay is not None
                and registry_evidence is not None
                and file_mapping.registry_evidence is not None
            ):
                primary = file_mapping.registry_evidence
                effective_path = str(
                    self.registry_replay.path_for(
                        primary,
                        lambda: registry_evidence.select(primary),
                        mapping.mapping_label,
                    )
                )
            if (
                parser_definition.accepts_sqlite_wal
                and self.sqlite_wal is not None
                and sqlite_wal_evidence is not None
                and file_mapping.registry_evidence is not None
            ):
                primary = file_mapping.registry_evidence
                staged_path = self.sqlite_wal.path_for(
                    primary,
                    lambda: sqlite_wal_evidence.select(primary),
                    mapping.mapping_label,
                )
                if staged_path is None:
                    errors.append(f"Could not isolate SQLite input '{file_mapping.archive_file}'")
                    continue
                if staged_path != primary.path:
                    effective_path = str(staged_path)
            batch_entry = self.builder.build(
                source,
                archive_outputs,
                file_mapping,
                selection,
                source_name=source_name,
                effective_path=effective_path,
                source_timezone_prepared=parser_definition.accepts_source_timezone,
            )
            if parser_definition.accepts_system_hive:
                batch_entry.system_hive_prepared = True
            if source_timezone_evidence is not None and file_mapping.registry_evidence is not None:
                primary = file_mapping.registry_evidence
                hive = source_timezone_evidence.select(primary)
                if hive is not None:
                    timezone_inputs.append((batch_entry, hive.identity))
                    if parser_definition.accepts_source_timezone:
                        path = self._prepare_system_hive(hive, registry_evidence, mapping.mapping_label)
                        self._resolve_source_timezone(hive, path)
                if parser_definition.accepts_system_hive:
                    system = hive or source_timezone_evidence.select(primary, allow_profile_volume=True)
                    if system is not None:
                        path = self._prepare_system_hive(system, registry_evidence, mapping.mapping_label)
                        if path is not None:
                            batch_entry.system_hive = str(path)
                            batch_entry.system_hive_source = system.original_path or system.member_path
            runs.add(
                batch_entry,
                plugin_file,
                mapping.mapping_label,
                parser_definition.module,
                parser_name,
                is_batched,
                mapping.timeout,
            )

        for entry, identity in timezone_inputs:
            if timezone_name := self.source_timezones.get(identity):
                metadata = entry.metadata
                metadata.source_timezone = timezone_name
                entry.metadata = metadata
        return errors


def _sqlite_wal_preparation(configuration: Configuration) -> SQLiteWalPreparation | None:
    if configuration.sqlite_wal:
        return SQLiteWalPreparation(Path(configuration.temp_folder))
    return None


class ArchiveRunPlanner:
    def __init__(
        self,
        configuration: Configuration,
        outcome: OrcOutcome,
        password: str | None,
        parsers: dict[str, PluginDefinition],
        resolver: VariableResolver,
        unpack: Callable[..., UnpackResult] = unpack_dfir_orc,
        load_parser: Callable[[str], tuple[str, bool]] | None = None,
        *,
        registry_replay: bool = False,
    ):
        self.configuration = configuration
        self.outcome = outcome
        self.password = password
        self.parsers = parsers
        self.resolver = resolver
        self.unpack = unpack
        self.load_parser = load_parser
        self.registry_replay = registry_replay

    def plan(self) -> ArchivePlanResult:
        if self.load_parser is None:
            raise TypeError("load_parser must be provided")

        errors: list[str] = []
        grouper = RunConfigGrouper()
        last_archive = ""
        builder = BatchEntryBuilder(
            self.configuration,
            self.outcome,
            self.resolver,
            name_registry=OutputNameRegistry(),
        )
        replay_preparation = (
            RegistryReplayPreparation(Path(self.configuration.temp_folder))
            if self.registry_replay
            else None
        )
        wal_preparation = _sqlite_wal_preparation(self.configuration)
        mapping_planner = MappingRunPlanner(
            self.configuration,
            self.parsers,
            self.resolver,
            builder,
            self.load_parser,
            registry_replay=replay_preparation,
            sqlite_wal=wal_preparation,
        )

        for archive in self.outcome.archives:
            last_archive = archive
            source_options = mapping_planner.inventory_options(archive)
            unpacked = self.unpack(
                archive,
                self.password,
                self.configuration.inner_archive_password,
                self.configuration.mapping,
                self.configuration.temp_folder,
                **source_options,
            )
            errors.extend(unpacked.errors)
            errors.extend(
                mapping_planner.add_source(
                    archive,
                    unpacked.valid_mapping,
                    grouper,
                    registry_evidence=unpacked.registry_evidence,
                    sqlite_wal_evidence=unpacked.sqlite_wal_evidence,
                    source_timezone_evidence=unpacked.source_timezone_evidence,
                )
            )

        builder.finalize_output_names()
        return ArchivePlanResult(
            grouper,
            errors,
            last_archive,
            replay_preparation.reports() if replay_preparation is not None else None,
            (wal_preparation.reports() or None) if wal_preparation is not None else None,
        )


def load_config(
    conf_file: str,
    global_var: dict[str, str],
    *,
    pattern_scope: Literal["all", "archive"] = "all",
) -> tuple[Configuration, dict[str, PluginDefinition]]:
    if pattern_scope not in ("all", "archive"):
        raise ValueError(f"Unknown pattern scope: {pattern_scope}")
    with open(conf_file) as conf:
        config_dict = yaml.safe_load(conf)

    config = build_configuration(config_dict, global_var)
    plugins = load_plugins(config.plugin_prefixes)

    for mapping in config.mapping:
        if mapping.archive_file_pattern:
            compile_mapping_pattern(mapping, "archive_file_pattern")

        if pattern_scope == "all" and mapping.original_file_pattern:
            compile_mapping_pattern(mapping, "original_file_pattern")

    return config, plugins


PLUGIN_PARSER_CACHE: dict[str, tuple[str, bool]] = {}


def clear_plugin_parser_cache() -> None:
    PLUGIN_PARSER_CACHE.clear()


def load_plugin_parser(plugin_file: str) -> tuple[str, bool]:
    plugin_parser = PLUGIN_PARSER_CACHE.get(plugin_file)
    if plugin_parser is None:
        tree = ET.parse(plugin_file)
        root = tree.getroot()
        plugin_name = root.attrib.get("parser")
        batch = root.attrib.get("batch")
        is_batched = batch is not None

        if not plugin_name:
            raise Exception(
                f"'parser' attribute not found in plugin file :'{plugin_file}'"
            )
        plugin_parser = (plugin_name, is_batched)
        PLUGIN_PARSER_CACHE[plugin_file] = plugin_parser

    return plugin_parser


def discover_plugins(plugin_prefixes: list[str]):
    """Yield each registered description, its module and execution mode."""
    prefixes = tuple(plugin_prefixes)
    for _, name, _ in pkgutil.iter_modules():
        if name.startswith(prefixes):
            importlib.import_module(name)

    modules = {}
    for base_class, batch in ((OgrePlugin, False), (OgreBatchedPlugin, True)):
        for parser in base_class.__subclasses__():
            description = parser().description()
            name = description.get_command()
            if name in modules:
                raise KeyError(
                    f"Parser name: '{name}' from module: '{parser.__module__}' "
                    f"is already defined in module: '{modules[name]}'"
                )
            modules[name] = parser.__module__
            yield description, parser.__module__, batch


def load_plugins(plugin_prefixes: list[str]) -> dict[str, PluginDefinition]:
    return {
        description.get_command(): PluginDefinition(
            description.get_command(),
            module,
            batch,
            getattr(description, "accepts_recovered_registry", False) is True,
            getattr(description, "accepts_sqlite_wal", False) is True,
            getattr(description, "accepts_source_timezone", False) is True,
            getattr(description, "accepts_system_hive", False) is True,
        )
        for description, module, batch in discover_plugins(plugin_prefixes)
    }


@dataclass
class PrepareRunResult:
    archive: str | None
    runs: RunConfigGrouper
    errors: list[str]
    computer: str
    orc_id: str | None
    output_folder: str
    report_folder: str
    tmp_folder: str
    source_folder: str | None = None
    run_id: str | None = None
    registry_replay: list[dict[str, Any]] | None = None
    sqlite_wal: list[dict[str, Any]] | None = None


@dataclass
class RunPreparationContext:
    conf_file: str
    archive: str
    password: str | None
    global_vars: dict[str, str]
    configuration: Configuration
    parsers: dict[str, PluginDefinition]
    outcome: OrcOutcome

    @classmethod
    def load(
        cls,
        conf_file: str,
        archive: str,
        password: str | None,
        global_var: dict[str, str] | None,
    ) -> "RunPreparationContext":
        request_globals = dict(global_var or {})
        configuration, parsers = load_config(conf_file, request_globals)
        outcome = load_archive_metadata(archive)
        request_globals["computer_name"] = outcome.computer_name
        request_globals["orc_id"] = outcome.id
        request_globals["orc_start_date"] = outcome.date.isoformat()
        return cls(
            conf_file,
            archive,
            password,
            request_globals,
            configuration,
            parsers,
            outcome,
        )


def prepare_runs(
    conf_file: str,
    archive: str,
    password: str | None,
    global_var: dict[str, str] | None = None,
    *,
    registry_replay: bool | None = None,
) -> PrepareRunResult:
    context = RunPreparationContext.load(conf_file, archive, password, global_var)
    if registry_replay is None:
        registry_replay = context.configuration.registry_replay
    resolver = VariableResolver(context.configuration, context.outcome)
    report_folder = resolver.resolve_report_folder()
    planner = ArchiveRunPlanner(
        configuration=context.configuration,
        outcome=context.outcome,
        password=context.password,
        parsers=context.parsers,
        resolver=resolver,
        load_parser=load_plugin_parser,
        registry_replay=registry_replay,
    )
    try:
        plan = planner.plan()
    except BaseException:
        shutil.rmtree(context.configuration.temp_folder, ignore_errors=True)
        raise
    return PrepareRunResult(
        plan.last_archive,
        plan.runs,
        plan.errors,
        context.outcome.computer_name,
        context.outcome.id,
        context.configuration.output_folder,
        report_folder,
        context.configuration.temp_folder,
        registry_replay=plan.registry_replay,
        sqlite_wal=plan.sqlite_wal,
    )


def prepare_folder_runs(
    conf_file: str,
    folder: str,
    computer_name: str | None,
    global_var: dict[str, str] | None = None,
    *,
    started_at: datetime | None = None,
    registry_replay: bool | None = None,
) -> PrepareRunResult:
    root = validate_folder_root(folder)
    effective_computer = root.name if computer_name is None else computer_name
    if (
        not effective_computer.strip()
        or effective_computer in (".", "..")
        or "/" in effective_computer
        or "\\" in effective_computer
        or "\x00" in effective_computer
    ):
        raise ValueError("Computer name must be one nonempty path component")

    configuration, parsers = load_config(conf_file, dict(global_var or {}))
    if registry_replay is None:
        registry_replay = configuration.registry_replay
    run_date = started_at if started_at is not None else datetime.now(timezone.utc)
    resolver = VariableResolver(
        configuration, RunVariables(effective_computer, run_date, None)
    )
    report_folder = resolver.resolve_report_folder()
    exclusions = plan_folder_exclusions(root, configuration, resolver, conf_file)
    wal_preparation = _sqlite_wal_preparation(configuration)

    def folder_metadata(_source: str, file_mapping: FileMapping) -> Metadata:
        metadata = Metadata(effective_computer)
        metadata.folder = root.name
        metadata.archive_filename = file_mapping.archive_file
        _set_original_metadata(metadata, file_mapping)
        return metadata

    runs = RunConfigGrouper()
    builder = BatchEntryBuilder(
        configuration,
        resolver.outcome,
        resolver,
        metadata_factory=folder_metadata,
        name_registry=OutputNameRegistry(),
    )
    replay_preparation = (
        RegistryReplayPreparation(Path(configuration.temp_folder))
        if registry_replay
        else None
    )
    mapping_planner = MappingRunPlanner(
        configuration,
        parsers,
        resolver,
        builder,
        load_plugin_parser,
        registry_replay=replay_preparation,
        sqlite_wal=wal_preparation,
    )
    scan_options = mapping_planner.inventory_options(str(root), source_name=root.name)
    if scan_options:
        init_logger(conf_file)
    scanned = scan_folder(root, configuration.mapping, exclusions, **scan_options)
    errors = list(scanned.errors)
    if not scanned.valid_mapping:
        errors.append(f"No files matched mapping rules in folder '{root}'")
    try:
        errors.extend(
            mapping_planner.add_source(
                str(root),
                scanned.valid_mapping,
                runs,
                source_name=root.name,
                registry_evidence=scanned.registry_evidence,
                sqlite_wal_evidence=scanned.sqlite_wal_evidence,
                source_timezone_evidence=scanned.source_timezone_evidence,
            )
        )
        builder.finalize_output_names()
        validate_concrete_folder_outputs(root, runs, exclusions)
    except BaseException:
        if scan_options:
            shutil.rmtree(configuration.temp_folder, ignore_errors=True)
        raise

    return PrepareRunResult(
        None,
        runs,
        errors,
        effective_computer,
        None,
        configuration.output_folder,
        report_folder,
        configuration.temp_folder,
        str(root),
        Path(configuration.temp_folder).name,
        replay_preparation.reports() if replay_preparation is not None else None,
        (wal_preparation.reports() or None) if wal_preparation is not None else None,
    )
