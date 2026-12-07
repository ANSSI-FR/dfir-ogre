import csv
import hashlib
import json
from dataclasses import replace
from pathlib import Path
from unittest import skipUnless
from unittest.mock import patch

import dfir_ogre_common
import py7zr

from ogre.configuration import Mapping
from ogre.folder_input import scan_folder
from ogre.orc_unpacker import extract_7z_files, unpack_dfir_orc
from ogre.registry_replay import (
    RegistryEvidence,
    find_registry_logs,
    plugin_registry_evidence,
    prepare_registry_hive,
)
from ogre.sevenzip_rename_factory import rename_file

from .hardening_helpers import TempFolderTestCase, registry_dirt_fixture


def _index(path, rows):
    with path.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow([
            "SampleName", "FullName", "CreationDate", "LastModificationDate",
            "SnapshotID", "VolumeID", "ParentFRN", "AttrType", "AttrName",
        ])
        writer.writerows(rows)


def _mapping(name=r".*\\SYSTEM$"):
    return Mapping(None, name, "unused.xml", "hive", True, False, 10, {}, [])


def _probe(header, size):
    return json.dumps({"status": "dirty", "primary_sequences": [2, 1], "reason": None})


def _recover(primary, logs):
    if not logs:
        return None, json.dumps({"status": "unrecovered", "reason": "no_logs", "logs": []})
    return b"recovered", json.dumps({
        "status": "recovered", "reason": None, "entries_applied": 1,
        "logs": [{"slot": "log1", "format": "hvle", "disposition": "applied"}],
    })


class TestRegistryReplayPreparation(TempFolderTestCase):
    def setUp(self):
        super().setUp()
        self.root = Path(self.temp_folder).resolve()
        probe = patch(
            "dfir_ogre_common.probe_registry_hive", side_effect=_probe, create=True,
        )
        engine = patch(
            "dfir_ogre_common.recover_registry_hive", side_effect=_recover, create=True,
        )
        self.addCleanup(probe.stop)
        self.addCleanup(engine.stop)
        self.probe = probe.start()
        self.engine = engine.start()
        self.hive = self.root / "SYSTEM"
        self.log = self.root / "SYSTEM.LOG1"
        self.hive.write_bytes(b"regf primary")
        self.log.write_bytes(b"regf companion")
        self.primary, self.selection = plugin_registry_evidence(self.hive)

    def test_hashes_actual_bytes_and_publishes_same_basename(self):
        result = prepare_registry_hive(self.primary, self.selection, self.root / "work")

        self.assertEqual(result.effective_path.name, self.hive.name)
        self.assertEqual(result.effective_path.read_bytes(), b"recovered")
        self.assertEqual(self.hive.read_bytes(), b"regf primary")
        self.assertEqual(result.report["primary"]["sha256"], hashlib.sha256(self.hive.read_bytes()).hexdigest())
        self.assertEqual(result.report["logs"][0]["sha256"], hashlib.sha256(self.log.read_bytes()).hexdigest())
        self.assertEqual(result.report["effective_sha256"], hashlib.sha256(b"recovered").hexdigest())
        self.engine.assert_called_once_with(b"regf primary", [("log1", b"regf companion")])

    def test_clean_hive_keeps_original_and_skips_selection_and_engine(self):
        self.probe.side_effect = None
        self.probe.return_value = json.dumps({"status": "clean", "primary_sequences": [2, 2]})
        with patch("ogre.registry_replay.find_registry_logs") as select:
            result = prepare_registry_hive(self.primary, self.selection, self.root / "work")

        self.assertEqual(result.effective_path, self.hive)
        self.assertEqual(result.report["status"], "clean")
        self.assertEqual(result.report["engine_ms"], 0)
        self.assertEqual(result.report["effective_sha256"], hashlib.sha256(self.hive.read_bytes()).hexdigest())
        self.assertFalse((self.root / "work").exists())
        select.assert_not_called()
        self.engine.assert_not_called()

    def test_dirty_hive_without_usable_logs_hashes_original_without_engine_call(self):
        self.log.unlink()
        result = prepare_registry_hive(self.primary, self.selection, self.root / "work")

        self.assertEqual(result.effective_path, self.hive)
        self.assertEqual(result.report["reason"], "no_logs")
        self.assertEqual(result.report["engine_ms"], 0)
        self.assertEqual(result.report["effective_sha256"], hashlib.sha256(self.hive.read_bytes()).hexdigest())
        self.engine.assert_not_called()

    def test_file_replaced_during_read_leaves_no_copy(self):
        def change_path(header, size):
            moved = self.root / "old"
            self.hive.rename(moved)
            self.hive.write_bytes(moved.read_bytes())
            return _probe(header, size)

        self.probe.side_effect = change_path
        result = prepare_registry_hive(self.primary, self.selection, self.root / "work")

        self.assertEqual(result.effective_path, self.hive)
        self.assertEqual(result.report["reason"], "input_changed")
        self.assertFalse((self.root / "work").exists())
        self.engine.assert_not_called()

    def test_failed_publication_removes_provisional_copy(self):
        work = self.root / "work"
        with patch("ogre.registry_replay.os.replace", side_effect=OSError("failed")):
            result = prepare_registry_hive(self.primary, self.selection, work)

        self.assertEqual(result.effective_path, self.hive)
        self.assertEqual(result.report["status"], "unrecovered")
        self.assertEqual(result.report["reason"], "io_error")
        self.assertEqual(list(work.iterdir()), [])
        self.assertEqual(self.hive.read_bytes(), b"regf primary")

    def test_log_over_read_limit_does_not_invoke_engine(self):
        with patch("dfir_ogre_common.REGISTRY_REPLAY_MAX_LOG_BYTES", 4, create=True):
            result = prepare_registry_hive(self.primary, self.selection, self.root / "work")

        self.assertEqual(result.report["reason"], "limit_exceeded")
        self.assertEqual(result.report["logs"][0]["reason"], "limit_exceeded")
        self.assertIsNone(result.report["logs"][0]["sha256"])
        self.engine.assert_not_called()


