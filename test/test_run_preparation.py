import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from unittest import TestCase
from unittest.mock import Mock, patch

import py7zr
import yaml

from dfir_ogre_common import OutputConfiguration

from ogre.configuration import Configuration, Mapping
from ogre.dfir_orc_unpack import FileMapping, OrcOutcome, UnpackResult
from ogre.parser_execution import run_batch_parser, run_parser
from ogre.registry_replay import RegistryEvidence, plugin_registry_evidence
from ogre.reports import registry_replay_summary
from ogre.run_preparation import (
    ArchiveRunPlanner,
    BatchEntryBuilder,
    ParserSelection,
    PluginDefinition,
    RegistryReplayPreparation,
    RunConfigGrouper,
    RunPreparationContext,
    VariableResolver,
    clear_plugin_parser_cache,
    load_config,
    load_plugin_parser,
    load_plugins,
    prepare_folder_runs,
    prepare_runs,
)

from .hardening_helpers import TempFolderTestCase, registry_dirt_fixture


def _mapping(**overrides):
    values = {
        "archive_file_pattern": ".*\\.txt$",
        "original_file_pattern": None,
        "plugin_file": "$plugin_folder/void.xml",
        "mapping_label": "text_output",
        "skip_short_name": True,
        "force_nake_case": True,
        "timeout": 3600,
        "params": {
            "folder": "$output_folder/$archive_name/$case",
            "constant": 7,
        },
        "output": ["rawjson"],
    }
    values.update(overrides)
    return Mapping(**values)


def _output(**overrides):
    values = {
        "base_file_name": "$parser_$file_name_$timestamp",
        "output_folder": "$output_folder/$archive_name/$mapping_label/$dir_tree",
        "output_type": "file",
        "format": "jsonl",
        "date_format": "iso",
        "with_timeline": False,
        "include_empty": False,
        "parameters": {},
    }
    values.update(overrides)
    return OutputConfiguration(
        base_file_name=values["base_file_name"],
        output_folder=values["output_folder"],
        output_type=values["output_type"],
        format=values["format"],
        date_format=values["date_format"],
        with_timeline=values["with_timeline"],
        include_empty=values["include_empty"],
        params=values["parameters"],
    )


def _configuration(**overrides: Any) -> Configuration:
    rawjson = _output()
    values: dict[str, Any] = {
        "plugin_prefixes": ["test"],
        "case": "test",
        "dir_tree": "",
        "temp_folder": ".tmp/extract/request",
        "output_folder": ".tmp/output",
        "plugin_folder": "test/plugin_config",
        "report_folder": "/data/$case/ogre/$dir_tree/ogre_report",
        "force_snake_case": True,
        "default_timeout": 3600,
        "inner_archive_password": None,
        "mapping": [_mapping()],
        "output": {"rawjson": rawjson},
    }
    values.update(overrides)
    return Configuration(**values)


def _outcome(**overrides):
    values = {
        "id": "{9219B312-D3E5-4CD7-A87E-B21350B01B4B}",
        "computer_name": "SampleOrc",
        "date": datetime(2025, 9, 4, 22, 11, 44, tzinfo=timezone.utc),
        "dir_tree": None,
        "archives": ["test/data/archive/SampleOrc.7z"],
    }
    values.update(overrides)
    return OrcOutcome(**values)


class TestVariableResolver(TestCase):
    def test_report_folder_uses_config_dir_tree_fallback_when_archive_has_none(self):
        resolver = VariableResolver(_configuration(), _outcome())

        self.assertEqual(
            resolver.resolve_report_folder(),
            "/data/test/ogre/ogre_report",
        )

    def test_report_folder_uses_archive_dir_tree_when_present(self):
        resolver = VariableResolver(
            _configuration(),
            _outcome(dir_tree="presta/SuperIR"),
        )

        self.assertEqual(
            resolver.resolve_report_folder(),
            "/data/test/ogre/presta/SuperIR/ogre_report",
        )

    def test_archive_output_resolution_preserves_existing_timestamp_behavior(self):
        config = _configuration()
        resolver = VariableResolver(config, _outcome(dir_tree="presta/SuperIR"))

        resolved = resolver.resolve_archive_output(
            config.output["rawjson"],
            "test/data/archive/SampleOrc.7z",
        )

        self.assertEqual(
            resolved.output_folder,
            ".tmp/output/SampleOrc/$mapping_label/presta/SuperIR",
        )
        self.assertEqual(
            resolved.base_file_name,
            "$parser_$file_name_20250904_221144",
        )

    def test_run_output_resolution_replaces_mapping_parser_file_and_computer(self):
        config = _configuration()
        resolver = VariableResolver(config, _outcome())
        archive_output = resolver.resolve_archive_output(
            config.output["rawjson"],
            "test/data/archive/SampleOrc.7z",
        )

        resolved = resolver.resolve_run_output(
            archive_output,
            mapping_label="text_output",
            parser="Void",
            file_path="/tmp/BITS_jobs.txt",
        )

        self.assertEqual(
            resolved.output_folder,
            ".tmp/output/SampleOrc/text_output",
        )
        self.assertEqual(
            resolved.base_file_name,
            "Void_BITS_jobs_20250904_221144",
        )

    def test_plugin_file_and_mapping_params_are_resolved_without_mutating_mapping(self):
        config = _configuration()
        mapping = config.mapping[0]
        resolver = VariableResolver(config, _outcome())

        plugin_file = resolver.resolve_plugin_file(
            mapping,
            "test/data/archive/SampleOrc.7z",
        )
        params = resolver.resolve_mapping_params(
            mapping,
            "test/data/archive/SampleOrc.7z",
        )

        self.assertEqual(plugin_file, "test/plugin_config/void.xml")
        self.assertEqual(params["folder"], ".tmp/output/SampleOrc/test")
        self.assertEqual(params["constant"], "7")
        self.assertEqual(mapping.plugin_file, "$plugin_folder/void.xml")


