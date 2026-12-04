import csv
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

import py7zr

from ogre.configuration import Mapping
from ogre.folder_input import scan_folder
from ogre.orc_unpacker import unpack_dfir_orc
from ogre.registry_replay import RegistryEvidence, RegistryInputError


_LIVE = "00000000-0000-0000-0000-000000000000"
_SHADOW = "00000000-0000-0000-0000-000000000001"
_ORIGINAL = r"C:\Users\Alice\AppData\Index.db"


class TestSQLiteWalEvidence(TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()

    def test_orc_wal_uses_getthis_and_extracts_only_the_selected_member(self):
        database = f"A1_2_3_4_Index.db_{{{_LIVE}}}.data"
        live_wal = f"A1_2_5_4_Index.db-wal_{{{_LIVE}}}.data"
        shadow_wal = f"A1_2_5_4_Index.db-wal_{{{_SHADOW}}}.data"
        archived = {
            database: (_ORIGINAL, _LIVE, b"database"),
            live_wal: (_ORIGINAL + "-wal", _LIVE, b"live wal"),
            shadow_wal: (_ORIGINAL + "-wal", _SHADOW, b"shadow wal"),
            "index.db-shm": (_ORIGINAL + "-shm", _LIVE, b"shared memory"),
        }
        index_path = self.root / "index.csv"
        with index_path.open("w", encoding="utf-8", newline="") as stream:
            writer = csv.writer(stream)
            writer.writerow(
                [
                    "SampleName",
                    "FullName",
                    "CreationDate",
                    "LastModificationDate",
                    "SnapshotID",
                    "VolumeID",
                    "ParentFRN",
                    "AttrType",
                    "AttrName",
                ]
            )
            for member, (original, snapshot, _) in archived.items():
                writer.writerow(
                    [
                        member,
                        original,
                        "",
                        "",
                        "{" + snapshot + "}",
                        "0xA1",
                        "2",
                        "$DATA",
                        "",
                    ]
                )
        collection_path = self.root / "GetThis_Search.7z"
        with py7zr.SevenZipFile(collection_path, "w") as collection:
            collection.write(index_path, "search/GetThis.csv")
            for member, (_, _, contents) in archived.items():
                collection.writestr(contents, "search/" + member)
        capture_path = self.root / "capture.7z"
        with py7zr.SevenZipFile(capture_path, "w") as capture:
            capture.write(collection_path, "Custom/GetThis_Search.7z")
        mapping = Mapping(
            None, r".*\\Index\.db$", "sqlite.xml", "index", False, False, 10, {}, []
        )

        result = unpack_dfir_orc(
            str(capture_path),
            None,
            None,
            [mapping],
            str(self.root / "work"),
            sqlite_wal=True,
        )

        self.assertEqual(result.errors, [])
        self.assertIsNone(result.registry_evidence)
        (primary,) = result.valid_mapping
        wal = result.sqlite_wal_evidence.select(primary.registry_evidence)
        self.assertEqual(wal.member_path, "search/" + live_wal)
        self.assertEqual(wal.container_member, "Custom/GetThis_Search.7z")
        self.assertEqual(wal.index_member, "search/GetThis.csv")
        self.assertFalse(wal.path.exists())
        wal.extract([wal])
        self.assertEqual(wal.path.read_bytes(), b"live wal")
        self.assertFalse(wal.path.with_name(shadow_wal).exists())

    def test_rejects_conflicting_encoded_ids_and_missing_index_provenance(self):
        from ogre.sqlite_wal_evidence import SQLiteWalEvidenceIndex

        primary = RegistryEvidence(
            self.root / "index.db",
            "orc",
            "capture",
            "archive.7z",
            "GetThis.csv",
            f"A1_2_3_4_Index.db_{{{_LIVE}}}.data",
            _ORIGINAL,
            "A1",
            _LIVE,
            "2",
            "$DATA",
        )
        for volume, snapshot in (("A1", _SHADOW), ("B2", _LIVE)):
            with self.subTest(volume=volume, snapshot=snapshot):
                wal = replace(
                    primary,
                    path=self.root / "wal",
                    member_path=f"{volume}_2_5_4_Index.db-wal_{{{snapshot}}}.data",
                    original_path=_ORIGINAL + "-wal",
                )
                candidates = SQLiteWalEvidenceIndex()
                candidates.add(wal)
                with self.assertRaises(RegistryInputError) as error:
                    candidates.select(primary)
                self.assertEqual(error.exception.reason, "incomplete_provenance")
        with self.assertRaises(RegistryInputError) as error:
            candidates.select(replace(primary, snapshot_id=""))
        self.assertEqual(error.exception.reason, "incomplete_provenance")

    def test_folder_and_plugin_match_case_insensitively_in_the_same_directory(self):
        from ogre.sqlite_wal_evidence import plugin_sqlite_evidence

        database = self.root / "Index.db"
        wal = self.root / "INDEX.DB-WAL"
        database.write_bytes(b"database")
        wal.write_bytes(b"wal")
        (self.root / "INDEX.DB-SHM").write_bytes(b"shm")
        subdir = self.root / "other"
        subdir.mkdir()
        (subdir / "Index.db-wal").write_bytes(b"unrelated wal")
        mapping = Mapping(
            r"^Index\.db$", None, "sqlite.xml", "index", False, False, 10, {}, []
        )

        result = scan_folder(self.root, [mapping], [], sqlite_wal=True)
        (primary,) = result.valid_mapping
        self.assertIsNone(result.registry_evidence)
        self.assertEqual(
            result.sqlite_wal_evidence.select(primary.registry_evidence).path, wal
        )

        _, select = plugin_sqlite_evidence(database)
        self.assertEqual(select().path, wal)
        (self.root / "Index.db-wal").write_bytes(b"competing wal")
        with self.assertRaises(RegistryInputError) as error:
            select()
        self.assertEqual(error.exception.reason, "ambiguous")
