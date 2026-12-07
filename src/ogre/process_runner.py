from __future__ import annotations

import datetime
import logging
import multiprocessing
from multiprocessing.connection import Connection
from multiprocessing.managers import ListProxy, SyncManager
from pathlib import Path
from typing import TYPE_CHECKING, Callable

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
    manager: SyncManager,
) -> RunResult:
    return _run_with_timeout(
        run_parser_command,
        (batch_entry, config),
        config.timeout,
        manager,
    )


def run_batch_parser_with_timeout(
    config: OgreRunConfiguration,
    manager: SyncManager,
) -> RunResult:
    return _run_with_timeout(
        run_batch_parser_command,
        (config,),
        config.timeout,
        manager,
    )


def _run_with_timeout(
    target: Callable[..., None],
    args: tuple,
    timeout: int,
    manager: SyncManager,
) -> RunResult:
    result = manager.list()
    process = multiprocessing.Process(target=target, args=(*args, result))
    process.start()
    try:
        _wait_for_process(process, timeout, "parsing")
    except TimeoutError:
        if not process.is_alive():
            process.close()
        raise
    if len(result) == 0:
        raise Exception("The parsing process crashed and did not produce a report")
    return result.pop()


def _wait_for_process(
    process: multiprocessing.Process, timeout: int, operation: str
) -> None:
    process.join(timeout)
    if process.is_alive():
        process.terminate()
        process.join(1)
        if process.is_alive():
            process.kill()
            process.join(1)
        raise TimeoutError(
            f"{operation} timed out, could not finish in {timeout} seconds"
        )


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


def run_parser_command(
    batch_entry: BatchEntry,
    config: OgreRunConfiguration,
    result: ListProxy,
):
    start_date = datetime.datetime.now(datetime.timezone.utc).isoformat()
    try:
        result.append(run_parser(batch_entry, config))
    except Exception as error:
        message = f"A critical error occurred while parsing file '{config.batch_entries}' with parser: '{config.parser}' from module: '{config.module}' error: {error}"
        logger.error(message)

        result.append(
            RunResult(
                config.mapping_label,
                1,
                message,
                0,
                0,
                0,
                config.parser,
                config.module,
                start_date,
                metadata_to_dict(batch_entry.metadata),
                [],
            )
        )


def run_batch_parser_command(config: OgreRunConfiguration, result: ListProxy):
    start_date = datetime.datetime.now(datetime.timezone.utc).isoformat()
    try:
        result.append(run_batch_parser(config))
    except Exception as error:
        message = f"A critical error occurred while parsing file '{config.batch_entries}' with parser: '{config.parser}' from module: '{config.module}' error: {error}"
        logger.error(message)

        result.append(
            RunResult(
                config.mapping_label,
                1,
                message,
                0,
                0,
                0,
                config.parser,
                config.module,
                start_date,
                {},
                [],
            )
        )