class TestRelativePathResolver(TestCase):
    def test_dotted_folder_name_is_preserved_in_all_source_templates(self):
        from ogre.run_preparation import RunVariables

        config = _configuration(
            output={"rawjson": _output(output_folder="$output_folder/$archive_name")},
            mapping=[
                _mapping(
                    plugin_file="$plugin_folder/$archive_name.xml",
                    params={"source": "$archive_name"},
                )
            ],
        )
        resolver = VariableResolver(
            config, RunVariables("host.v2", datetime(2025, 9, 4, tzinfo=timezone.utc), None)
        )

        self.assertEqual(
            resolver.resolve_archive_output(
                config.output["rawjson"], "/evidence/host.v2", source_name="host.v2"
            ).output_folder,
            ".tmp/output/host.v2",
        )
        self.assertEqual(
            resolver.resolve_plugin_file(
                config.mapping[0], "/evidence/host.v2", source_name="host.v2"
            ),
            "test/plugin_config/host.v2.xml",
        )
        self.assertEqual(
            resolver.resolve_mapping_params(
                config.mapping[0], "/evidence/host.v2", source_name="host.v2"
            )["source"],
            "host.v2",
        )
        self.assertEqual(
            resolver.resolve_archive_output(config.output["rawjson"], "main.7z").output_folder,
            ".tmp/output/main",
        )
        self.assertEqual(resolver.resolve_report_folder(), "/data/test/ogre/ogre_report")

    def test_relative_path_keeps_output_directories_and_flattens_file_basename(self):
        from ogre.run_preparation import RunVariables

        config = _configuration(
            output={
                "rawjson": _output(
                    output_folder="$output_folder/$relative_path",
                    base_file_name="$relative_path/$file_name",
                )
            }
        )
        resolver = VariableResolver(
            config, RunVariables("host.v2", datetime(2025, 9, 4, tzinfo=timezone.utc), None)
        )
        output = resolver.resolve_archive_output(
            config.output["rawjson"], "/evidence/host.v2", source_name="host.v2"
        )

        root = resolver.resolve_run_output(output, "event", "Void", "/evidence/a.evtx")
        nested = resolver.resolve_run_output(
            output, "event", "Void", "/evidence/logs/a.evtx", relative_path="logs"
        )
        deep = resolver.resolve_run_output(
            output, "event", "Void", "/evidence/a.evtx", relative_path="inner/logs"
        )

        self.assertEqual((root.output_folder, root.base_file_name), (".tmp/output", "a"))
        self.assertEqual(
            (nested.output_folder, nested.base_file_name),
            (".tmp/output/logs", "logs_a"),
        )
        self.assertEqual(
            (deep.output_folder, deep.base_file_name),
            (".tmp/output/inner/logs", "inner_logs_a"),
        )

    def test_empty_resolved_output_folder_is_rejected(self):
        from ogre.run_preparation import RunVariables

        config = _configuration(
            output={"rawjson": _output(output_folder="$relative_path")}
        )
        resolver = VariableResolver(
            config, RunVariables("host", datetime(2025, 9, 4, tzinfo=timezone.utc), None)
        )
        output = resolver.resolve_archive_output(config.output["rawjson"], "/evidence/host")

        with self.assertRaisesRegex(ValueError, "output folder"):
            resolver.resolve_run_output(output, "event", "Void", "/evidence/a.evtx")


