import os
import csv
import io
from pathlib import Path
from unittest.mock import patch

import py7zr
import yaml

from ogre.configuration import Mapping, load_mapping
from ogre.dfir_orc_unpack import load_archive_metadata, unpack_dfir_orc
from ogre.orc_mapping import read_getthis_mappings
from ogre.sevenzip_rename_factory import rename_file

from .hardening_helpers import TempFolderTestCase


class TestDfirOrcUnpackHardening(TempFolderTestCase):
    def test_mapped_paths_reject_collisions_between_ordinary_and_shortened_names(self):
        work = Path(self.temp_folder)
        main = work / "collection.7z"
        long_member = "a" * 241 + ".data"
        short_member = rename_file(long_member)
        index = (
            "SampleName,FullName,CreationDate,LastModificationDate,SnapshotID\n"
            f"{long_member},long.txt,,,\n"
        )
        with py7zr.SevenZipFile(main, "w") as archive:
            archive.writestr(index.encode(), "GetThis.csv")
            archive.writestr(b"short", short_member)
            archive.writestr(b"long", long_member)
            archive.writestr(b"control", "control.txt")
        mappings = [
            Mapping(r"[0-9a-f]{64}$|control\.txt$", None, "unused.xml", "raw", True,
                    False, 10, {}, []),
            Mapping(None, r"long\.txt$", "unused.xml", "original", True, False, 10, {}, []),
        ]

        result = unpack_dfir_orc(str(main), None, None, mappings, str(work / "output"))

        (control,) = result.valid_mapping
        self.assertEqual(control.archive_file, "control.txt")
        self.assertEqual(Path(control.file).read_bytes(), b"control")
        self.assertEqual(sum("Ambiguous extraction destination" in e for e in result.errors), 2)

    def test_getthis_symlink_is_rejected_without_evidence_inventory(self):
        work = Path(self.temp_folder)
        main = work / "collection.7z"
        collection = work / "collection"
        collection.mkdir()
        regular_index = collection / "GetThis.csv"
        regular_index.write_text(
            "SampleName,FullName,CreationDate,LastModificationDate,SnapshotID\n"
            "sample.data,sample.txt,,,\n",
            encoding="utf-8",
        )
        index = work / "GetThis.csv"
        try:
            index.symlink_to("collection/GetThis.csv")
        except (NotImplementedError, OSError):
            self.skipTest("Symbolic link creation is unavailable")
        with py7zr.SevenZipFile(main, "w") as archive:
            archive.write(regular_index, "collection/GetThis.csv")
            archive.write(index, index.name)
            archive.writestr(b"original", "collection/sample.data")
            archive.writestr(b"unindexed", "sample.data")
        mapping = Mapping(None, r"sample\.txt$", "unused.xml", "original", True, False, 10, {}, [])

        result = unpack_dfir_orc(str(main), None, None, [mapping], str(work / "output"))

        (mapped,) = result.valid_mapping
        self.assertEqual(mapped.archive_file, "collection/sample.data")
        self.assertEqual(Path(mapped.file).read_bytes(), b"original")
        self.assertTrue(any("not a unique regular file" in e for e in result.errors), result.errors)

    def _escaped_path(self, filename):
        path = os.path.abspath(os.path.join(self.temp_folder, "..", filename))
        self.addCleanup(lambda: os.path.exists(path) and os.remove(path))
        return path

    def _write_archive_entry(self, archive, entry_name, data):
        with py7zr.SevenZipFile(archive, "w") as archive7z:
            archive7z._writestr(data, entry_name)

    def test_unpack_missing_archive_returns_error_list(self):
        result = unpack_dfir_orc(
            os.path.join(self.temp_folder, "missing.7z"),
            None,
            None,
            [],
            self.temp_folder,
        )

        self.assertEqual(result.valid_mapping, [])
        self.assertEqual(len(result.errors), 1)
        self.assertIn("not found or is not a file", result.errors[0])

    def test_unpack_non_7z_archive_returns_error_list(self):
        result = unpack_dfir_orc("README.md", None, None, [], self.temp_folder)

        self.assertEqual(result.valid_mapping, [])
        self.assertEqual(result.errors, ["'README.md' is not a 7z file"])

    def test_unpack_rejects_traversal_nested_archive_entry(self):
        archive = os.path.join(self.temp_folder, "main.7z")
        escaped = self._escaped_path("escaped.7z")
        self._write_archive_entry(archive, "../../../escaped.7z", b"owned")

        result = unpack_dfir_orc(archive, None, None, [], self.temp_folder)

        self.assertFalse(os.path.exists(escaped))
        self.assertEqual(result.valid_mapping, [])
        self.assertTrue(
            any("Unsafe archive member path" in error for error in result.errors),
            result.errors,
        )

    def test_unpack_rejects_traversal_inner_archive_entry(self):
        inner_archive = os.path.join(self.temp_folder, "inner.7z")
        main_archive = os.path.join(self.temp_folder, "main.7z")
        escaped = self._escaped_path("inner-escaped.txt")
        self._write_archive_entry(
            inner_archive,
            "../../../inner-escaped.txt",
            b"inner-owned",
        )
        with py7zr.SevenZipFile(main_archive, "w") as archive7z:
            archive7z.write(inner_archive, "inner.7z")
        mapping = [
            Mapping(
                ".*\\.txt$",
                None,
                "unused.xml",
                "text",
                True,
                False,
                10,
                {},
                [],
            )
        ]

        result = unpack_dfir_orc(main_archive, None, None, mapping, self.temp_folder)

        self.assertFalse(os.path.exists(escaped))
        self.assertEqual(result.valid_mapping, [])
        self.assertTrue(
            any("Unsafe archive member path" in error for error in result.errors),
            result.errors,
        )

    def test_missing_nested_getthis_sample_is_an_extraction_error(self):
        work = Path(self.temp_folder)
        inner = work / "inner.7z"
        main = work / "main.7z"
        index = work / "GetThis.csv"
        index.write_text(
            "SampleName,FullName,CreationDate,LastModificationDate,SnapshotID\r\n"
            "missing.data,C:\\Windows\\missing.txt,,,\r\n"
            "present.data,C:\\Windows\\present.txt,,,\r\n"
        )
        with py7zr.SevenZipFile(inner, "w") as archive:
            archive.write(index, index.name)
            archive.writestr(b"present", "present.data")
        with py7zr.SevenZipFile(main, "w") as archive:
            archive.write(inner, inner.name)
        mapping = [
            load_mapping(
                {"original_file_pattern": r".*\.txt$", "plugin_file": "unused.xml",
                 "mapping_label": "text", "output": ["raw_data"]},
                3600, True,
            )
        ]
        result = unpack_dfir_orc(str(main), None, None, mapping, str(work / "output"))
        (mapped,) = result.valid_mapping
        self.assertEqual(Path(mapped.file).read_bytes(), b"present")
        self.assertEqual(len(result.errors), 1)
        self.assertIn("missing.data", result.errors[0])

    def test_scheduled_tasks_route_the_primary_stream_only(self):
        work = Path(self.temp_folder)
        main = work / "collection.7z"
        index = (
            "SampleName,FullName,CreationDate,LastModificationDate,SnapshotID,AttrType,AttrName\n"
            "task.data,\\Windows\\System32\\Tasks\\ExchangeTask,,,,$DATA,\n"
            "stream.data,\\Windows\\System32\\Tasks\\ExchangeTask,,,,$DATA,alternate\n"
        )
        with py7zr.SevenZipFile(main, "w") as archive:
            archive.writestr(index.encode(), "GetThis.csv")
            archive.writestr(b"<Task/>", "task.data")
            archive.writestr(b"alternate content", "stream.data")
        shipped = yaml.safe_load(
            (Path(__file__).resolve().parents[1] / "configuration" / "ogre.yaml").read_text()
        )
        task = next(
            mapping for mapping in shipped["mapping"]
            if mapping["mapping_label"] == "scheduled_task_files"
        )
        unfiltered = load_mapping(
            {**task, "mapping_label": "unfiltered", "skip_named_streams": False},
            3600, True,
        )
        result = unpack_dfir_orc(
            str(main), None, None, [load_mapping(task, 3600, True), unfiltered],
            str(work / "output"),
        )
        self.assertEqual(result.errors, [])
        self.assertCountEqual(
            [(entry.mapping.mapping_label, entry.archive_file) for entry in result.valid_mapping],
            [
                ("scheduled_task_files", "task.data"),
                ("unfiltered", "task.data"),
                ("unfiltered", "stream.data"),
            ],
        )

    def test_original_routing_prefers_matching_long_name_for_extensionless_alias(self):
        work = Path(self.temp_folder)
        main = work / "collection.7z"
        index = (
            "SampleName,FullName,CreationDate,LastModificationDate,SnapshotID\n"
            "paired.data,\\Windows\\System32\\Tasks\\QUEUER~1,,,live\n"
            "paired.data,\\Windows\\System32\\Tasks\\QueueReporting,,,live\n"
            "only.data,\\Windows\\System32\\Tasks\\REPORT~1,,,live\n"
            "other.data,\\Windows\\System32\\Tasks\\Reporting,,,live\n"
        )
        with py7zr.SevenZipFile(main, "w") as archive:
            archive.writestr(index.encode(), "GetThis.csv")
            for name in ("paired.data", "only.data", "other.data"):
                archive.writestr(b"<Task/>", name)

        base = {
            "original_file_pattern": r".*\\Tasks\\.+$",
            "plugin_file": "unused.xml",
            "output": ["raw_data"],
        }
        mappings = [
            load_mapping({**base, "mapping_label": "default"}, 3600, True),
            load_mapping({
                **base, "mapping_label": "all_names", "skip_original_short_name": False,
            }, 3600, True),
            load_mapping({
                **base, "mapping_label": "alias_only",
                "original_file_pattern": r".*\\QUEUER~1$",
            }, 3600, True),
        ]
        result = unpack_dfir_orc(str(main), None, None, mappings, str(work / "output"))

        self.assertEqual(result.errors, [])
        self.assertCountEqual(
            [
                (entry.mapping.mapping_label, entry.original_file.rsplit("\\", 1)[-1])
                for entry in result.valid_mapping
            ],
            [
                ("default", "QueueReporting"), ("default", "REPORT~1"), ("default", "Reporting"),
                ("all_names", "QUEUER~1"), ("all_names", "QueueReporting"),
                ("all_names", "REPORT~1"), ("all_names", "Reporting"),
                ("alias_only", "QUEUER~1"),
            ],
        )

    def test_original_routing_preserves_short_names_with_unproven_parent_identity(self):
        work = Path(self.temp_folder)
        main = work / "collection.7z"
        prefix = r"\Windows\System32\Tasks"
        pairs = [
            ("different-frns", "FolderA", "FolderB", "1A", "2B", True),
            ("different-paths", "FolderA", "FolderB", "", "", True),
            ("conflicting-frns", "FolderA", "FolderA", "1A", "2B", True),
            ("same-frn", "FOLDER~1", "FolderA", "1A", "1a", False),
            ("same-parent-path", "FolderA", "foldera", "", "", False),
        ]
        index = io.StringIO()
        writer = csv.writer(index)
        writer.writerow([
            "SampleName", "FullName", "CreationDate", "LastModificationDate",
            "SnapshotID", "ParentFRN",
        ])
        expected = []
        with py7zr.SevenZipFile(main, "w") as archive:
            for name, short_dir, long_dir, short_frn, long_frn, keep_short in pairs:
                member = f"{name}.data"
                short = rf"{prefix}\{short_dir}\REPORT~1"
                long = rf"{prefix}\{long_dir}\Reporting"
                writer.writerow([member, short, "", "", "live", short_frn])
                writer.writerow([member, long, "", "", "live", long_frn])
                archive.writestr(b"<Task/>", member)
                expected.append((member, long))
                if keep_short:
                    expected.append((member, short))
            archive.writestr(index.getvalue().encode(), "GetThis.csv")

        mapping = load_mapping({
            "original_file_pattern": r".*\\Tasks\\.+$",
            "plugin_file": "unused.xml",
            "mapping_label": "scheduled_task_files",
            "output": ["raw_data"],
        }, 3600, True)
        result = unpack_dfir_orc(str(main), None, None, [mapping], str(work / "output"))

        self.assertEqual(result.errors, [])
        self.assertCountEqual(
            [(entry.archive_file, entry.original_file) for entry in result.valid_mapping],
            expected,
        )

    def test_nested_archive_matching_reuses_getthis_member_listing(self):
        work = Path(self.temp_folder)
        inner = work / "inner.7z"
        main = work / "main.7z"
        with py7zr.SevenZipFile(inner, "w") as archive:
            archive.writestr(b"sample", "sample.data")
        with py7zr.SevenZipFile(main, "w") as archive:
            archive.write(inner, inner.name)
        mapping = [Mapping(r".*\.data$", None, "unused.xml", "sample", True, False, 10, {}, [])]
        for inventory in (False, True):
            with self.subTest(inventory=inventory), patch(
                "ogre.orc_unpacker.py7zr.SevenZipFile", wraps=py7zr.SevenZipFile,
            ) as opened:
                result = unpack_dfir_orc(
                    str(main), None, None, mapping, str(work / "output"),
                    registry_replay=inventory,
                )
                self.assertEqual(result.errors, [])
                (matched,) = result.valid_mapping
                self.assertEqual(Path(matched.file).read_bytes(), b"sample")
                self.assertEqual(
                    [Path(call.args[0]).name for call in opened.call_args_list].count(inner.name), 1,
                )

    def test_nested_archive_changed_after_getthis_is_listed_again(self):
        work = Path(self.temp_folder)
        inner = work / "inner.7z"
        main = work / "main.7z"
        changed = work / "changed.7z"
        with py7zr.SevenZipFile(inner, "w") as archive:
            archive.writestr(
                b"SampleName,FullName,CreationDate,LastModificationDate,SnapshotID\r\n"
                b"sample.data,C:\\sample.txt,,,\r\n", "GetThis.csv",
            )
            archive.writestr(b"before", "sample.data")
        with py7zr.SevenZipFile(main, "w") as archive:
            archive.write(inner, inner.name)
        with py7zr.SevenZipFile(changed, "w") as archive:
            archive.writestr(b"after", "sample.data")
            archive.writestr(b"new", "added.data")

        def replace_after_index(csv_path, archive_path, *args, **kwargs):
            rows = read_getthis_mappings(csv_path, archive_path, *args, **kwargs)
            changed.replace(archive_path)
            return rows

        mapping = [Mapping(r".*\.data$", None, "unused.xml", "sample", True, False, 10, {}, [])]
        with patch("ogre.orc_unpacker.read_getthis_mappings", side_effect=replace_after_index):
            result = unpack_dfir_orc(
                str(main), None, None, mapping, str(work / "output"), registry_replay=True,
            )
        self.assertEqual(result.errors, [])
        matched = {entry.archive_file: entry for entry in result.valid_mapping}
        self.assertEqual(Path(matched["added.data"].file).read_bytes(), b"new")
        self.assertEqual(Path(matched["sample.data"].file).read_bytes(), b"after")
        self.assertEqual(matched["sample.data"].registry_evidence.provenance_error, "input_changed")

    def test_root_getthis_routes_original_names_and_attaches_provenance(self):
        work = Path(self.temp_folder)
        main = work / "main.7z"
        original = r"C:\Windows\example.txt"
        index = work / "GetThis.csv"
        index.write_text(
            "SampleName,FullName,CreationDate,LastModificationDate,SnapshotID\r\n"
            f"sample.data,{original},,,\r\n"
        )
        sample = work / "sample.data"
        sample.write_bytes(b"sample")
        with py7zr.SevenZipFile(main, "w", password="root") as archive:
            archive.write(index, "collected/GetThis.csv")
            archive.write(sample, "collected/sample.data")
        mapping = [
            load_mapping(
                {key: pattern, "plugin_file": "unused.xml",
                 "mapping_label": key, "output": ["raw_data"]},
                3600, True,
            )
            for key, pattern in (
                ("original_file_pattern", r".*\.txt$"),
                ("archive_file_pattern", r"collected/sample\.data$"),
            )
        ]
        result = unpack_dfir_orc(
            str(main), "root", None, mapping, str(work / "output")
        )
        self.assertEqual(result.errors, [])
        self.assertCountEqual(
            [entry.mapping.mapping_label for entry in result.valid_mapping],
            ["original_file_pattern", "archive_file_pattern"],
        )
        for entry in result.valid_mapping:
            self.assertEqual(entry.original_file, original)
            self.assertEqual(entry.archive_name, "")
            self.assertEqual(entry.relative_path, "collected")
            self.assertEqual(Path(entry.file).read_bytes(), b"sample")

    def test_shipped_profiles_route_legacy_setupapi_with_empty_getthis_index(self):
        work = Path(self.temp_folder)
        inner = work / "GetThis_Additional.7z"
        main = work / "collection.7z"
        member = (
            "divers/2480F63E80F615D0_100000000001C_1000000000E05_3_setupapi.log_"
            "{00000000-0000-0000-0000-000000000000}.data"
        )
        contents = b"[2008/02/03 14:15:16 120.7 Driver Install]\r\n"
        with py7zr.SevenZipFile(inner, "w") as archive:
            archive.writestr(b"\xef\xbb\xbf", "GetThis.csv")
            archive.writestr(contents, member)
            archive.writestr(b"other SetupAPI log", "divers/setupapi.app.log")
        with py7zr.SevenZipFile(main, "w") as archive:
            archive.write(inner, inner.name)

        configuration = Path(__file__).resolve().parents[1] / "configuration"
        for profile in ("ogre.yaml", "ogre_docker.yaml", "ogre_timeline.yaml", "ogre_timeline_docker.yaml"):
            with self.subTest(profile=profile):
                document = yaml.safe_load((configuration / profile).read_text())
                mappings = [
                    load_mapping(rule, 3600, True)
                    for rule in document["mapping"]
                    if rule["mapping_label"] == "setupapi_installation"
                ]
                result = unpack_dfir_orc(str(main), None, None, mappings, str(work / profile))
                if "timeline" in profile:
                    expected_outputs = ["setupapi_timeline"]
                    self.assertTrue(document["output"]["setupapi_timeline"]["timeline_include_undated"])
                else:
                    expected_outputs = ["timeline", "raw_data"]
                self.assertEqual(len(mappings), 2)
                for mapping in mappings:
                    self.assertCountEqual(mapping.output, expected_outputs)
                (matched,) = result.valid_mapping
                self.assertEqual(matched.archive_file, member)
                self.assertIsNone(matched.original_file)
                self.assertEqual(Path(matched.file).read_bytes(), contents)

    def test_browser_session_routes_select_distinct_sources_from_history(self):
        samples = {
            "chrome_session.data": (
                r"C:\Users\alice\AppData\Local\Google\Chrome\User Data\Default\Current Session",
                "browser_session",
                "chrome_session.xml",
            ),
            "edge_tabs.data": (
                r"C:\Users\alice\AppData\Local\Microsoft\Edge\User Data\Default\Last Tabs",
                "browser_session",
                "chrome_session.xml",
            ),
            "firefox_backup.data": (
                r"C:\Users\alice\AppData\Roaming\Mozilla\Firefox\Profiles\p\sessionstore-backups\recovery.baklz4",
                "browser_session",
                "firefox_session.xml",
            ),
            "firefox_upgrade.data": (
                r"C:\Users\alice\AppData\Roaming\Mozilla\Firefox\Profiles\p\sessionstore-backups\upgrade.jsonlz4-20260101",
                "browser_session",
                "firefox_session.xml",
            ),
            "chrome_manifest.data": (
                r"C:\Users\alice\AppData\Local\Google\Chrome\User Data\Default\Extensions\abcdefghijklmnopabcdefghijklmnop\1\manifest.json",
                "chrome_extension",
                "chrome_extension.xml",
            ),
            "chrome_history.data": (
                r"C:\Users\alice\AppData\Local\Google\Chrome\User Data\Default\History",
                "browser_history",
                "chrome_history.xml",
            ),
            "firefox_history.data": (
                r"C:\Users\alice\AppData\Roaming\Mozilla\Firefox\Profiles\p\places.sqlite",
                "browser_history",
                "firefox_history.xml",
            ),
            "firefox_bookmarks.data": (
                r"C:\Users\alice\AppData\Roaming\Mozilla\Firefox\Profiles\p\bookmarkbackups\bookmarks.jsonlz4",
                None,
                None,
            ),
        }
        work = Path(self.temp_folder).resolve()
        inner = work / "GetBrowsers_Artefacts.7z"
        main = work / "collection.7z"
        index = work / "GetThis.csv"
        with index.open("w", newline="", encoding="utf-8") as stream:
            writer = csv.writer(stream)
            writer.writerow(
                ["SampleName", "FullName", "CreationDate", "LastModificationDate", "SnapshotID"]
            )
            for name, (path, _, _) in samples.items():
                writer.writerow([name, path, "", "", ""])
        with py7zr.SevenZipFile(inner, "w") as archive:
            archive.write(index, index.name)
            for name in samples:
                archive.writestr(b"sample", name)
        with py7zr.SevenZipFile(main, "w") as archive:
            archive.write(inner, inner.name)

        configuration = Path(__file__).resolve().parents[1] / "configuration"
        for profile in (
            "ogre.yaml", "ogre_docker.yaml", "ogre_timeline.yaml", "ogre_timeline_docker.yaml"
        ):
            with self.subTest(profile=profile):
                document = yaml.safe_load((configuration / profile).read_text())
                mappings = [
                    load_mapping(rule, 3600, True)
                    for rule in document["mapping"]
                    if rule["mapping_label"] in {"browser_session", "browser_history", "chrome_extension"}
                ]
                result = unpack_dfir_orc(str(main), None, None, mappings, str(work / profile))
                self.assertEqual(result.errors, [])
                self.assertCountEqual(
                    [
                        (
                            entry.archive_file, entry.mapping.mapping_label,
                            Path(entry.mapping.plugin_file).name,
                        )
                        for entry in result.valid_mapping
                    ],
                    [
                        (name, label, plugin)
                        for name, (_, label, plugin) in samples.items()
                        if label and not ("timeline" in profile and label == "chrome_extension")
                    ],
                )

    def test_bits_routes_primary_stores_with_and_without_index_rows(self):
        work = Path(self.temp_folder).resolve()
        inner = work / "GetThis_Additional.7z"
        main = work / "collection.7z"
        legacy = (
            "BITS_QMGR/2480F63E80F615D0_100000000001C_1000000000E05_3_qmgr1.dat_"
            "{00000000-0000-0000-0000-000000000000}.data"
        )
        modern = "sample.data"
        directory = r"C:\ProgramData\Microsoft\Network\Downloader"
        index = work / "GetThis.csv"
        with index.open("w", newline="", encoding="utf-8") as stream:
            writer = csv.writer(stream)
            writer.writerow(
                ["SampleName", "FullName", "CreationDate", "LastModificationDate", "SnapshotID"]
            )
            for name, original in ((modern, "qmgr.db"), ("journal.data", "edb.log")):
                writer.writerow([name, directory + "\\" + original, "", "", ""])
        with py7zr.SevenZipFile(inner, "w") as archive:
            archive.write(index, index.name)
            for name in (legacy, modern, "journal.data"):
                archive.writestr(b"sample", name)
        with py7zr.SevenZipFile(main, "w") as archive:
            archive.write(inner, inner.name)

        configuration = Path(__file__).resolve().parents[1] / "configuration"
        for profile in ("ogre.yaml", "ogre_docker.yaml"):
            with self.subTest(profile=profile):
                document = yaml.safe_load((configuration / profile).read_text())
                mappings = [
                    load_mapping(rule, 3600, True)
                    for rule in document["mapping"]
                    if rule["mapping_label"] == "bits_queue"
                ]
                result = unpack_dfir_orc(str(main), None, None, mappings, str(work / profile))
                self.assertEqual(result.errors, [])
                self.assertCountEqual(
                    [(entry.archive_file, entry.original_file) for entry in result.valid_mapping],
                    [(legacy, None), (modern, directory + r"\qmgr.db")],
                )

    def test_wmi_and_ual_companions_are_routed_only_from_expected_locations(self):
        work = Path(self.temp_folder).resolve()
        inner = work / "GetThis_Additional.7z"
        main = work / "collection.7z"
        wmi = [
            f"WMI_Filters/2480F63E80F615D0_100000000001C_1000000000E05_3_{name}_"
            "{00000000-0000-0000-0000-000000000000}.data"
            for name in ("OBJECTS.DATA", "INDEX.BTR", "MAPPING3.MAP")
        ]
        ual = {
            "current.data": r"C:\Windows\System32\LogFiles\SUM\Current.mdb",
            "identity.data": r"C:\Windows\System32\LogFiles\SUM\SystemIdentity.mdb",
        }
        index = work / "GetThis.csv"
        with index.open("w", newline="", encoding="utf-8") as stream:
            writer = csv.writer(stream)
            writer.writerow(
                ["SampleName", "FullName", "CreationDate", "LastModificationDate", "SnapshotID"]
            )
            for name, original in ual.items():
                writer.writerow([name, original, "", "", ""])
            writer.writerow(["other.data", r"C:\Other\SUM\Current.mdb", "", "", ""])
        with py7zr.SevenZipFile(inner, "w") as archive:
            archive.write(index, index.name)
            for name in (*wmi, *ual, "other.data", "Unrelated/OBJECTS.DATA"):
                archive.writestr(b"sample", name)
        with py7zr.SevenZipFile(main, "w") as archive:
            archive.write(inner, inner.name)

        configuration = Path(__file__).resolve().parents[1] / "configuration"
        for profile in ("ogre.yaml", "ogre_docker.yaml"):
            with self.subTest(profile=profile):
                document = yaml.safe_load((configuration / profile).read_text())
                mappings = [
                    load_mapping(rule, 3600, True)
                    for rule in document["mapping"]
                    if rule["mapping_label"] in {"wmi_repository", "ual"}
                ]
                result = unpack_dfir_orc(str(main), None, None, mappings, str(work / profile))
                self.assertEqual(result.errors, [])
                self.assertCountEqual(
                    [(entry.archive_file, entry.mapping.mapping_label) for entry in result.valid_mapping],
                    [(name, "wmi_repository") for name in wmi]
                    + [(name, "ual") for name in ual],
                )

    def test_json_archive_definition_requires_unencrypted_archives(self):
        archive_definition = """{
            "id": "{9219B312-D3E5-4CD7-A87E-B21350B01B4B}",
            "hostname": "SampleOrc",
            "timestamp": "20250904_221144",
            "unencrypted_data_files": []
        }"""

        with self.assertRaises(Exception) as context:
            load_archive_metadata(archive_definition)

        self.assertIn(
            "No unencrypted archives defined in the json archive definition",
            str(context.exception),
        )

    def test_json_archive_definition_requires_id(self):
        archive_definition = """{
            "hostname": "SampleOrc",
            "timestamp": "20250904_221144",
            "unencrypted_data_files": ["test/data/archive/SampleOrc.7z"]
        }"""

        with self.assertRaises(Exception) as context:
            load_archive_metadata(archive_definition)

        self.assertIn(
            "The orc id is not defined in the json archive definition",
            str(context.exception),
        )

    def test_outcome_file_requires_dfir_orc_root_node(self):
        outcome_file = os.path.join(self.temp_folder, "bad_outcome.json")
        with open(outcome_file, "w") as file:
            file.write("{}")

        with self.assertRaises(Exception) as context:
            load_archive_metadata(outcome_file)

        self.assertIn("'dfir-orc' root node not found", str(context.exception))


