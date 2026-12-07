import csv
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

import py7zr

from ogre.configuration import Mapping
from ogre.folder_input import scan_folder
from ogre.orc_unpacker import unpack_dfir_orc


LIVE = "00000000-0000-0000-0000-000000000000"
SHADOW = "A0000000-0000-0000-0000-000000000001"
PRIMARY_PATH = r"C:\Users\Alice\artifact"
SYSTEM_PATH = r"C:\Windows\System32\config\SYSTEM"
PRIMARY_MAPPING = Mapping(
    r".*artifact.*$", None, "parser", "artifact", False, False, 10, {}, []
)
SYSTEM_MAPPING = Mapping(
    None, r".*\\SYSTEM$", "parser", "system", False, False, 10, {}, []
)


def _member(volume, name, snapshot):
    return f"{volume}_1_2_3_{name}_{{{snapshot}}}.data"


def _index(rows):
    stream = StringIO()
    writer = csv.writer(stream)
    writer.writerow(
        [
            "SampleName",
            "FullName",
            "CreationDate",
            "LastModificationDate",
            "SnapshotID",
            "VolumeID",
            "AttrType",
            "AttrName",
        ]
    )
    for member, path, snapshot, volume, _ in rows:
        writer.writerow([member, path, "", "", snapshot, volume, "$DATA", ""])
    return stream.getvalue()