class TestBatchEntryBuilder(TempFolderTestCase):
    def test_build_entry_preserves_metadata_and_resolved_output_contract(self):
        config = _configuration()
        outcome = _outcome()
        resolver = VariableResolver(config, outcome)
        archive_output = resolver.resolve_archive_output(
            config.output["rawjson"],
            "test/data/archive/SampleOrc.7z",
        )
        archive_outputs = {"rawjson": archive_output}
        mapping = config.mapping[0]
        file_mapping = FileMapping(
            file=os.path.join(self.temp_folder, "Event.7z", "BITS_jobs.txt"),
            archive_name="Event.7z",
            archive_file="BITS_jobs.txt",
            original_file="\\Windows\\System32\\BITS_jobs.txt",
            original_creation_date="2021-11-30T11:36:15.818000+00:00",
            original_modification_date="2021-11-30T11:36:20.364000+00:00",
            mapping=mapping,
            vss="{00000000-0000-0000-0000-000000000000}",
            volume_id="0x00a1",
            error=None,
        )

        entry = BatchEntryBuilder(config, outcome, resolver).build(
            archive="test/data/archive/SampleOrc.7z",
            archive_outputs=archive_outputs,
            file_mapping=file_mapping,
            selection=ParserSelection(
                plugin_file="test/plugin_config/void.xml",
                parser="Void",
                module="ogre.void_parser",
                batch=False,
            ),
            effective_path=os.path.join(self.temp_folder, "replayed", "input.hive"),
        )

        self.assertEqual(
            entry.file,
            os.path.abspath(os.path.join(self.temp_folder, "replayed", "input.hive")),
        )
        self.assertEqual(entry.volume_id, "0x00a1")
        self.assertEqual(entry.run_config.force_snake_case, True)
        self.assertEqual(
            entry.run_config.params["folder"], ".tmp/output/SampleOrc/test"
        )
        self.assertEqual(
            entry.run_config.output[0].output_folder,
            ".tmp/output/SampleOrc/text_output",
        )
        self.assertEqual(
            entry.run_config.output[0].base_file_name,
            "Void_BITS_jobs_20250904_221144",
        )

        metadata = entry.metadata
        self.assertEqual(metadata.computer, "SampleOrc")
        self.assertEqual(metadata.folder, "archive")
        self.assertEqual(metadata.archive, "SampleOrc.7z")
        self.assertEqual(metadata.subarchive, "Event.7z")
        self.assertEqual(
            metadata.orc_id, "{9219B312-D3E5-4CD7-A87E-B21350B01B4B}"
        )
        self.assertEqual(metadata.archive_filename, "BITS_jobs.txt")
        self.assertEqual(
            metadata.original_filename, "\\Windows\\System32\\BITS_jobs.txt"
        )
        self.assertEqual(metadata.vss, "{00000000-0000-0000-0000-000000000000}")
        creation_date = metadata.creation_date
        modif_date = metadata.modif_date
        assert creation_date is not None
        assert modif_date is not None
        self.assertEqual(
            creation_date.isoformat(), "2021-11-30T11:36:15.818000+00:00"
        )
        self.assertEqual(
            modif_date.isoformat(), "2021-11-30T11:36:20.364000+00:00"
        )

    def test_build_entry_raises_key_error_for_unknown_output_reference(self):
        mapping = _mapping(output=["missing_output"])
        config = _configuration(mapping=[mapping])
        outcome = _outcome()
        resolver = VariableResolver(config, outcome)
        file_mapping = FileMapping(
            file=os.path.join(self.temp_folder, "sample.txt"),
            archive_name="",
            archive_file="sample.txt",
            original_file=None,
            original_creation_date=None,
            original_modification_date=None,
            mapping=mapping,
            vss=None,
            error=None,
        )

        with self.assertRaises(KeyError) as context:
            BatchEntryBuilder(config, outcome, resolver).build(
                archive="test/data/archive/SampleOrc.7z",
                archive_outputs={},
                file_mapping=file_mapping,
                selection=ParserSelection(
                    plugin_file="test/plugin_config/void.xml",
                    parser="Void",
                    module="ogre.void_parser",
                    batch=False,
                ),
            )

        self.assertEqual(context.exception.args[0], "missing_output")


