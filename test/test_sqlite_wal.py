import hashlib
import sqlite3
import tempfile
import unittest
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

from ogre.registry_replay import RegistryEvidence, RegistryInputError
from ogre.sqlite_wal import SQLiteWalPreparation


class SQLiteWalPreparationTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.capture = self.root / "capture"
        self.capture.mkdir()
        self.database = self.capture / "index.db"
        self.wal = self.capture / "index.db-wal"
        self.primary = self._evidence(self.database)
        self.companion = self._evidence(self.wal)
        self.preparation = SQLiteWalPreparation(self.root / "workspace")

    def _evidence(self, path):
        return RegistryEvidence(
            path, "folder", str(self.capture), None, None, path.name, root=self.capture
        )

    def _capture_wal(self):
        live = self.root / "live.db"
        with closing(sqlite3.connect(live)) as connection:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("PRAGMA wal_autocheckpoint=0")
            connection.execute("CREATE TABLE evidence (item TEXT)")
            connection.execute("INSERT INTO evidence VALUES ('base')")
            connection.commit()
            connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            connection.execute("INSERT INTO evidence VALUES ('committed in WAL')")
            connection.commit()
            self.database.write_bytes(live.read_bytes())
            self.wal.write_bytes((self.root / "live.db-wal").read_bytes())

    def _assert_standalone(self, path, expected):
        self.assertNotEqual(path, self.database)
        with closing(
            sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)
        ) as connection:
            self.assertEqual(
                list(connection.execute("SELECT item FROM evidence")), expected
            )
            self.assertEqual(
                connection.execute("PRAGMA journal_mode").fetchone(), ("delete",)
            )
        self.assertEqual(list(path.parent.iterdir()), [path])

    def test_checkpoints_committed_frames_into_a_shared_copy(self):
        self._capture_wal()
        primary_bytes = self.database.read_bytes()
        wal_bytes = self.wal.read_bytes() + b"torn frame"
        self.wal.unlink()
        shm = self.capture / "index.db-shm"
        shm.write_bytes(b"collected shared memory")

        def extract(companions):
            self.assertEqual(companions, [companion])
            self.wal.write_bytes(wal_bytes)

        extract_mock = Mock(side_effect=extract)
        companion = replace(self.companion, extract=extract_mock)
        select = Mock(return_value=companion)
        with self.assertLogs("ogre.sqlite_wal", level="INFO") as logs:
            path = self.preparation.path_for(self.primary, select, "first")
            same = self.preparation.path_for(self.primary, select, "second")

        self.assertEqual(path, same)
        self.assertEqual(len(logs.records), 1)
        select.assert_called_once_with()
        extract_mock.assert_called_once_with([companion])
        self._assert_standalone(path, [("base",), ("committed in WAL",)])
        self.assertEqual(self.database.read_bytes(), primary_bytes)
        self.assertEqual(self.wal.read_bytes(), wal_bytes)
        self.assertEqual(shm.read_bytes(), b"collected shared memory")

        (report,) = self.preparation.reports()
        self.assertEqual(report["status"], "applied")
        self.assertGreater(report["frames_applied"], 0)
        self.assertEqual(report["mappings"], ["first", "second"])
        self.assertEqual(
            report["primary"]["sha256"], hashlib.sha256(primary_bytes).hexdigest()
        )
        self.assertEqual(report["wal"]["sha256"], hashlib.sha256(wal_bytes).hexdigest())
        self.assertGreaterEqual(report["preparation_ms"], report["engine_ms"])

    def test_invalid_wal_uses_private_base(self):
        self._capture_wal()
        self.wal.write_bytes(b"invalid WAL header")
        original = self.database.read_bytes()

        path = self.preparation.path_for(
            self.primary, lambda: self.companion, "consumer"
        )

        self._assert_standalone(path, [("base",)])
        self.assertEqual(self.database.read_bytes(), original)
        self.assertEqual(self.wal.read_bytes(), b"invalid WAL header")
        (report,) = self.preparation.reports()
        self.assertEqual(report["status"], "database_only")
        self.assertEqual(report["reason"], "invalid_wal")
        self.assertEqual(report["frames_applied"], 0)

    def test_missing_or_unproven_wal_uses_private_base(self):
        self._capture_wal()
        before = self.wal.read_bytes()
        for reason, select in (
            ("no_wal", Mock(return_value=None)),
            (
                "ambiguous",
                Mock(side_effect=RegistryInputError("ambiguous", "conflict")),
            ),
        ):
            with self.subTest(reason=reason):
                prepared = SQLiteWalPreparation(self.root / reason)
                path = prepared.path_for(self.primary, select, "consumer")
                self._assert_standalone(path, [("base",)])
                (report,) = prepared.reports()
                self.assertEqual(report["status"], "database_only")
                self.assertEqual(report["reason"], reason)
        self.assertEqual(self.wal.read_bytes(), before)

    def test_non_sqlite_never_looks_up_wal(self):
        self.database.write_bytes(b"raw data")
        select = Mock()
        self.assertEqual(
            self.preparation.path_for(self.primary, select, "consumer"), self.database
        )
        select.assert_not_called()
        self.assertEqual(self.preparation.reports(), [])

    def test_database_in_rollback_journal_mode_needs_no_copy(self):
        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute("CREATE TABLE evidence (item TEXT)")
            connection.commit()
        select = Mock()
        self.assertEqual(
            self.preparation.path_for(self.primary, select, "consumer"), self.database
        )
        select.assert_not_called()
        self.assertFalse(self.preparation.work_dir.exists())
        (report,) = self.preparation.reports()
        self.assertEqual(report["status"], "not_wal")

    def test_failed_native_checkpoint_discards_the_mutated_copy(self):
        self._capture_wal()
        from ogre.sqlite_wal import _checkpoint

        def failed_checkpoint(path):
            has_wal = path.with_name(path.name + "-wal").exists()
            frames = _checkpoint(path)
            if has_wal:
                raise sqlite3.DatabaseError("checkpoint failed after writing pages")
            return frames

        with patch("ogre.sqlite_wal._checkpoint", side_effect=failed_checkpoint):
            path = self.preparation.path_for(
                self.primary, lambda: self.companion, "consumer"
            )

        self._assert_standalone(path, [("base",)])
        (report,) = self.preparation.reports()
        self.assertEqual(report["reason"], "checkpoint_failed")

    def test_failed_staging_never_delivers_original_wal_mode_database(self):
        self._capture_wal()
        primary_bytes = self.database.read_bytes()
        wal_bytes = self.wal.read_bytes()
        self.preparation.work_dir.write_text("workspace path is occupied")
        select = Mock(return_value=self.companion)

        self.assertIsNone(self.preparation.path_for(self.primary, select, "first"))
        self.assertIsNone(self.preparation.path_for(self.primary, select, "second"))

        select.assert_not_called()
        self.assertEqual(self.database.read_bytes(), primary_bytes)
        self.assertEqual(self.wal.read_bytes(), wal_bytes)
        (report,) = self.preparation.reports()
        self.assertEqual(report["status"], "unrecovered")
        self.assertEqual(report["reason"], "io_error")
        self.assertEqual(report["mappings"], ["first", "second"])

    def test_inaccessible_primary_is_never_delivered_to_parser(self):
        select = Mock(return_value=self.companion)
        self.assertIsNone(self.preparation.path_for(self.primary, select, "consumer"))
        select.assert_not_called()
        (report,) = self.preparation.reports()
        self.assertEqual(report["status"], "unrecovered")

    def test_inconsistent_journal_versions_never_deliver_original(self):
        self._capture_wal()
        database = bytearray(self.database.read_bytes())
        database[18] = 1
        self.database.write_bytes(database)
        select = Mock(return_value=self.companion)

        self.assertIsNone(self.preparation.path_for(self.primary, select, "consumer"))
        select.assert_not_called()
        (report,) = self.preparation.reports()
        self.assertEqual(report["reason"], "invalid_database_header")
