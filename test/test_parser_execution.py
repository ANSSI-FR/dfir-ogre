from unittest import TestCase, mock
from types import SimpleNamespace

from dfir_ogre_common import Metadata

from ogre.commands import FileStat as CommandsFileStat
from ogre.commands import OutputStat as CommandsOutputStat
from ogre.commands import RunResult as CommandsRunResult
from ogre.commands import metadata_to_dict as commands_metadata_to_dict
from ogre.commands import run_batch_parser as commands_run_batch_parser
from ogre.commands import run_parser as commands_run_parser
from ogre.parser_execution import run_batch_parser, run_parser
from ogre.parser_results import FileStat, OutputStat, RunResult, metadata_to_dict


class TestParserExecution(TestCase):
    def test_parser_exceptions_including_empty_messages_are_counted(self):
        entry = SimpleNamespace(file="input", run_config=None, metadata=Metadata("host"), system_hive=None)
        config = SimpleNamespace(module="ogre", mapping_label="mapping", parser="Fixture",
                                 plugin_file="fixture.xml", batch_entries=[entry])
        for fn, args in ((run_parser, (entry, config)), (run_batch_parser, (config,))):
            for error in (RuntimeError(), ValueError("invalid row")):
                with self.subTest(fn=fn, error=error), mock.patch("ogre.parser_execution._find_parser") as find:
                    find.return_value.parse.side_effect = error
                    result = fn(*args)
                    self.assertEqual(result.num_errors, 1)
                    self.assertIn(str(error) or "RuntimeError", result.last_error)

    def test_commands_re_exports_parser_execution_functions(self):
        self.assertIs(commands_run_parser, run_parser)
        self.assertIs(commands_run_batch_parser, run_batch_parser)

    def test_commands_re_exports_run_result_type(self):
        self.assertIs(CommandsFileStat, FileStat)
        self.assertIs(CommandsOutputStat, OutputStat)
        self.assertIs(CommandsRunResult, RunResult)
        self.assertIs(commands_metadata_to_dict, metadata_to_dict)