class TestRegistryEvidence(TempFolderTestCase):
    def test_getthis_requires_same_capture_volume_parent_and_stream(self):
        root = Path(self.temp_folder).resolve()
        primary = RegistryEvidence(root / "hive", "orc", "/outer.7z", "Default.7z",
                                   "a/GetThis.csv", "a/hive", r"C:\Windows\config\SYSTEM",
                                   "v1", "00000000-0000-0000-0000-000000000000", "frn", "$DATA", "")
        log = replace(primary, path=root / "log", container_member="Additional.7z",
                      index_member="b/GetThis.csv", member_path="b/log",
                      original_path=r"c:\windows\CONFIG\System.LOG1")
        self.assertEqual(find_registry_logs(primary, [log, log]).logs, {"log1": log})
        adverse_cases = (
            {"source_id": "/other.7z"}, {"volume_id": "v2"}, {"snapshot_id": "4"},
            {"snapshot_id": ""}, {"parent_frn": "other"}, {"attribute_name": "named"},
            {"original_path": r"C:\RegBack\System.LOG1"},
            {"original_path": r"C:\Windows\config\System.LOG1:alternate"},
        )
        for change in adverse_cases:
            with self.subTest(change=change):
                result = find_registry_logs(primary, [replace(log, **change)])
                self.assertEqual(result.logs, {})
        duplicate = replace(log, member_path="b/another-log")
        result = find_registry_logs(primary, [log, duplicate])
        self.assertEqual(result.logs, {})
        self.assertEqual(result.reason, "ambiguous")

    def test_encoded_log_from_another_snapshot_cannot_replay_live_hive(self):
        live = "00000000-0000-0000-0000-000000000000"
        shadow = "ad540165-003b-42f3-908e-a730fb88ef42"
        hive = RegistryEvidence(Path("system"), "orc", "host", "GetThis.7z",
                                "GetThis.csv", "SYSTEM", r"C:\config\SYSTEM", "ab", live)
        log = replace(hive, member_path=f"ab_1_2_3_SYSTEM.LOG1_{{{shadow}}}.data",
                      original_path=r"C:\config\SYSTEM.LOG1")
        result = find_registry_logs(hive, [log])
        self.assertEqual(result.logs, {})
        self.assertEqual(result.reason, "incomplete_provenance")

    def test_folder_inventory_skips_exclusions_links_and_other_physical_parents(self):
        root = Path(self.temp_folder).resolve()
        for directory in ("config", "CONFIG", "output"):
            (root / directory).mkdir()
        (root / "config" / "SYSTEM").write_bytes(b"regf")
        (root / "CONFIG" / "SYSTEM.LOG1").write_bytes(b"unrelated")
        (root / "output" / "SYSTEM.LOG1").write_bytes(b"excluded")
        log = root / "config" / "SYSTEM.LOG1"
        log.symlink_to(root / "CONFIG" / "SYSTEM.LOG1")
        mapping = Mapping(r"^config/SYSTEM$", None, "unused.xml", "hive", False, False, 10, {}, [])
        scans = scan_folder(root, [mapping], [root / "output"], registry_replay=True)
        selected = scans.registry_evidence.select(scans.valid_mapping[0].registry_evidence)
        self.assertEqual(selected.logs, {})

        log.unlink()
        log.write_bytes(b"valid")
        scans = scan_folder(root, [mapping], [root / "output"], registry_replay=True)
        selected = scans.registry_evidence.select(scans.valid_mapping[0].registry_evidence)
        self.assertEqual(selected.logs["log1"].path, log)
        self.assertEqual(len(scans.valid_mapping), 1)

        (root / "config" / "GetThis.csv").write_text("invalid index\n")
        scans = scan_folder(root, [mapping], [root / "output"], registry_replay=True)
        selected = scans.registry_evidence.select(scans.valid_mapping[0].registry_evidence)
        self.assertEqual(selected.logs, {})
        self.assertEqual(selected.reason, "incomplete_provenance")

        (root / "config" / "GetThis.csv").rename(root / "outside.csv")
        (root / "config" / "GetThis.csv").symlink_to(root / "outside.csv")
        scans = scan_folder(root, [mapping], [root / "output"], registry_replay=True)
        selected = scans.registry_evidence.select(scans.valid_mapping[0].registry_evidence)
        self.assertEqual(selected.logs, {})
        self.assertEqual(selected.reason, "incomplete_provenance")

    def test_getthis_folder_uses_full_hive_names_and_different_snapshot_ids(self):
        root = Path(self.temp_folder).resolve()
        rows = []
        for index, hive in enumerate((r"C:\Users\Alice\NTUSER.DAT", r"C:\Users\Alice\UsrClass.dat")):
            for suffix, snapshot in (("primary", "0"), ("other", "4"), ("companion", "0")):
                sample = f"{index}-{suffix}.data"
                (root / sample).write_bytes(b"regf evidence")
                logical = hive if suffix == "primary" else hive + ".LOG2"
                rows.append([sample, logical, "", "", snapshot, "v1", "parent", "$DATA", ""])
        _index(root / "GetThis.csv", rows)

        result = scan_folder(root, [_mapping(r".*\\(?:NTUSER|UsrClass)\.DAT$")], [], registry_replay=True)
        self.assertEqual(result.errors, [])
        self.assertEqual(len(result.valid_mapping), 2)
        for mapping in result.valid_mapping:
            selected = result.registry_evidence.select(mapping.registry_evidence)
            expected = mapping.archive_file.replace("-primary", "-companion")
            self.assertEqual(selected.logs["log2"].member_path, expected)
            self.assertEqual(selected.logs["log2"].snapshot_id, "0")

        _index(root / "GetThis.csv", [row for row in rows if "-companion" not in row[0]])
        result = scan_folder(root, [_mapping(r".*\\(?:NTUSER|UsrClass)\.DAT$")], [], registry_replay=True)
        for mapping in result.valid_mapping:
            selected = result.registry_evidence.select(mapping.registry_evidence)
            self.assertEqual(selected.reason, "incomplete_provenance")
            self.assertEqual(selected.rejected[0][0].snapshot_id, "4")

    def test_conflicting_primary_rows_cannot_be_hidden_by_preferred_mapping(self):
        root = Path(self.temp_folder).resolve()
        for sample in ("primary.data", "companion.data"):
            (root / sample).write_bytes(b"regf evidence")
        _index(root / "GetThis.csv", [
            ["primary.data", r"C:\Users\Alice\NTUSER.DAT", "", "", "0", "V1", "P1", "$DATA", ""],
            ["primary.data", r"C:\Users\Alice\NTUSER~1.DAT", "", "", "4", "V2", "P1", "$DATA", ""],
            ["companion.data", r"C:\Users\Alice\NTUSER.DAT.LOG1", "", "", "0", "V1", "P1", "$DATA", ""],
        ])
        result = scan_folder(root, [_mapping(r".*\\NTUSER\.DAT$")], [], registry_replay=True)
        mapping, = result.valid_mapping
        selected = result.registry_evidence.select(mapping.registry_evidence)
        self.assertEqual(selected.logs, {})
        self.assertEqual(selected.reason, "ambiguous")

    def test_orc_logs_use_full_member_provenance_and_extract_only_on_demand(self):
        root = Path(self.temp_folder).resolve()
        outer = root / "capture.7z"
        sample = root / "sample"
        csv_file = root / "index"
        with py7zr.SevenZipFile(outer, "w") as archive:
            for label, logical, data in (
                ("Default", r"C:\Windows\config\SYSTEM", b"regf primary"),
                ("Additional", r"C:\Windows\config\SYSTEM.LOG1", b"regf companion"),
            ):
                sample.write_bytes(data)
                _index(csv_file, [["renamed.data", logical, "", "", "0", "V1", "P1", "$DATA", ""]])
                inner = root / f"GetThis_{label}.7z"
                with py7zr.SevenZipFile(inner, "w") as collection:
                    collection.write(csv_file, "evidence/GetThis.csv")
                    collection.write(sample, "evidence/renamed.data")
                archive.write(inner, f"{label}/{inner.name}")

        result = unpack_dfir_orc(str(outer), None, None, [_mapping()], str(root / "work"), registry_replay=True)
        self.assertEqual(result.errors, [])
        primary, = result.valid_mapping
        self.assertEqual(primary.registry_evidence.container_member, "Default/GetThis_Default.7z")
        selection = result.registry_evidence.select(primary.registry_evidence)
        log = selection.logs["log1"]
        self.assertEqual(log.container_member, "Additional/GetThis_Additional.7z")
        self.assertEqual(log.index_member, "evidence/GetThis.csv")
        self.assertFalse(log.path.exists())
        with (
            patch("dfir_ogre_common.probe_registry_hive", side_effect=_probe, create=True),
            patch("dfir_ogre_common.recover_registry_hive", side_effect=_recover, create=True),
        ):
            replay = prepare_registry_hive(primary.registry_evidence, selection, root / "replay")
        self.assertEqual(replay.report["status"], "recovered")
        self.assertEqual(log.path.read_bytes(), b"regf companion")
        self.assertEqual(replay.report["logs"][0]["member_path"], "evidence/renamed.data")

    def test_same_basename_archives_keep_physical_members_in_separate_sources(self):
        root = Path(self.temp_folder).resolve()
        primary = root / "primary"
        primary.write_bytes(b"regf primary")
        nested = root / "nested.7z"
        with py7zr.SevenZipFile(nested, "w") as archive:
            archive.write(primary, "config/SYSTEM.LOG1")
        result = []
        for location in ("one", "two"):
            source = root / location / "capture.7z"
            source.parent.mkdir()
            with py7zr.SevenZipFile(source, "w") as archive:
                archive.write(primary, "config/SYSTEM")
                if location == "one":
                    archive.write(primary, "config/SYSTEM.LOG1")
                archive.write(nested, f"{location}/nested.7z")
            mapping = Mapping(r"^config/SYSTEM$", None, "unused.xml", "hive", False, False, 10, {}, [])
            result.append(unpack_dfir_orc(str(source), None, None, [mapping], str(root / "work"), registry_replay=True))

        first, second = result
        first_primary = first.valid_mapping[0].registry_evidence
        second_primary = second.valid_mapping[0].registry_evidence
        self.assertNotEqual(first_primary.path, second_primary.path)
        self.assertNotEqual(first_primary.source_id, second_primary.source_id)
        self.assertIsNone(first.registry_evidence.select(first_primary).logs["log1"].container_member)
        self.assertEqual(second.registry_evidence.select(second_primary).logs, {})

    def test_selected_archive_logs_are_extracted_together_and_obey_declared_limits(self):
        root = Path(self.temp_folder).resolve()
        archive = root / "capture.7z"
        sample = root / "sample"
        sample.write_bytes(b"regf evidence")
        with py7zr.SevenZipFile(archive, "w") as collection:
            for label in ("SYSTEM", "SYSTEM.LOG1", "SYSTEM.LOG2"):
                collection.write(sample, label)
        mapping = Mapping(r"^SYSTEM$", None, "unused.xml", "hive", False, False, 10, {}, [])
        result = unpack_dfir_orc(str(archive), None, None, [mapping], str(root / "work"), registry_replay=True)
        primary = result.valid_mapping[0].registry_evidence
        selection = result.registry_evidence.select(primary)
        self.assertEqual(set(selection.logs), {"log1", "log2"})
        with (
            patch("ogre.orc_unpacker.extract_7z_files", wraps=extract_7z_files) as extract,
            patch("dfir_ogre_common.probe_registry_hive", side_effect=_probe, create=True),
            patch("dfir_ogre_common.recover_registry_hive", side_effect=_recover, create=True) as recover,
        ):
            with patch("dfir_ogre_common.REGISTRY_REPLAY_MAX_INPUT_BYTES", 2 * len(sample.read_bytes()), create=True):
                limited = prepare_registry_hive(primary, selection, root / "replay")
            self.assertEqual(limited.report["reason"], "limit_exceeded")
            self.assertFalse(any(log.path.exists() for log in selection.logs.values()))
            recover.assert_not_called()
            extract.assert_not_called()

            replay = prepare_registry_hive(primary, selection, root / "replay")
            self.assertEqual(replay.report["status"], "recovered")
            extract.assert_called_once()
            self.assertEqual({log.path.read_bytes() for log in selection.logs.values()}, {sample.read_bytes()})

    def test_archive_logs_with_unsafe_paths_links_and_rename_collisions_are_never_extracted(self):
        root = Path(self.temp_folder).resolve()
        outer = root / "capture.7z"
        index = root / "index"
        sample = root / "sample"
        sample.write_bytes(b"regf")
        link = root / "link"
        link.symlink_to(sample)
        long_member = "a" * 241 + ".data"
        _index(index, [
            ["SYSTEM", r"C:\Windows\config\SYSTEM", "", "", "0", "V1", "P1", "$DATA", ""],
            ["SYSTEM.LOG1", r"C:\Windows\config\SYSTEM.LOG1", "", "", "0", "V1", "P1", "$DATA", ""],
            [long_member, r"C:\Windows\config\SYSTEM.LOG2", "", "", "0", "V1", "P1", "$DATA", ""],
        ])
        with py7zr.SevenZipFile(outer, "w", dereference=False) as archive:
            archive.write(index, "GetThis.csv")
            archive.write(sample, "SYSTEM")
            archive.write(link, "SYSTEM.LOG1")
            archive.write(sample, long_member)
            archive.write(sample, rename_file(long_member))
            archive._writestr(b"regf", "../SYSTEM.LOG")
        mapping = Mapping(r"^SYSTEM$", None, "unused.xml", "hive", False, False, 10, {}, [])
        result = unpack_dfir_orc(str(outer), None, None, [mapping], str(root / "work"), registry_replay=True)
        self.assertEqual(len(result.valid_mapping), 1)
        primary = result.valid_mapping[0].registry_evidence
        selection = result.registry_evidence.select(primary)
        self.assertEqual(selection.logs, {})
        self.assertEqual(selection.reason, "ambiguous")
        self.assertEqual({candidate.member_path for candidate, _ in selection.rejected}, {"SYSTEM.LOG1", long_member})
        self.assertFalse(any(candidate.path.exists() for candidate, _ in selection.rejected))


