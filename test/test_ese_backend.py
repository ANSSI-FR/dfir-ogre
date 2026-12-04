import ctypes
import json
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from ogre.ese_backend import EseBackendError, default_ese_command, run_ese_replay


class TestEseBackend(TestCase):
    def setUp(self):
        scratch = TemporaryDirectory(prefix="ese recovery ")
        self.addCleanup(scratch.cleanup)
        self.work_directory = Path(scratch.name).resolve()

    def test_runs_strict_recovery_from_the_work_directory(self):
        output = self.work_directory / "arguments.json"
        command = (
            sys.executable,
            "-c",
            "import json, sys; from pathlib import Path; "
            "Path('arguments.json').write_text(json.dumps([str(Path.cwd()), *sys.argv[1:]]))",
        )

        run_ese_replay(self.work_directory, "Sru", command, timeout=5)

        self.assertEqual(
            json.loads(output.read_text()),
            [str(self.work_directory), "/r", "Sru", "/d"],
        )

    def test_reports_bounded_diagnostics_from_a_failed_recovery(self):
        command = (
            sys.executable,
            "-u",
            "-c",
            "import sys; print('verbose output' * 8192); "
            "print('JET_errMissingLogFile', file=sys.stderr); sys.exit(7)",
        )

        with self.assertRaises(EseBackendError) as raised:
            run_ese_replay(self.work_directory, "Sru", command, timeout=5)

        self.assertEqual(raised.exception.reason, "backend_failed")
        self.assertIn("7", str(raised.exception))
        self.assertIn("JET_errMissingLogFile", str(raised.exception))
        self.assertLess(len(str(raised.exception)), 5000)

    def test_reports_missing_executable(self):
        command = (str(self.work_directory / "missing-esentutl.exe"),)

        with self.assertRaises(EseBackendError) as raised:
            run_ese_replay(self.work_directory, "Sru", command, timeout=5)

        self.assertEqual(raised.exception.reason, "backend_unavailable")

    def test_reports_timeout(self):
        command = (sys.executable, "-c", "import time; time.sleep(60)")

        with self.assertRaises(EseBackendError) as raised:
            run_ese_replay(self.work_directory, "Sru", command, timeout=1)

        self.assertEqual(raised.exception.reason, "backend_timeout")

    def test_native_default_ignores_path_and_only_uses_the_system_directory(self):
        def get_system_directory(buffer, _length):
            buffer.value = str(self.work_directory)
            return len(buffer.value)

        executable = self.work_directory / "esentutl.exe"
        path_bin = self.work_directory / "path-bin"
        path_bin.mkdir()
        decoy = path_bin / "esentutl.exe"
        decoy.touch(mode=0o755)
        with (
            patch("ogre.ese_backend.sys.platform", "win32"),
            patch.dict("os.environ", {"PATH": str(path_bin)}),
            patch.object(ctypes, "windll", create=True) as windll,
        ):
            windll.kernel32.GetSystemDirectoryW.side_effect = get_system_directory
            self.assertIsNone(default_ese_command())
            executable.touch()
            self.assertEqual(default_ese_command(), (str(executable),))

    def test_default_is_unavailable_outside_native_windows(self):
        with patch("ogre.ese_backend.sys.platform", "linux"):
            self.assertIsNone(default_ese_command())
