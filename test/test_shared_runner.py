import csv
import json
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from ogre import archive_runner, cli
from ogre.parser_results import create_run_result
from ogre.reports import DataclassJSONEncoder
from ogre.run_preparation import OgreRunConfiguration, PrepareRunResult, RunConfigGrouper

from .hardening_helpers import TempFolderTestCase


class TestSharedRunner(TempFolderTestCase):
    def _prepared(self, *, computer="host", orc_id=None, errors=None):
        return PrepareRunResult(
            archive=None,
            runs=RunConfigGrouper(),
            errors=list(errors or []),
            computer=computer,
            orc_id=orc_id,
            output_folder=str(Path(self.temp_folder) / "out"),
            report_folder=str(Path(self.temp_folder) / "reports"),
            tmp_folder=str(Path(self.temp_folder) / "tmp" / "uuid"),
        )

    def test_zero_runs_builds_error_report_without_starting_manager(self):
        from ogre.archive_runner import execute_prepared_runs

        prepared = self._prepared(errors=["No files matched"])
        with mock.patch(
            "ogre.archive_runner.multiprocessing.Manager",
            side_effect=AssertionError("unused manager started"),
        ):
            report = execute_prepared_runs(prepared, "dfir-ogre folder", "2025-09-04T22:11:44+00:00")

        self.assertEqual(report.extract_errors, ["No files matched"])
        self.assertEqual(report.summary, [])
        self.assertEqual(report.run_results, [])
        self.assertIsNone(report.orc_id)

    def test_report_records_error_count_without_a_last_error(self):
        result = create_run_result("events", "Parser", "test", "now", {})
        result.num_errors = 2
        builder = archive_runner.ReportBuilder("now", "cmd", "host", None, "out")
        builder.add_result(result, "events")
        self.assertIn("2 error(s)", builder.get_report().parsing_errors[0])

    def test_existing_result_aggregation_is_used_for_prepared_run(self):
        from ogre.archive_runner import execute_prepared_runs

        prepared = self._prepared(orc_id="orc-1", errors=["scan warning"])
        prepared.runs.map[("plugin.xml", "event", 10)] = OgreRunConfiguration(
            [mock.Mock(file="/evidence/a.evtx")],
            "plugin.xml",
            "event",
            "plugin.module",
            "Parser",
            False,
            10,
        )
        result = create_run_result("event", "Parser", "plugin.module", "start", {})
        result.rows = 3
        result.time_s = 1.5
        result.last_error = "bad row"
        result.num_errors = 1
        with mock.patch("ogre.archive_runner.multiprocessing.Manager", return_value=object()):
            with mock.patch("ogre.archive_runner.run_parser_with_timeout", return_value=result):
                report = execute_prepared_runs(
                    prepared, "dfir-ogre orc", "2025-09-04T22:11:44+00:00"
                )

        self.assertEqual(report.extract_errors, ["scan warning"])
        self.assertEqual(len(report.run_results), 1)
        self.assertEqual(report.summary[0].rows, 3)
        self.assertEqual(report.summary[0].runs, 1)
        self.assertEqual(len(report.parsing_errors), 1)
        self.assertIn("bad row", report.parsing_errors[0])

    def test_replay_report_totals_are_available_without_workers(self):
        prepared = self._prepared()
        prepared.registry_replay = [
            {"preparation_ms": 25.0, "engine_ms": 10.0, "mappings": ["a", "b"]},
            {"preparation_ms": 7.0, "engine_ms": 0.0, "mappings": ["a"]},
        ]

        report = archive_runner.execute_prepared_runs(prepared, "ogre orc", "start")
        data = json.loads(json.dumps(report, cls=DataclassJSONEncoder))

        self.assertEqual(data["registry_replay"], prepared.registry_replay)
        self.assertEqual(
            data["registry_replay_summary"],
            {
                "hives_evaluated": 2,
                "total_preparation_ms": 32.0,
                "total_engine_ms": 10.0,
            },
        )

    def test_report_writer_removes_only_generated_temp_child(self):
        from ogre.archive_runner import write_report_and_cleanup

        prepared = self._prepared()
        temp_child = Path(prepared.tmp_folder)
        temp_child.mkdir(parents=True)
        sibling = temp_child.parent / "other-run"
        sibling.mkdir()

        report_path = write_report_and_cleanup(
            {"computer": "host", "orc_id": None, "source_folder": "/evidence/host"},
            prepared,
            "report_host_uuid.json",
        )

        self.assertEqual(Path(report_path).name, "report_host_uuid.json")
        self.assertEqual(json.loads(Path(report_path).read_text())["orc_id"], None)
        self.assertFalse(temp_child.exists())
        self.assertTrue(sibling.exists())

    def test_interrupted_archive_parse_removes_its_replay_workspace(self):
        prepared = self._prepared(orc_id="orc-1")
        temp_child = Path(prepared.tmp_folder)
        temp_child.mkdir(parents=True)
        (temp_child / "SYSTEM").write_bytes(b"recovered copy")

        with (
            mock.patch("ogre.archive_runner.prepare_runs", return_value=prepared),
            mock.patch("ogre.archive_runner.execute_prepared_runs", side_effect=KeyboardInterrupt),
            self.assertRaises(KeyboardInterrupt),
        ):
            archive_runner.parse_archive(
                "config.yaml", "main.7z", {}, None, "dfir-ogre orc", registry_replay=True
            )

        self.assertFalse(temp_child.exists())

    def test_archive_report_command_redacts_both_password_forms(self):
        for password_args in (["--password", "example-secret"], ["--password=example-secret"]):
            argv = ["ogre", "orc", "--archive", "collection.7z", "--configuration", "settings", *password_args]
            with (
                mock.patch("sys.argv", argv),
                mock.patch("ogre.archive_runner.init_logger"),
                mock.patch("ogre.archive_runner.parse_archive") as parse,
            ):
                cli.main()
            self.assertEqual(parse.call_args.args[3], "example-secret")
            self.assertNotIn("example-secret", parse.call_args.args[4])
            self.assertIn("collection.7z", parse.call_args.args[4])

    def test_timeline_uses_only_this_runs_records_and_preserves_configured_roots(self):
        root = Path(self.temp_folder).resolve()
        output = root / "O'Brien" / "data"
        temporary = root / "O'Brien" / "temp"
        timeline = root / "O'Brien" / "timeline"
        row = dict(timestamp="2025", timestamp_meaning="event", data_type="test",
                   related_user="", description="ours", additional_description="")
        output.mkdir(parents=True)
        temporary.mkdir(parents=True)
        (output / "other.test.jsonl").write_text(json.dumps(dict(row, description="other")))
        (temporary / "keep").touch()
        config = root / "settings.yaml"
        config.write_text(json.dumps({
            "output_folder": str(root / "$case" / "data"),
            "temp_folder": str(root / "$case" / "temp"),
            "plugin_folder": str(root),
        }))
        def parse_archive(config, archive, variables, password, command_line, **kwargs):
            self.assertNotIn("example-secret", command_line)
            destination = Path(variables["output_folder"])
            self.assertEqual(destination.parent, output)
            (destination / "this.test.jsonl").write_text(json.dumps(row))
            return SimpleNamespace(computer="host")

        argv = ["ogre", "timeline", "--archive", "collection.7z", "--configuration",
                str(config), "--timeline_folder", str(timeline), "--case", "O'Brien",
                "--password=example-secret"]
        with mock.patch("sys.argv", argv), mock.patch("ogre.cli._parse_archive", side_effect=parse_archive):
            cli.main()

        with (timeline / "host.timeline.csv").open() as source:
            self.assertEqual([r["description"] for r in csv.DictReader(source)], ["ours"])
        self.assertEqual([p.name for p in output.iterdir()], ["other.test.jsonl"])
        self.assertEqual([p.name for p in temporary.iterdir()], ["keep"])

    def test_timeline_enables_replay_during_archive_parsing(self):
        root = Path(self.temp_folder)
        config = root / "config.yaml"
        config.write_text(json.dumps({
            "output_folder": str(root / "extracted"),
            "temp_folder": str(root / "temp"),
            "plugin_folder": str(root),
        }))
        timeline = root / "timeline"
        argv = [
            "dfir-ogre", "timeline", "--archive", "collection.7z", "--configuration",
            str(config), "--timeline_folder", str(timeline), "--registry_replay",
        ]
        with (
            mock.patch("sys.argv", argv),
            mock.patch("ogre.cli._parse_archive", return_value=SimpleNamespace(computer="host")) as parse,
            mock.patch("ogre.cli.build_timeline") as build,
        ):
            cli.main()

        self.assertTrue(parse.call_args.kwargs["registry_replay"])
        self.assertEqual(parse.call_args.args[2]["report_folder"], str(timeline))
        self.assertEqual(build.call_args.args[1], str(timeline / "host.timeline.csv"))

    def test_archive_wrapper_keeps_existing_filename_and_json_fields(self):
        prepared = self._prepared(orc_id="orc-1")
        prepared.archive = "main.7z"
        with mock.patch("ogre.archive_runner.prepare_runs", return_value=prepared):
            with mock.patch(
                "ogre.archive_runner.multiprocessing.Manager",
                side_effect=AssertionError("unused manager started"),
            ):
                report = archive_runner.parse_archive(
                    "config.yaml", "main.7z", {}, None, "dfir-ogre orc"
                )

        report_path = Path(prepared.report_folder) / "report_host_orc-1.json"
        report_json = json.loads(report_path.read_text())
        self.assertEqual(report.orc_id, "orc-1")
        self.assertEqual(report_json["orc_id"], "orc-1")
        self.assertNotIn("source_folder", report_json)
        self.assertNotIn("run_id", report_json)
        self.assertNotIn("registry_replay", report_json)
        self.assertNotIn("registry_replay_summary", report_json)
