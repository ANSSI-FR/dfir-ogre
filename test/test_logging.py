import contextlib
import io
import logging
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from ogre.logging import init_logger


class TestLogging(TestCase):
    def test_evidence_names_stay_on_one_line_in_console_and_file_logs(self):
        root = logging.RootLogger(logging.NOTSET)
        with TemporaryDirectory() as folder, contextlib.redirect_stderr(io.StringIO()) as console:
            path = Path(folder)
            configuration = path / "logging.yaml"
            configuration.write_text(
                f"log_file_name: ogre.log\nlog_file_path: {path.as_posix()}\n",
                encoding="utf-8",
            )
            with patch("ogre.logging.logging.getLogger", return_value=root):
                init_logger(str(configuration))
                try:
                    root.warning("Parsing %s", "case\nextra\r\x1b\u2028évidence")
                    root.warning("Parsing %s", r"folder\evidence")
                finally:
                    for handler in root.handlers:
                        handler.close()

            for output in (console.getvalue(), (path / "ogre.log").read_text(encoding="utf-8")):
                self.assertEqual(len(output.splitlines()), 2)
                self.assertIn(r"case\nextra\r\x1b\u2028évidence", output)
                self.assertIn(r"folder\evidence", output)