class TestRunConfigGrouper(TestCase):
    def test_same_xml_groups_only_matching_mapping_labels_and_timeouts(self):
        grouper = RunConfigGrouper()
        for label, timeout in [("first", 1), ("second", 1), ("first", 2), ("first", 1)]:
            grouper.add(Mock(), "plugin.xml", label, "module", "parser", True, timeout)
        self.assertEqual(
            [(run.mapping_label, run.timeout, len(run.batch_entries)) for run in grouper.map.values()],
            [("first", 1, 2), ("second", 1, 1), ("first", 2, 1)],
        )

    def test_grouper_preserves_existing_plugin_file_grouping_contract(self):
        config = _configuration()
        outcome = _outcome()
        resolver = VariableResolver(config, outcome)
        archive_output = resolver.resolve_archive_output(
            config.output["rawjson"],
            "test/data/archive/SampleOrc.7z",
        )
        file_mapping = FileMapping(
            file="/tmp/sample.txt",
            archive_name="",
            archive_file="sample.txt",
            original_file=None,
            original_creation_date=None,
            original_modification_date=None,
            mapping=config.mapping[0],
            vss=None,
            error=None,
        )
        builder = BatchEntryBuilder(config, outcome, resolver)
        first = builder.build(
            "test/data/archive/SampleOrc.7z",
            {"rawjson": archive_output},
            file_mapping,
            ParserSelection(
                "test/plugin_config/void.xml",
                "Void",
                "ogre.void_parser",
                False,
            ),
        )
        second = builder.build(
            "test/data/archive/SampleOrc.7z",
            {"rawjson": archive_output},
            file_mapping,
            ParserSelection(
                "test/plugin_config/void.xml",
                "Void",
                "ogre.void_parser",
                False,
            ),
        )

        grouper = RunConfigGrouper()
        grouper.add(
            first,
            "test/plugin_config/void.xml",
            "text_output",
            "ogre.void_parser",
            "Void",
            False,
            3600,
        )
        grouper.add(
            second,
            "test/plugin_config/void.xml",
            "text_output",
            "ogre.void_parser",
            "Void",
            False,
            3600,
        )

        self.assertEqual(len(grouper.map), 1)
        run = next(iter(grouper.map.values()))
        self.assertEqual(len(run.batch_entries), 2)
        self.assertEqual(run.plugin_file, "test/plugin_config/void.xml")
        self.assertEqual(run.mapping_label, "text_output")
        self.assertEqual(run.module, "ogre.void_parser")
        self.assertEqual(run.parser, "Void")
        self.assertFalse(run.batch)
        self.assertEqual(run.timeout, 3600)


class TestArchiveRunPlanner(TempFolderTestCase):
    def test_timezone_is_cached_in_metadata_and_logs_keep_per_file_execution(self):
        timezone_mapping = _mapping(
            plugin_file="setupapi.xml", params={"source_timezone_override": "UTC"},
        )
        plain_mapping = _mapping(plugin_file="other.xml")
        config = _configuration(
            mapping=[plain_mapping, timezone_mapping],
            registry_replay=False,
            sqlite_wal=False,
        )
        outcome = _outcome()
        resolver = VariableResolver(config, outcome)
        source = outcome.archives[0]
        hive = RegistryEvidence(
            Path(self.temp_folder, "SYSTEM"), "orc", source, None, None, "SYSTEM"
        )
        hive.path.write_bytes(b"fixture")

        def artifact(name, mapping):
            path = Path(self.temp_folder, name)
            evidence = RegistryEvidence(path, "orc", source, None, None, name)
            return FileMapping(
                str(path),
                "",
                name,
                None,
                None,
                None,
                mapping,
                None,
                None,
                registry_evidence=evidence,
            )

        mappings = [
            artifact("other.txt", plain_mapping),
            artifact("first.log", timezone_mapping),
            artifact("second.log", timezone_mapping),
        ]
        evidence_index = Mock()
        evidence_index.select.return_value = hive
        unpack = Mock(
            return_value=UnpackResult(
                mappings, [], source_timezone_evidence=evidence_index
            )
        )
        planner = ArchiveRunPlanner(
            config,
            outcome,
            None,
            {
                "SetupApi": PluginDefinition(
                    "SetupApi",
                    "test.setupapi",
                    False,
                    accepts_source_timezone=True,
                ),
                "Other": PluginDefinition("Other", "test.other", False),
            },
            resolver,
            unpack=unpack,
            load_parser=lambda path: (
                "SetupApi" if path == "setupapi.xml" else "Other",
                False,
            ),
        )
        with patch(
            "ogre.run_preparation.read_source_timezone_with_timeout",
            return_value="Europe/Paris",
        ) as read:
            result = planner.plan()

        self.assertTrue(unpack.call_args.kwargs["source_timezone"])
        read.assert_called_once_with(hive.path, config.default_timeout)
        self.assertEqual(result.errors, [])
        setupapi_key = ("setupapi.xml", timezone_mapping.mapping_label, timezone_mapping.timeout)
        self.assertFalse(result.runs.map[setupapi_key].batch)
        self.assertEqual(
            [
                entry.metadata.source_timezone
                for run in result.runs.map.values()
                for entry in run.batch_entries
            ],
            ["Europe/Paris"] * 3,
        )
        for entry in result.runs.map[setupapi_key].batch_entries:
            self.assertEqual(entry.run_config.params["source_timezone_override"], "UTC")
            self.assertEqual(
                entry.run_config.params["source_timezone_prepared"], "true"
            )

        with (
            patch(
                "ogre.run_preparation.read_source_timezone_with_timeout",
                side_effect=TimeoutError,
            ),
            self.assertLogs("ogre.run_preparation", level="WARNING"),
        ):
            result = planner.plan()
        self.assertEqual(result.errors, [])
        self.assertEqual(len(result.runs.map[setupapi_key].batch_entries), 2)
        self.assertIsNone(
            result.runs.map[setupapi_key].batch_entries[0].metadata.source_timezone
        )

    def test_planner_collects_unpack_errors_and_groups_valid_mappings(self):
        config = _configuration()
        outcome = _outcome(archives=["test/data/archive/SampleOrc.7z"])
        resolver = VariableResolver(config, outcome)
        mapping = config.mapping[0]
        file_mapping = FileMapping(
            file=os.path.join(self.temp_folder, "sample.txt"),
            archive_name="",
            archive_file="sample.txt",
            original_file=None,
            original_creation_date=None,
            original_modification_date=None,
            mapping=mapping,
            vss=None,
            error=None,
        )

        def fake_unpack(archive, password, inner_archive_password, mappings, temp_folder):
            self.assertEqual(archive, "test/data/archive/SampleOrc.7z")
            self.assertIsNone(password)
            self.assertIsNone(inner_archive_password)
            self.assertEqual(list(mappings), config.mapping)
            self.assertEqual(temp_folder, config.temp_folder)
            return UnpackResult([file_mapping], ["extract warning"])

        def fake_load_plugin_parser(plugin_file):
            self.assertEqual(plugin_file, "test/plugin_config/void.xml")
            return ("Void", False)

        planner = ArchiveRunPlanner(
            configuration=config,
            outcome=outcome,
            password=None,
            parsers={"Void": PluginDefinition("Void", "ogre.void_parser", False)},
            resolver=resolver,
            unpack=fake_unpack,
            load_parser=fake_load_plugin_parser,
        )

        result = planner.plan()

        self.assertEqual(result.errors, ["extract warning"])
        self.assertEqual(len(result.runs.map), 1)
        run = next(iter(result.runs.map.values()))
        self.assertEqual(run.parser, "Void")
        self.assertEqual(run.module, "ogre.void_parser")
        self.assertEqual(len(run.batch_entries), 1)