class TestRelativePathProvenance(TempFolderTestCase):
    def test_oversized_unicode_root_member_is_renamed_and_keeps_its_provenance(self):
        root = Path(self.temp_folder)
        main = root / "main.7z"
        sample = root / "sample"
        sample.write_bytes(b"event")
        oversized = "é" * 128 + ".evtx"
        with py7zr.SevenZipFile(main, "w") as archive:
            archive.write(sample, oversized)
            sample = root / "sibling"
            sample.write_bytes(b"sibling")
            archive.write(sample, "normal.evtx")
        mapping = Mapping(r".*\.evtx$", None, "unused.xml", "events", True, False, 10, {}, [])

        result = unpack_dfir_orc(str(main), None, None, [mapping], self.temp_folder)

        self.assertEqual(result.errors, [])
        paths = {entry.archive_file: Path(entry.file) for entry in result.valid_mapping}
        self.assertEqual(paths[oversized].read_bytes(), b"event")
        self.assertRegex(paths[oversized].name, r"^[0-9a-f]{64}$")
        self.assertEqual(paths["normal.evtx"].name, "normal.evtx")
        self.assertEqual(paths["normal.evtx"].read_bytes(), b"sibling")

    def test_archive_pattern_keeps_root_and_nested_copies_with_their_own_metadata(self):
        work = Path(self.temp_folder)
        main, inner = work / "main.7z", work / "inner.7z"
        member = "logs/sample.evtx"
        header = "SampleName,FullName,CreationDate,LastModificationDate,SnapshotID\r\n"
        for path in (inner, main):
            sample = work / "sample.evtx"
            sample.write_bytes(path.stem.encode())
            index = work / "GetThis.csv"
            index.write_text(header + f"{member},C:\\{path.stem}.evtx,,,\r\n")
            with py7zr.SevenZipFile(path, "w") as archive:
                archive.write(sample, member)
                archive.write(index, index.name)
                if path == main:
                    archive.write(inner, "collection/inner.7z")

        mapping = Mapping(r".*\.evtx$", None, "unused.xml", "events", True, False, 10, {}, [])
        result = unpack_dfir_orc(str(main), None, None, [mapping], self.temp_folder)

        self.assertEqual(result.errors, [])
        self.assertCountEqual(
            [
                (entry.archive_file, entry.relative_path, entry.original_file, Path(entry.file).read_bytes())
                for entry in result.valid_mapping
            ],
            [
                (member, "logs", r"C:\main.evtx", b"main"),
                (member, "collection/inner/logs", r"C:\inner.evtx", b"inner"),
            ],
        )

    def test_logical_parent_uses_member_and_nested_archive_paths(self):
        from ogre.orc_mapping import source_relative_parent

        self.assertEqual(source_relative_parent("a.evtx"), "")
        self.assertEqual(source_relative_parent("logs/a.evtx"), "logs")
        self.assertEqual(
            source_relative_parent("logs/a.evtx", "collection/inner.7z"),
            "collection/inner/logs",
        )

    def test_nested_archive_and_original_mappings_retain_logical_parent_after_rename(self):
        inner_archive = os.path.join(self.temp_folder, "inner.7z")
        main_archive = os.path.join(self.temp_folder, "main.7z")
        long_name = "a" * 241 + ".evtx"
        member = f"logs/{long_name}"
        csv_buffer = io.StringIO()
        writer = csv.writer(csv_buffer)
        writer.writerow(
            ["SampleName", "FullName", "CreationDate", "LastModificationDate", "SnapshotID"]
        )
        writer.writerow([member, r"C:\Windows\test.evtx", "", "", ""])
        source_member = Path(self.temp_folder) / "sample.evtx"
        source_member.write_bytes(b"event")
        source_csv = Path(self.temp_folder) / "source_GetThis.csv"
        source_csv.write_text(csv_buffer.getvalue())
        with py7zr.SevenZipFile(inner_archive, "w") as archive7z:
            archive7z.write(source_member, member)
            archive7z.write(source_csv, "GetThis.csv")
        with py7zr.SevenZipFile(main_archive, "w") as archive7z:
            archive7z.write(inner_archive, "collection/inner.7z")
            archive7z.write(source_member, member)

        mappings = [
            Mapping(r".*\.evtx$", None, "unused.xml", "archive", True, False, 10, {}, []),
            Mapping(None, r".*test\.evtx$", "unused.xml", "original", True, False, 10, {}, []),
        ]
        result = unpack_dfir_orc(main_archive, None, None, mappings, self.temp_folder)

        self.assertEqual(result.errors, [])
        self.assertEqual(len(result.valid_mapping), 3)
        self.assertEqual(
            {mapping.relative_path for mapping in result.valid_mapping},
            {"logs", "collection/inner/logs"},
        )
        self.assertEqual(
            {mapping.mapping.mapping_label for mapping in result.valid_mapping},
            {"archive", "original"},
        )
        self.assertTrue(all(Path(mapping.file).name != long_name for mapping in result.valid_mapping))