class TestSourceTimezoneEvidence(TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()

    def _write(self, relative, contents):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(contents)
        return path

    def _archive(self, name, rows):
        path = self.root / name
        with py7zr.SevenZipFile(path, "w") as archive:
            index_path = self._write(name + ".csv", _index(rows).encode())
            archive.write(index_path, "collection/GetThis.csv")
            for member, _, _, _, contents in rows:
                archive.writestr(contents, "collection/" + member)
        return path

    def test_orc_matches_across_subarchives_and_lazily_extracts_just_the_matching_hive(
        self,
    ):
        primary = _member("00A1", "artifact", SHADOW)
        system = _member("A1", "SYSTEM", SHADOW)
        live_system = _member("A1", "SYSTEM", LIVE)
        artifacts = self._archive(
            "artifacts.7z",
            [
                (primary, PRIMARY_PATH, "", "", b"artifact"),
            ],
        )
        hives = self._archive(
            "hives.7z",
            [
                (
                    system,
                    SYSTEM_PATH,
                    "{" + SHADOW.lower() + "}",
                    "0x00a1",
                    b"shadow hive",
                ),
                (live_system, SYSTEM_PATH, "{" + LIVE + "}", "A1", b"live hive"),
            ],
        )
        capture = self.root / "capture.7z"
        unindexed = _member("A1", "unindexed-artifact", SHADOW)
        with py7zr.SevenZipFile(capture, "w") as archive:
            archive.write(self._write("unindexed", b"unindexed artifact"), unindexed)
            archive.write(artifacts, "Artifacts/artifacts.7z")
            archive.write(hives, "Registry/hives.7z")

        result = unpack_dfir_orc(
            str(capture),
            None,
            None,
            [PRIMARY_MAPPING],
            str(self.root / "work"),
            source_timezone=True,
        )

        self.assertEqual(result.errors, [])
        self.assertIsNone(result.registry_evidence)
        self.assertIsNone(result.sqlite_wal_evidence)
        by_member = {item.archive_file: item for item in result.valid_mapping}
        artifact = by_member["collection/" + primary]
        hive = result.source_timezone_evidence.select(artifact.registry_evidence)
        self.assertEqual(hive.member_path, "collection/" + system)
        self.assertEqual(hive.container_member, "Registry/hives.7z")
        self.assertEqual(
            result.source_timezone_evidence.select(
                by_member[unindexed].registry_evidence
            ),
            hive,
        )
        self.assertFalse(hive.path.exists())
        hive.extract([hive])
        self.assertEqual(hive.path.read_bytes(), b"shadow hive")
        self.assertFalse(hive.path.with_name(live_system).exists())

        selected = unpack_dfir_orc(
            str(capture),
            None,
            None,
            [PRIMARY_MAPPING, SYSTEM_MAPPING],
            str(self.root / "work"),
            source_timezone=True,
        )
        artifact = next(
            item
            for item in selected.valid_mapping
            if item.archive_file.endswith(primary)
        )
        hive = selected.source_timezone_evidence.select(artifact.registry_evidence)
        mapped_hive = next(
            item
            for item in selected.valid_mapping
            if item.archive_file.endswith(system)
        )
        self.assertEqual(mapped_hive.volume_id, "0x00a1")
        self.assertEqual(hive.identity, mapped_hive.registry_evidence.identity)
        self.assertEqual(hive.path, mapped_hive.registry_evidence.path)
        self.assertIsNone(hive.extract)

    def test_getthis_requires_one_hive_with_matching_metadata(self):
        primary = _member("A1", "artifact", LIVE)
        system = _member("A1", "SYSTEM", LIVE)
        groups = {
            "same live snapshot": [("SYSTEM.data", SYSTEM_PATH, LIVE, "A1", b"hive")],
            "missing snapshot": [("SYSTEM.data", SYSTEM_PATH, "", "A1", b"hive")],
            "different snapshot": [(system, SYSTEM_PATH, LIVE, "A1", b"hive")],
            "conflicting snapshot": [(system, SYSTEM_PATH, SHADOW, "A1", b"hive")],
            "conflicting volume": [(system, SYSTEM_PATH, LIVE, "B2", b"hive")],
            "different volume": [
                (_member("B2", "SYSTEM", LIVE), SYSTEM_PATH, LIVE, "B2", b"hive"),
            ],
            "different drive": [
                (system, SYSTEM_PATH.replace("C:", "D:"), LIVE, "A1", b"hive")
            ],
            "noncanonical path": [(system, r"C:\backup\SYSTEM", LIVE, "A1", b"hive")],
            "missing original path": [(system, "", LIVE, "A1", b"hive")],
            "ambiguous": [
                (system, SYSTEM_PATH, LIVE, "A1", b"hive"),
                ("other.data", SYSTEM_PATH, LIVE, "A1", b"other hive"),
            ],
        }
        for scenario, hives in groups.items():
            with self.subTest(scenario=scenario):
                rows = [
                    (
                        _member("A1", "artifact", SHADOW)
                        if scenario == "different snapshot"
                        else primary,
                        PRIMARY_PATH,
                        "",
                        "",
                        b"artifact",
                    ),
                    *hives,
                ]
                files = self.root / "collection" / scenario
                files.mkdir(parents=True)
                (files / "GetThis.csv").write_text(_index(rows), encoding="utf-8")
                for member, _, _, _, contents in rows:
                    (files / member).write_bytes(contents)
                result = scan_folder(files, [PRIMARY_MAPPING], [], source_timezone=True)
                self.assertEqual(result.errors, [])
                (artifact,) = result.valid_mapping
                hive = result.source_timezone_evidence.select(
                    artifact.registry_evidence
                )
                if scenario == "same live snapshot":
                    self.assertEqual(hive.path, files / "SYSTEM.data")
                else:
                    self.assertIsNone(hive)

    def test_loose_windows_trees_stay_within_the_same_image(self):
        hive = self._write("image/Windows/System32/config/SyStEm", b"matching hive")
        self._write("image/Users/Alice/artifact", b"artifact")
        self._write("image/backup/SYSTEM", b"noncanonical hive")
        self._write("other/Windows/System32/config/SYSTEM", b"other hive")
        self._write("other/backup/artifact", b"unrelated file")
        self._write("third/Users/Alice/artifact", b"no matching hive")

        result = scan_folder(self.root, [PRIMARY_MAPPING], [], source_timezone=True)

        self.assertEqual(result.errors, [])
        matched = {
            primary.archive_file: result.source_timezone_evidence.select(
                primary.registry_evidence
            )
            for primary in result.valid_mapping
        }
        self.assertEqual(matched["image/Users/Alice/artifact"].path, hive)
        self.assertIsNone(matched["other/backup/artifact"])
        self.assertIsNone(matched["third/Users/Alice/artifact"])

    def test_getthis_indices_in_unrelated_folder_trees_do_not_join_live_evidence(self):
        rows = [
            ("artifact.data", PRIMARY_PATH, LIVE, "A1", b"artifact"),
            ("SYSTEM.data", SYSTEM_PATH, LIVE, "A1", b"hive"),
        ]
        for collection, row in zip(("image", "other"), rows):
            self._write(f"{collection}/GetThis.csv", _index([row]).encode())
            self._write(f"{collection}/{row[0]}", row[-1])

        result = scan_folder(self.root, [PRIMARY_MAPPING], [], source_timezone=True)

        self.assertEqual(result.errors, [])
        (artifact,) = result.valid_mapping
        self.assertIsNone(
            result.source_timezone_evidence.select(artifact.registry_evidence)
        )