@skipUnless(hasattr(dfir_ogre_common, "recover_registry_hive"), "Requires the registry-replay native extension")
class TestNativeRegistryReplay(TempFolderTestCase):
    def test_repeated_dirt_recovery_keeps_originals_and_proof_hashes(self):
        root = Path(self.temp_folder).resolve()
        hive = root / "SYSTEM"
        log = root / "SYSTEM.LOG1"
        original, companion = registry_dirt_fixture()
        hive.write_bytes(original)
        log.write_bytes(companion)
        evidence, select = plugin_registry_evidence(hive)

        first = prepare_registry_hive(evidence, select, root / "first")
        again = prepare_registry_hive(evidence, select, root / "second")
        self.assertEqual(first.report["status"], "recovered", first.report)
        self.assertEqual(first.report["primary_sequences"], [21, 20])
        self.assertEqual(first.report["recovered_sequences"], [21, 21])
        self.assertEqual(first.report["primary"]["sha256"], hashlib.sha256(original).hexdigest())
        self.assertEqual(first.report["logs"][0]["sha256"], hashlib.sha256(companion).hexdigest())
        current = first.effective_path.read_bytes()
        self.assertEqual(first.report["effective_sha256"], hashlib.sha256(current).hexdigest())
        self.assertEqual(current, again.effective_path.read_bytes())
        for result in (first, again):
            result.report.pop("preparation_ms")
            result.report.pop("engine_ms")
        self.assertEqual(first.report, again.report)
        self.assertEqual(hive.read_bytes(), original)
        self.assertEqual(log.read_bytes(), companion)

    def test_transaction_log_and_clfs_file_do_not_count_as_primary_hives(self):
        root = Path(self.temp_folder).resolve()
        _, companion = registry_dirt_fixture()
        for name, content in (("SYSTEM.LOG1", companion), ("registry.blf", b"CLFS")):
            with self.subTest(name=name):
                path = root / name
                path.write_bytes(content)
                evidence, _ = plugin_registry_evidence(path)
                with patch("ogre.registry_replay.find_registry_logs") as select:
                    self.assertIsNone(prepare_registry_hive(evidence, select, root / "replay"))
                select.assert_not_called()
        self.assertFalse((root / "replay").exists())