class TestRunPreparationConfigLoading(TempFolderTestCase):
    def setUp(self):
        super().setUp()
        clear_plugin_parser_cache()

    def tearDown(self):
        clear_plugin_parser_cache()
        super().tearDown()

    def test_load_config_validates_regex_and_outputs(self):
        config, plugins = load_config(
            os.path.join("test", "data", "test_commands.yaml"),
            {"temp_folder": self.temp_folder},
        )

        self.assertEqual(config.case, "test")
        self.assertIn("Void", plugins)

    def test_folder_scope_skips_invalid_original_name_regex(self):
        config_path = Path(self.temp_folder) / "folder.yaml"
        config_path.write_text(
            yaml.safe_dump(
                {
                    "case": "test",
                    "temp_folder": str(Path(self.temp_folder) / "tmp"),
                    "output_folder": str(Path(self.temp_folder) / "out"),
                    "plugin_folder": "test/plugin_config",
                    "mapping": [
                        {
                            "archive_file_pattern": r".*\.evtx$",
                            "plugin_file": "$plugin_folder/void.xml",
                            "mapping_label": "archive",
                            "output": ["raw"],
                        },
                        {
                            "original_file_pattern": "[",
                            "plugin_file": "missing.xml",
                            "mapping_label": "original",
                            "output": ["raw"],
                        },
                    ],
                    "output": {
                        "raw": {
                            "type": "file",
                            "format": "jsonl",
                            "date_format": "iso",
                            "output_folder": "$output_folder",
                            "base_file_name": "$file_name",
                        }
                    },
                }
            )
        )

        config, _ = load_config(str(config_path), {}, pattern_scope="archive")
        self.assertEqual(len(config.mapping), 2)
        with self.assertRaisesRegex(Exception, "original_file_pattern"):
            load_config(str(config_path), {})

    def test_load_plugin_parser_cache_is_owned_by_run_preparation(self):
        plugin_file = os.path.join("test", "plugin_config", "void.xml")

        self.assertEqual(load_plugin_parser(plugin_file), ("Void", False))
        self.assertEqual(load_plugin_parser(plugin_file), ("Void", False))

    def test_load_plugins_discovers_test_void_parser(self):
        plugins = load_plugins(["test"])

        self.assertIn("Void", plugins)
        self.assertEqual(plugins["Void"].module, "ogre.void_parser")
        self.assertFalse(plugins["Void"].accepts_recovered_registry)

    def test_load_plugins_discovers_replay_capability_from_external_description(self):
        module = Path(self.temp_folder) / "external_preparation_fixture.py"
        module.write_text(
            "from types import SimpleNamespace\n"
            "from dfir_ogre_common import OgrePlugin\n\n"
            "class Collector(OgrePlugin):\n"
            "    def description(self):\n"
            "        return SimpleNamespace(get_command=lambda: 'Collector', "
            "accepts_recovered_registry=True)\n\n"
            "class RegistryCollector(OgrePlugin):\n"
            "    def description(self):\n"
            "        return SimpleNamespace(get_command=lambda: 'RegistryCollector')\n"
        )
        self.addCleanup(sys.modules.pop, module.stem, None)
        with patch.object(sys, "path", [self.temp_folder, *sys.path]):
            plugins = load_plugins(["external_preparation_"])

        self.assertTrue(plugins["Collector"].accepts_recovered_registry)
        self.assertFalse(plugins["RegistryCollector"].accepts_recovered_registry)


