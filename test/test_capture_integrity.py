import csv
from pathlib import Path
from unittest.mock import Mock, patch


from ogre.configuration import Mapping
from ogre.folder_input import scan_folder
from ogre.orc_mapping import FileMapping, UnpackResult
from ogre.registry_replay import RegistryEvidence
from ogre.run_preparation import (
    ArchiveRunPlanner,
    BatchEntryBuilder,
    ParserSelection,
    PluginDefinition,
    VariableResolver,
)

from .hardening_helpers import TempFolderTestCase
from .test_run_preparation import _configuration, _mapping, _outcome


_LIVE = "00000000-0000-0000-0000-000000000000"
_SYSTEM = r"C:\Windows\System32\config\SYSTEM"
_FIELDS = [
    "SampleName",
    "FullName",
    "CreationDate",
    "LastModificationDate",
    "SnapshotID",
    "VolumeID",
]
_ALL_DATA = Mapping(
    r".*\.data$", None, "plugin.xml", "artifact", False, False, 10, {}, []
)


class TestCaptureIntegrity(TempFolderTestCase):
    def _write(self, relative: str, contents: bytes = b"fixture") -> Path:
        path = Path(self.temp_folder, relative)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(contents)
        return path.resolve()

    def _indexed(self, folder, files):
        for name, _, _ in files:
            self._write(f"{folder}/{name}")
        with (Path(self.temp_folder, folder) / "GetThis.csv").open("w") as stream:
            writer = csv.writer(stream)
            writer.writerow(_FIELDS)
            for name, original, volume in files:
                writer.writerow([name, original, "", "", _LIVE, volume])

    def test_registry_and_wal_companions_are_scoped_to_the_folder_index(self):
        self._indexed(
            "capture-a",
            [
                ("hive.data", _SYSTEM, "A1"),
                ("base.data", r"C:\Users\A\Index.db", "A1"),
                ("other-base.data", r"C:\Users\A\Other.db", "A1"),
                ("right-wal.data", r"C:\Users\A\Other.db-wal", "A1"),
                ("right.data", _SYSTEM + ".LOG2", "A1"),
            ],
        )
        self._indexed(
            "capture-b",
            [
                ("wrong-log.data", _SYSTEM + ".LOG1", "A1"),
                ("wrong-wal.data", r"C:\Users\A\Index.db-wal", "A1"),
                ("competing-wal.data", r"C:\Users\A\Other.db-wal", "A1"),
            ],
        )
        result = scan_folder(
            Path(self.temp_folder).resolve(),
            [_ALL_DATA],
            [],
            registry_replay=True,
            sqlite_wal=True,
        )
        files = {
            item.archive_file: item.registry_evidence for item in result.valid_mapping
        }

        logs = result.registry_evidence.select(files["capture-a/hive.data"]).logs
        self.assertEqual(list(logs), ["log2"])
        self.assertEqual(logs["log2"].member_path, "capture-a/right.data")
        self.assertIsNone(
            result.sqlite_wal_evidence.select(files["capture-a/base.data"])
        )
        wal = result.sqlite_wal_evidence.select(files["capture-a/other-base.data"])
        self.assertEqual(wal.member_path, "capture-a/right-wal.data")

    def test_batch_entry_retains_folder_index_identity_without_inventory(self):
        self._indexed("capture-a", [("hive.data", _SYSTEM, "A1")])
        self._indexed("capture-b", [("hive.data", _SYSTEM, "A1")])
        root = Path(self.temp_folder).resolve()
        result = scan_folder(root, [_ALL_DATA], [])
        config, outcome = _configuration(), _outcome()
        builder = BatchEntryBuilder(config, outcome, VariableResolver(config, outcome))
        selection = ParserSelection("plugin.xml", "Selected", "selected", True)
        entries = [
            builder.build(str(root), {}, mapping, selection, source_name=root.name)
            for mapping in result.valid_mapping
        ]

        self.assertEqual(
            [entry.capture_id for entry in entries],
            [str(root / image / "GetThis.csv") for image in ("capture-a", "capture-b")],
        )

    def test_nested_loose_windows_installation_uses_its_own_system_hive(self):
        self._write("outer/Windows/System32/config/SYSTEM")
        inner = self._write("outer/Users/A/Backup/Windows/System32/config/SYSTEM")
        self._write(
            "outer/Users/A/Backup/Users/A/AppData/Microsoft/Windows/artifact.data"
        )

        result = scan_folder(
            Path(self.temp_folder).resolve(), [_ALL_DATA], [], source_timezone=True
        )
        (artifact,) = result.valid_mapping

        self.assertEqual(
            result.source_timezone_evidence.select(artifact.registry_evidence).path,
            inner,
        )

    def test_setupapi_under_nested_windows_inf_never_uses_the_outer_hive(self):
        outer = self._write("first/Windows/System32/config/SYSTEM")
        self._write("first/Windows/INF/setupapi.dev.log")
        self._write("first/Users/Alice/backup/Windows/INF/setupapi.dev.log")
        root = Path(self.temp_folder).resolve()
        mapping = Mapping(
            r".*setupapi\.dev\.log$",
            None,
            "plugin.xml",
            "setupapi",
            False,
            False,
            10,
            {},
            [],
        )
        result = scan_folder(root, [mapping], [], source_timezone=True)
        index = result.source_timezone_evidence
        files = {
            item.archive_file: item.registry_evidence for item in result.valid_mapping
        }

        self.assertEqual(
            index.select(files["first/Windows/INF/setupapi.dev.log"]).path, outer
        )
        self.assertIsNone(
            index.select(files["first/Users/Alice/backup/Windows/INF/setupapi.dev.log"])
        )

    def test_profile_volume_can_join_unique_system_within_its_own_index(self):
        self._indexed(
            "capture-a",
            [
                ("system.hive", _SYSTEM, "A1"),
                ("profile.data", r"D:\Users\A\NTUSER.DAT", "B2"),
                ("setupapi.data", r"D:\Windows\inf\setupapi.dev.log", "B2"),
            ],
        )
        self._indexed("capture-b", [("system.hive", _SYSTEM, "A1")])
        result = scan_folder(
            Path(self.temp_folder).resolve(), [_ALL_DATA], [], source_timezone=True
        )
        files = {
            item.archive_file: item.registry_evidence for item in result.valid_mapping
        }
        index = result.source_timezone_evidence

        self.assertIsNone(index.select(files["capture-a/profile.data"]))
        self.assertEqual(
            index.select(
                files["capture-a/profile.data"], allow_profile_volume=True
            ).member_path,
            "capture-a/system.hive",
        )
        self.assertIsNone(
            index.select(files["capture-a/setupapi.data"], allow_profile_volume=True)
        )

    def _plan(
        self,
        definition,
        *,
        registry_replay=True,
        sqlite_wal=True,
        hive=None,
        matching=True,
        file_count=1,
    ):
        mapping = _mapping(plugin_file="selected.xml")
        config = _configuration(
            mapping=[mapping], registry_replay=registry_replay, sqlite_wal=sqlite_wal
        )
        outcome = _outcome()
        source = outcome.archives[0]
        files = []
        for number in range(file_count):
            path = self._write(f"artifact-{number}.data")
            evidence = RegistryEvidence(path, "orc", source, None, None, path.name)
            files.append(
                FileMapping(
                    str(path),
                    "",
                    path.name,
                    None,
                    None,
                    None,
                    mapping,
                    None,
                    None,
                    registry_evidence=evidence,
                )
            )
        index = Mock()
        index.select.return_value = hive if matching else None
        unpack = Mock(
            return_value=UnpackResult(files, [], source_timezone_evidence=index)
        )
        planner = ArchiveRunPlanner(
            config,
            outcome,
            None,
            {
                "Selected": definition,
                "Unused": PluginDefinition(
                    "Unused",
                    "unused",
                    True,
                    accepts_recovered_registry=True,
                    accepts_sqlite_wal=True,
                    accepts_source_timezone=True,
                ),
            },
            VariableResolver(config, outcome),
            unpack=unpack,
            load_parser=lambda _: ("Selected", True),
            registry_replay=registry_replay,
        )
        result = planner.plan()
        return unpack.call_args.kwargs, next(
            iter(result.runs.map.values())
        ).batch_entries[0]

    def test_inventory_ignores_capabilities_of_unconfigured_parsers(self):
        options, _ = self._plan(PluginDefinition("Selected", "selected", True))
        self.assertEqual(options, {})

    def test_only_requested_inventory_flags_are_enabled(self):
        definition = PluginDefinition(
            "Selected", "selected", True, accepts_sqlite_wal=True
        )
        options, _ = self._plan(definition)
        self.assertEqual(options, {"sqlite_wal": True})

    def test_prepared_system_hive_path_and_source_are_shared_with_batch_entry(self):
        hive_path = self._write("SYSTEM")
        hive = RegistryEvidence(
            hive_path, "orc", "source", None, "GetThis.csv", "system.data", _SYSTEM
        )
        definition = PluginDefinition(
            "Selected", "selected", True, accepts_system_hive=True
        )
        options, entry = self._plan(
            definition, registry_replay=False, sqlite_wal=False, hive=hive
        )
        self.assertEqual(options, {"source_timezone": True})
        self.assertTrue(entry.system_hive_prepared)
        self.assertEqual(entry.system_hive, str(hive_path))
        self.assertEqual(entry.system_hive_source, _SYSTEM)

        _, unmatched = self._plan(
            definition,
            registry_replay=False,
            sqlite_wal=False,
            hive=hive,
            matching=False,
        )
        self.assertTrue(unmatched.system_hive_prepared)
        self.assertIsNone(unmatched.system_hive)

    def test_system_hive_extraction_and_timezone_lookup_are_shared(self):
        hive_path = self._write("SYSTEM")
        extract = Mock()
        hive = RegistryEvidence(
            hive_path,
            "orc",
            "source",
            None,
            "GetThis.csv",
            "system.data",
            _SYSTEM,
            extract=extract,
        )
        definition = PluginDefinition(
            "Selected",
            "selected",
            True,
            accepts_source_timezone=True,
            accepts_system_hive=True,
        )
        with patch(
            "ogre.run_preparation.read_source_timezone_with_timeout",
            return_value="Europe/Paris",
        ) as read:
            _, entry = self._plan(
                definition,
                registry_replay=False,
                sqlite_wal=False,
                hive=hive,
                file_count=5,
            )
        extract.assert_called_once_with([hive])
        read.assert_called_once()
        self.assertEqual(entry.system_hive, str(hive_path))
        self.assertEqual(entry.metadata.source_timezone, "Europe/Paris")

    def test_oversized_system_hive_is_not_extracted_for_preparation(self):
        hive_path = Path(self.temp_folder, "oversized-SYSTEM").absolute()
        extract = Mock(
            side_effect=AssertionError("oversized hive must not be extracted")
        )
        hive = RegistryEvidence(
            hive_path,
            "orc",
            "source",
            None,
            "GetThis.csv",
            "system.data",
            _SYSTEM,
            declared_size=9,
            extract=extract,
        )
        definition = PluginDefinition(
            "Selected", "selected", True, accepts_source_timezone=True
        )
        with (
            patch("ogre.run_preparation.REGISTRY_REPLAY_MAX_HIVE_BYTES", 8),
            self.assertLogs("ogre.run_preparation", level="WARNING"),
        ):
            _, entry = self._plan(
                definition, registry_replay=False, sqlite_wal=False, hive=hive
            )
        extract.assert_not_called()
        self.assertIsNone(entry.metadata.source_timezone)

    def test_oversized_loose_hive_is_not_read_for_timezone(self):
        hive_path = self._write("SYSTEM", b"123456789")
        hive = RegistryEvidence(
            hive_path, "folder", "source", None, None, "Windows/System32/config/SYSTEM"
        )
        definition = PluginDefinition(
            "Selected", "selected", True, accepts_source_timezone=True
        )
        with (
            patch("ogre.run_preparation.REGISTRY_REPLAY_MAX_HIVE_BYTES", 8),
            patch("ogre.run_preparation.read_source_timezone_with_timeout") as read,
            self.assertLogs("ogre.run_preparation", level="WARNING"),
        ):
            _, entry = self._plan(
                definition, registry_replay=False, sqlite_wal=False, hive=hive
            )
        read.assert_not_called()
        self.assertIsNone(entry.metadata.source_timezone)
