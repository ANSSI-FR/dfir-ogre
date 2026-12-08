from __future__ import annotations

import datetime
import logging
import multiprocessing
import pickle
import tempfile
from multiprocessing.connection import Connection
from pathlib import Path
from typing import TYPE_CHECKING

from dfir_ogre_common import BatchEntry

from .parser_execution import (
    run_batch_parser,
    run_parser,
)
from .parser_results import (
    RunResult,
    metadata_to_dict,
)
if TYPE_CHECKING:
    from .run_preparation import OgreRunConfiguration

logger = logging.getLogger(__name__)


def run_parser_with_timeout(
    batch_entry: BatchEntry,
    config: OgreRunConfiguration,
) -> RunResult:
    return _run_with_timeout(config, batch_entry)


def run_batch_parser_with_timeout(config: OgreRunConfiguration) -> RunResult:
    return _run_with_timeout(config, None)


def _run_with_timeout(
    config: OgreRunConfiguration, entry: BatchEntry | None
) -> RunResult:
    # A report can exceed a pipe buffer. A private file lets the parent wait
    # for the worker's exit under one timeout, regardless of report size.
    with tempfile.TemporaryDirectory(prefix="ogre-report-") as directory:
        report = Path(directory) / "result"
        process = multiprocessing.Process(target=_run_parser_child, args=(config, entry, report))
        process.start()
        try:
            _wait_for_process(process, config.timeout, "parsing")
            if process.exitcode != 0 or not report.is_file():
                raise RuntimeError("The parsing process crashed and did not produce a report")
            with report.open("rb") as source:
                return pickle.load(source)
        finally:
            if not process.is_alive():
                process.close()


def _wait_for_process(
    process: multiprocessing.Process, timeout: int, operation: str
) -> None:
    try:
        process.join(timeout)
        if process.is_alive():
            raise TimeoutError(
                f"{operation} timed out, could not finish in {timeout} seconds"
            )
    except BaseException:
        if process.is_alive():
            process.terminate()
            process.join(1)
            if process.is_alive():
                process.kill()
                process.join(1)
        raise


def read_source_timezone_with_timeout(path: Path, timeout: int) -> str | None:
    receive, send = multiprocessing.Pipe(duplex=False)
    with receive, send:
        process = multiprocessing.Process(
            target=_read_source_timezone, args=(str(path), send)
        )
        process.start()
        try:
            send.close()
            _wait_for_process(process, timeout, "SYSTEM timezone lookup")
            try:
                timezone_name, error = receive.recv()
            except EOFError as exception:
                raise RuntimeError(
                    "The SYSTEM timezone process produced no result"
                ) from exception
            if error is not None:
                raise RuntimeError(error)
            return timezone_name
        finally:
            if not process.is_alive():
                process.close()


def _read_source_timezone(path: str, result: Connection) -> None:
    with result:
        try:
            from dfir_ogre_plugin_windows.system_timezone import read_source_timezone

            timezone_name = read_source_timezone(path)
        except Exception as error:
            result.send((None, str(error)[:2048]))
        else:
            result.send((timezone_name, None))


def _run_parser_child(
    config: OgreRunConfiguration, entry: BatchEntry | None, report: Path
) -> None:
    start_date = datetime.datetime.now(datetime.timezone.utc).isoformat()
    try:
        result = run_batch_parser(config) if entry is None else run_parser(entry, config)
    except Exception as error:
        message = f"A critical error occurred while parsing file '{config.batch_entries}' with parser: '{config.parser}' from module: '{config.module}' error: {error}"
        logger.error(message)
        result = RunResult(
            config.mapping_label,
            1,
            message,
            0,
            0,
            0,
            config.parser,
            config.module,
            start_date,
            metadata_to_dict(entry.metadata) if entry is not None else {},
            [],
        )
    with report.open("wb") as target:
        pickle.dump(result, target, protocol=pickle.HIGHEST_PROTOCOL)