class TestRunPreparationOrchestration(TempFolderTestCase):
    def test_context_load_copies_global_vars_and_adds_derived_values(self):
        global_vars = {"temp_folder": self.temp_folder}

        context = RunPreparationContext.load(
            os.path.join("test", "data", "test_commands_run.yaml"),
            os.path.join("test", "data", "archive", "SampleOrc.7z"),
            None,
            global_vars,
        )

        self.assertEqual(global_vars, {"temp_folder": self.temp_folder})
        self.assertEqual(context.global_vars["computer_name"], "SampleOrc")
        self.assertEqual(context.global_vars["orc_id"], context.outcome.id)
        self.assertEqual(
            context.global_vars["orc_start_date"], context.outcome.date.isoformat()
        )
        self.assertEqual(
            context.configuration.temp_folder.startswith(self.temp_folder), True
        )
        self.assertIn("Void", context.parsers)

    def test_prepare_runs_preserves_existing_grouping_and_metadata_contract(self):
        result = prepare_runs(
            os.path.join("test", "data", "test_commands_run.yaml"),
            os.path.join("test", "data", "archive", "SampleOrc.7z"),
            None,
            {"temp_folder": self.temp_folder},
        )

        self.assertEqual(result.errors, [])
        self.assertEqual(result.computer, "SampleOrc")
        self.assertEqual(result.output_folder, ".tmp/output")
        self.assertEqual(result.report_folder, ".tmp/output")
        by_label = {run.mapping_label: run for run in result.runs.map.values()}
        self.assertEqual(set(by_label), {"arp", "event"})
        for run in by_label.values():
            self.assertEqual(run.parser, "Void")
            self.assertEqual(run.module, "ogre.void_parser")
            self.assertFalse(run.batch)
            self.assertEqual(len(run.batch_entries), 1)

        archive_entry, = by_label["arp"].batch_entries
        self.assertEqual(archive_entry.metadata.archive_filename, "arp_cache.txt")
        self.assertEqual(archive_entry.metadata.computer, "SampleOrc")
        self.assertEqual(archive_entry.metadata.archive, "SampleOrc.7z")
        self.assertIsNone(archive_entry.metadata.subarchive)
        self.assertIsNone(archive_entry.metadata.original_filename)
        self.assertEqual(archive_entry.run_config.output[0].output_folder, "event")
        self.assertEqual(archive_entry.run_config.output[0].base_file_name, "test")

        original_entry, = by_label["event"].batch_entries
        self.assertEqual(original_entry.metadata.computer, "SampleOrc")
        self.assertEqual(original_entry.metadata.archive, "SampleOrc.7z")
        self.assertEqual(original_entry.metadata.subarchive, "Event.7z")
        archive_filename = original_entry.metadata.archive_filename
        creation_date = original_entry.metadata.creation_date
        modif_date = original_entry.metadata.modif_date
        assert archive_filename is not None
        assert creation_date is not None
        assert modif_date is not None
        self.assertIn(
            "Microsoft-Windows-Kernel-EventTracing%4Admin.evtx",
            archive_filename,
        )
        self.assertEqual(
            original_entry.metadata.original_filename,
            "\\Windows\\System32\\winevt\\Logs\\Microsoft-Windows-Kernel-EventTracing%4Admin.evtx",
        )
        self.assertEqual(
            creation_date.isoformat(),
            "2021-11-30T11:36:15.818000+00:00",
        )
        self.assertEqual(
            modif_date.isoformat(),
            "2021-11-30T11:36:20.364000+00:00",
        )
        self.assertEqual(
            original_entry.metadata.vss,
            "{00000000-0000-0000-0000-000000000000}",
        )

    def test_prepare_runs_preserves_unknown_output_key_error(self):
        with self.assertRaises(KeyError) as context:
            prepare_runs(
                os.path.join("test", "data", "test_commands_bad_output.yaml"),
                os.path.join("test", "data", "archive", "SampleOrc.7z"),
                None,
                {"temp_folder": self.temp_folder},
            )

        self.assertEqual(context.exception.args[0], "bad_output")


