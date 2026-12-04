import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import py7zr

from ogre.configuration import Mapping
from ogre.ese_replay import EseEvidenceIndex, EseReplayPreparation
from ogre.orc_unpacker import unpack_dfir_orc
from ogre.registry_replay import RegistryEvidence


from .test_registry_replay import _index


class EseReplayTest(unittest.TestCase):
    def setUp(self):
        workspace = tempfile.TemporaryDirectory()
        self.addCleanup(workspace.cleanup)
        self.root = Path(workspace.name)
        self.db = self.evidence("capture", "qmgr.db", "live")
        self.log = self.evidence("capture", "edb.log", "live")
        self.dirty = SimpleNamespace(
            state=2,
            database_signature=b"database",
            log_signature=b"stream",
            min_generation=4,
            max_generation=4,
            max_committed_generation=4,
            page_size=4096,
        )
        self.clean = SimpleNamespace(
            state=3, database_signature=b"database", page_size=4096
        )
        self.index = EseEvidenceIndex(("edb",))
        self.index.add(self.log)

    def evidence(self, directory, name, snapshot):
        path = self.root / directory / name
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(b"evidence")
        return RegistryEvidence(
            path,
            "orc",
            "capture-id",
            "nested.7z",
            "GetThis.csv",
            f"{directory}/{name}",
            original_path=f"C:\\ProgramData\\BITS\\{name}",
            volume_id="volume",
            snapshot_id=snapshot,
            root=self.root,
        )

    def run_recovery(self, *, generation=4, valid_copy=True):
        def database_header(path, *, stream=None):
            data = stream.read() if stream is not None else path.read_bytes()
            return self.clean if data == b"recovered" else self.dirty

        header = SimpleNamespace(
            generation=generation,
            log_signature=b"stream",
            created=b"now",
            previous_created=b"before",
            page_size=4096,
        )

        def engine(directory, prefix, command, timeout):
            self.assertEqual(prefix, "edb")
            self.assertEqual(command, ("/absolute/esentutl",))
            self.assertEqual(timeout, 10)
            self.assertEqual((directory / "edb.log").read_bytes(), b"evidence")
            if valid_copy:
                (directory / "qmgr.db").write_bytes(b"recovered")

        with (
            patch("ogre.ese_replay.read_database_header", side_effect=database_header),
            patch("ogre.ese_replay.read_log_header", return_value=header),
            patch("ogre.ese_replay.run_ese_replay", side_effect=engine) as backend,
        ):
            replay = EseReplayPreparation(
                self.root / "work", ("/absolute/esentutl",), 10
            )
            first = replay.path_for(self.db, self.index, "edb", "first")
            self.assertEqual(
                first, replay.path_for(self.db, self.index, "EDB", "second")
            )
            self.assertEqual(self.db.path.read_bytes(), b"evidence")
            self.assertEqual(self.log.path.read_bytes(), b"evidence")
        (report,) = replay.reports()
        self.assertEqual(report["mappings"], ["first", "second"])
        return first, report, backend

    def test_prepares_verified_copy_once_for_all_mappings(self):
        for evidence in (
            self.evidence("shadow", "edb.log", "shadow-1"),
            self.evidence("capture", "edbtmp.log", "live"),
            self.evidence("capture", "edb00001.jrs", "live"),
        ):
            self.index.add(evidence)
        path, report, backend = self.run_recovery()
        backend.assert_called_once()
        self.assertEqual(path.read_bytes(), b"recovered")
        self.assertEqual(report["status"], "recovered")
        self.assertEqual(report["generations"], [4])

    def test_missing_generation_skips_engine(self):
        path, report, backend = self.run_recovery(generation=5)
        backend.assert_not_called()
        self.assertEqual(path, self.db.path)
        self.assertEqual(report["reason"], "incomplete_log_chain")

    def test_engine_must_leave_database_clean(self):
        path, report, backend = self.run_recovery(valid_copy=False)
        backend.assert_called_once()
        self.assertEqual(path, self.db.path)
        self.assertEqual(report["reason"], "invalid_recovered_database")
        self.assertFalse(any((self.root / "work").iterdir()))

    def test_keeps_duplicate_log_slots_ambiguous(self):
        self.index.add(self.evidence("duplicate", "EDB.LOG", "live"))
        path, report, backend = self.run_recovery()
        backend.assert_not_called()
        self.assertEqual(path, self.db.path)
        self.assertEqual(report["reason"], "ambiguous")

    def test_orc_long_and_short_names_identify_one_database_and_lazy_log(self):
        capture = self.root / "capture.7z"
        nested = self.root / "GetThis_Additional.7z"
        index_path = self.root / "index"
        _index(
            index_path,
            [
                [
                    "db.data",
                    r"C:\Users\WebCache\WEBCAC~1.DAT",
                    "",
                    "",
                    "0",
                    "volume",
                    "p",
                    "$DATA",
                    "",
                ],
                [
                    "db.data",
                    r"C:\Users\WebCache\WebCacheV01.dat",
                    "",
                    "",
                    "0",
                    "volume",
                    "p",
                    "$DATA",
                    "",
                ],
                [
                    "log.data",
                    r"C:\Users\WebCache\V01.log",
                    "",
                    "",
                    "0",
                    "volume",
                    "p",
                    "$DATA",
                    "",
                ],
                [
                    "shadow.data",
                    r"C:\Users\WebCache\V01.log",
                    "",
                    "",
                    "1",
                    "volume",
                    "p",
                    "$DATA",
                    "",
                ],
            ],
        )
        with py7zr.SevenZipFile(nested, "w") as archive:
            archive.write(index_path, "evidence/GetThis.csv")
            archive.write(self.db.path, "evidence/db.data")
            archive.write(self.log.path, "evidence/log.data")
            archive.write(self.log.path, "evidence/shadow.data")
        with py7zr.SevenZipFile(capture, "w") as archive:
            archive.write(nested, nested.name)
        mapping = Mapping(
            None,
            r".*\\WebCacheV01\.dat$",
            "unused.xml",
            "webcache",
            True,
            False,
            10,
            {},
            [],
        )
        result = unpack_dfir_orc(
            str(capture),
            None,
            None,
            [mapping],
            str(self.root / "work"),
            ese_prefixes=("v01",),
        )
        self.assertEqual(result.errors, [])
        (primary,) = result.valid_mapping
        logs = result.ese_evidence.select(primary.registry_evidence, "V01")
        self.assertEqual(list(logs), ["v01.log"])
        log = logs["v01.log"]
        self.assertFalse(log.path.exists())
        log.extract([log])
        self.assertEqual(log.path.read_bytes(), self.log.path.read_bytes())
        self.assertEqual(log.member_path, "evidence/log.data")