class TestRegistryReplayDistribution(TempFolderTestCase):
    def test_preparation_times_include_each_selected_hive_once(self):
        from dfir_ogre_common import recover_registry_hive

        root = Path(self.temp_folder).resolve()
        dirty_path = root / "dirty/SYSTEM"
        dirty_path.parent.mkdir()
        dirty_bytes, log_bytes = registry_dirt_fixture()
        dirty_path.write_bytes(dirty_bytes)
        dirty_path.with_suffix(".LOG1").write_bytes(log_bytes)
        clean_path = root / "clean/SYSTEM"
        clean_path.parent.mkdir()
        clean_hive = (
            Path(__file__).resolve().parents[2] / "dfir-ogre-common/test_data/hive/testhive"
        )
        clean_path.write_bytes(clean_hive.read_bytes())
        dirty, select_dirty = plugin_registry_evidence(dirty_path)
        clean, select_clean = plugin_registry_evidence(clean_path)
        select_dirty = Mock(wraps=select_dirty)
        select_clean = Mock(wraps=select_clean)
        replay = RegistryReplayPreparation(root / "work")

        with (
            patch(
                "ogre.registry_replay.time.perf_counter_ns",
                side_effect=[0, 5_000_000, 15_000_000, 25_000_000, 30_000_000, 37_000_000],
            ),
            patch("dfir_ogre_common.recover_registry_hive", wraps=recover_registry_hive) as recover,
            self.assertLogs("ogre.run_preparation", level="INFO") as logs,
        ):
            recovered = replay.path_for(dirty, select_dirty, "unit")
            self.assertEqual(replay.path_for(dirty, select_dirty, "batch"), recovered)
            self.assertEqual(replay.path_for(clean, select_clean, "unit"), clean_path)
            self.assertEqual(replay.path_for(clean, select_clean, "batch"), clean_path)

        recover.assert_called_once()
        select_dirty.assert_called_once()
        select_clean.assert_not_called()
        self.assertEqual(len(logs.output), 2)
        self.assertIn("status=recovered entries=1 reason=- preparation_ms=25.000", logs.output[0])
        self.assertIn("status=clean entries=0 reason=- preparation_ms=7.000", logs.output[1])
        entries = replay.reports()
        self.assertEqual(
            [(entry["preparation_ms"], entry["engine_ms"], entry["mappings"]) for entry in entries],
            [(25.0, 10.0, ["unit", "batch"]), (7.0, 0.0, ["unit", "batch"])],
        )
        self.assertEqual(
            registry_replay_summary(entries),
            {"hives_evaluated": 2, "total_preparation_ms": 32.0, "total_engine_ms": 10.0},
        )

    def test_unrecovered_hive_reuses_original_path_and_one_diagnostic(self):
        root = Path(self.temp_folder).resolve()
        primary_path = root / "SYSTEM"
        primary, _ = registry_dirt_fixture()
        primary_path.write_bytes(primary)
        evidence, select_logs = plugin_registry_evidence(primary_path)
        replay = RegistryReplayPreparation(root / "work")
        with self.assertLogs("ogre.run_preparation", level="INFO") as logs:
            self.assertEqual(replay.path_for(evidence, select_logs, "unit"), primary_path)
            self.assertEqual(replay.path_for(evidence, select_logs, "batch"), primary_path)

        self.assertEqual(len(logs.output), 1)
        diagnostic, = replay.reports()
        self.assertEqual(diagnostic["status"], "unrecovered")
        self.assertEqual(diagnostic["reason"], "no_logs")
        self.assertEqual(diagnostic["mappings"], ["unit", "batch"])
        self.assertFalse((root / "work").exists())

    def test_collection_replays_only_capable_readers(self):
        root = Path(self.temp_folder).resolve()
        source = root / "collection"
        (source / "hives").mkdir(parents=True)
        primary_path = source / "hives/SYSTEM"
        log_path = source / "hives/SYSTEM.LOG1"
        primary, log = registry_dirt_fixture()
        primary_path.write_bytes(primary)
        log_path.write_bytes(log)
        archive = root / "collection.7z"
        with py7zr.SevenZipFile(archive, "w") as collection:
            collection.write(primary_path, "hives/SYSTEM")
            collection.write(log_path, "hives/SYSTEM.LOG1")

        module = root / "external_replay_distribution.py"
        module.write_text(r'''
from pathlib import Path
from dfir_ogre_common import (
    OgreBatchedPlugin, Output, PluginConfiguration,
    PluginDescription, Record, Registry, RunReport, Value,
)


def write_value(entry, plugin_file, value):
    report = RunReport()
    with Output(entry.run_config, PluginConfiguration.load(plugin_file), entry.metadata) as output:
        row = Record()
        row.add("value", Value.String(str(value)))
        output.write(row)
        report.add_output_report(output.get_report())
    return report


class CollectorFixture(OgreBatchedPlugin):
    def description(self):
        return PluginDescription(
            "CollectorFixture", "Fixture",
            accepts_recovered_registry=True, accepts_sqlite_wal=True,
        )

    def parse(self, entries, plugin_file):
        entry = entries[0]
        for _ in range(2):
            key, = Registry.load(entry.file, "").glob_keys(r"\data-test")
            value = key.value_data("dword")
        return write_value(entry, plugin_file, value)


class RegistryFileCopy(OgreBatchedPlugin):
    def description(self):
        return PluginDescription("RegistryFileCopy", "Fixture")

    def parse(self, entries, plugin_file):
        entry = entries[0]
        value = int.from_bytes(Path(entry.file).read_bytes()[0x14cc:0x14d0], "little")
        return write_value(entry, plugin_file, value)
''')
        self.addCleanup(sys.modules.pop, module.stem, None)
        plugin_configs = {
            "native": Path(__file__).resolve().parents[2]
            / "dfir-ogre-plugin-windows/configuration/hive.xml",
        }
        for label, parser in (("external", "CollectorFixture"), ("raw", "RegistryFileCopy")):
            config = root / f"{label}.xml"
            config.write_text(
                f'<plugin parser="{parser}" batch="true"><mapping data_type="value">'
                '<fields><field input="value" parser="String"/></fields></mapping></plugin>'
            )
            plugin_configs[label] = config

        for source_kind in ("folder", "orc"):
            with self.subTest(source_kind=source_kind):
                config = root / f"{source_kind}.yaml"
                output = root / f"{source_kind}-out"
                config.write_text(yaml.safe_dump({
                    "plugin_prefixes": ["dfir_ogre_plugin_windows", "external_replay_"],
                    "case": "test",
                    "output_folder": str(output),
                    "report_folder": str(root / "reports"),
                    "temp_folder": str(root / "tmp"),
                    "plugin_folder": str(root),
                    "mapping": [
                        {
                            "archive_file_pattern": r"^hives/SYSTEM$",
                            "plugin_file": str(plugin_config),
                            "mapping_label": label,
                            "output": ["json"],
                        }
                        for label, plugin_config in plugin_configs.items()
                    ],
                    "output": {"json": {
                        "type": "file",
                        "format": "jsonl",
                        "date_format": "iso",
                        "output_folder": "$output_folder",
                        "base_file_name": "$file_name-$mapping_label",
                    }},
                }))

                with patch.object(sys, "path", [str(root), *sys.path]):
                    with self.assertLogs("ogre.run_preparation", level="INFO") as logs:
                        if source_kind == "folder":
                            prepared = prepare_folder_runs(
                                str(config), str(source), "host"
                            )
                        else:
                            prepared = prepare_runs(
                                str(config), str(archive), None
                            )

                self.assertEqual(prepared.errors, [])
                self.assertEqual(len(logs.output), 1)
                self.assertIn("status=recovered entries=1", logs.output[0])
                entry, = prepared.registry_replay
                self.assertCountEqual(entry["mappings"], ["native", "external"])
                self.assertEqual(entry["primary"]["member_path"], "hives/SYSTEM")
                self.assertEqual(entry["logs"][0]["member_path"], "hives/SYSTEM.LOG1")

                for run in prepared.runs.map.values():
                    result = (
                        run_batch_parser(run) if run.batch else run_parser(run.batch_entries[0], run)
                    )
                    self.assertFalse(result.last_error)
                native_rows = [
                    json.loads(row)
                    for row in (output / "SYSTEM-native.hive.jsonl").read_text().splitlines()
                ]
                dword, = [
                    row for row in native_rows
                    if row["path"] == r"\data-test" and row.get("name") == "dword"
                ]
                self.assertEqual(int(dword["data"]), 42)
                self.assertEqual(dword["ogre_md"]["archive_filename"], "hives/SYSTEM")
                for label, expected in (("external", "42"), ("raw", "7")):
                    row = json.loads((output / f"SYSTEM-{label}.value.jsonl").read_text())
                    self.assertEqual(row["value"], expected)
                    self.assertEqual(row["ogre_md"]["archive_filename"], "hives/SYSTEM")

                config.write_text(config.read_text() + "\nregistry_replay: false\n")
                with patch.object(sys, "path", [str(root), *sys.path]):
                    if source_kind == "folder":
                        disabled = prepare_folder_runs(str(config), str(source), "host")
                    else:
                        disabled = prepare_runs(str(config), str(archive), None)
                self.assertIsNone(disabled.registry_replay)
                for run in disabled.runs.map.values():
                    for entry in run.batch_entries:
                        self.assertEqual(Path(entry.file).read_bytes(), primary)

        self.assertEqual(primary_path.read_bytes(), primary)
        self.assertEqual(log_path.read_bytes(), log)
