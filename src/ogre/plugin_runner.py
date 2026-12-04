import importlib
import json
import logging
import multiprocessing
import shutil
import time
import xml.etree.ElementTree as ET
from contextlib import ExitStack
from pathlib import Path
from uuid import uuid4

import yaml
from dfir_ogre_common import (
    BatchEntry,
    Metadata,
    OgreBatchedPlugin,
    OgrePlugin,
    RunConfiguration,
)

from .configuration import DEFAULT_TIMEOUT, ese_replay_settings, registry_replay_setting
from .ese_backend import default_ese_command
from .ese_replay import EseReplayPreparation, plugin_ese_evidence
from .logging import init_logger
from .plugin_output import plan_plugin_output
from .plugin_publication import staged_output
from .registry_replay import plugin_registry_evidence
from .reports import ese_replay_summary, registry_replay_summary
from .run_preparation import RegistryReplayPreparation

logger = logging.getLogger(__name__)

PLUGIN_DEFAULT_TIMEOUT = 60


def run_plugin(args):
    init_logger()

    timeout = getattr(args, "timeout", PLUGIN_DEFAULT_TIMEOUT)
    failed = False
    workspace_name = f".ogre-plugin-{uuid4().hex}"
    process = multiprocessing.Process(
        # Leave time for the worker to terminate its ESE subprocess before
        # the parent can terminate the worker.
        target=_run_plugin_child, args=(args, workspace_name, time.monotonic() + timeout - 1),
    )
    process.start()
    try:
        process.join(timeout)
        if process.is_alive():
            _terminate_process(process)
            logger.error(f"parsing timed out, could not finish in {timeout} seconds")
            failed = True
        else:
            if process.exitcode not in (0, None):
                logger.error(
                    f"The parsing process failed with exit code {process.exitcode}"
                )
                failed = True
            _close_process(process)
    except KeyboardInterrupt:
        _terminate_process(process)
        raise
    finally:
        # A terminated or crashed worker cannot execute its context cleanup.
        if hasattr(args, "output_folder"):
            shutil.rmtree(Path(args.output_folder) / workspace_name, ignore_errors=True)

    if failed:
        raise SystemExit(1)


def _terminate_process(process):
    if process.is_alive():
        process.terminate()
        _join_while_stopping(process)
    if process.is_alive():
        process.kill()
        _join_while_stopping(process)
    _close_process(process)


def _close_process(process):
    if not process.is_alive():
        try:
            process.close()
        except ValueError:
            pass


def _join_while_stopping(process):
    try:
        process.join(1)
    except KeyboardInterrupt:
        pass


def _run_plugin_child(args, workspace_name=None, ese_deadline=None):
    try:
        if not _run_plugin_direct(args, workspace_name, ese_deadline):
            raise SystemExit(1)
    except Exception as error:
        logger.error(f"A critical error occurred while running plugin: {error}")
        raise


def _run_plugin_direct(args, workspace_name=None, ese_deadline=None):
    init_logger()

    importlib.import_module("dfir_ogre_plugin_windows")
    if args.library:
        importlib.import_module(args.library)

    plugin_file = args.plugin_config

    tree = ET.parse(plugin_file)
    root = tree.getroot()
    plugin = root.attrib.get("parser")
    is_batch = root.attrib.get("batch", None)

    base_class = OgreBatchedPlugin if is_batch else OgrePlugin
    parsers = []
    for parser_class in base_class.__subclasses__():
        parser = parser_class()
        description = parser.description()
        if description.get_command() == plugin:
            parsers.append((parser, description))
    if not parsers:
        logger.error(f"Unknown plugin '{plugin}'")
        return False
    if len(parsers) != 1:
        logger.error(f"Multiple parsers registered for '{plugin}'")
        return False
    parser_obj, description = parsers[0]

    try:
        if root.tag != "plugin":
            raise ValueError("The configuration root must be 'plugin'")
        params = parse_params(args.params)
        settings = {}
        if configuration := getattr(args, "configuration", None):
            with open(configuration, encoding="utf-8") as file:
                settings = yaml.safe_load(file)
            if not isinstance(settings, dict):
                raise ValueError("The Ogre configuration must be a YAML mapping")
        configured_replay = registry_replay_setting(settings)
        override = getattr(args, "registry_replay", None)
        registry_replay = (
            (configured_replay if override is None else override)
            and getattr(description, "accepts_recovered_registry", False) is True
        )
        ese_replay, ese_command = ese_replay_settings(settings)
        ese_prefix = getattr(description, "ese_log_base", None) if ese_replay else None
        plan = plan_plugin_output(
            args, root, plugin, registry_replay=registry_replay, ese_replay=bool(ese_prefix),
        )
    except Exception as error:
        logger.error(f"Invalid plugin output configuration: {error}")
        return False

    if getattr(args, "dry_run", False):
        print(json.dumps(plan.as_dict(plugin, args.filename), indent=2))
        return True

    metadata = Metadata(args.computer_name)

    metadata.archive_filename = args.filename

    try:
        logger.info(f"Running '{plugin}', on file '{args.filename}' ")
        with ExitStack() as stack:
            stage_name = workspace_name
            workspace = None
            if plan.registry_replay_file is not None or plan.ese_replay_file is not None:
                folder = Path(plan.output.output_folder)
                folder.mkdir(parents=True, exist_ok=True)
                workspace = folder / (workspace_name or f".ogre-plugin-{uuid4().hex}")
                workspace.mkdir(mode=0o700)
                stack.callback(shutil.rmtree, workspace, ignore_errors=True)
                stage_name = f"{workspace.name}/output"

            output = stack.enter_context(staged_output(plan.output, stage_name))
            filename = args.filename
            if workspace is not None and plan.registry_replay_file is not None:
                primary, select_logs = plugin_registry_evidence(Path(filename))
                replay = RegistryReplayPreparation(workspace / "registry-replay")
                effective_path = replay.path_for(primary, select_logs, plugin)
                if effective_path != primary.path:
                    filename = str(effective_path)
                entries = replay.reports()
                report_file = workspace / "registry-replay.json"
                report_file.write_text(
                    json.dumps(
                        {
                            "registry_replay": entries,
                            "registry_replay_summary": registry_replay_summary(entries),
                        }
                    ),
                    encoding="utf-8",
                )
                report_file.rename(
                    Path(output.output_folder) / plan.registry_replay_file.name
                )

            if workspace is not None and plan.ese_replay_file is not None:
                primary, index = plugin_ese_evidence(Path(args.filename), ese_prefix)
                replay = EseReplayPreparation(
                    workspace / "ese-replay", ese_command or default_ese_command(),
                    settings.get("default_timeout", DEFAULT_TIMEOUT), deadline=ese_deadline,
                )
                effective_path = replay.path_for(primary, index, ese_prefix, plugin)
                if effective_path != primary.path:
                    filename = str(effective_path)
                    params["ese_source_directory"] = str(primary.path.parent)
                entries = replay.reports()
                (Path(output.output_folder) / plan.ese_replay_file.name).write_text(
                    json.dumps({"ese_replay": entries, "ese_replay_summary": ese_replay_summary(entries)}),
                    encoding="utf-8",
                )

            runconfig = RunConfiguration([output], False, params)
            if is_batch:
                result = parser_obj.parse(
                    [BatchEntry(filename, runconfig, metadata)], plugin_file
                )
            else:
                result = parser_obj.parse(
                    filename, plugin_file, runconfig, metadata
                )
            succeeded = _report_succeeded(result, args.filename, plugin)
        return succeeded
    except Exception as error:
        logger.error(f"file: '{args.filename}' with parser: '{plugin}' error: {error}")
        return False


def _report_succeeded(result, filename, plugin):
    succeeded = True
    for report in (result, *(result.output_reports or [])):
        if report.last_error or report.num_errors:
            succeeded = False
            error = report.last_error or f"{report.num_errors} error(s) reported"
            logger.error(f"file: '{filename}' with parser: '{plugin}' error: {error}")
    return succeeded


def parse_params(params) -> dict[str, str | None]:
    if not params:
        return {}

    json_data = json.loads(params)
    param_dict = {}
    if isinstance(json_data, dict):
        for key, value in json_data.items():
            param_dict[key] = str(value)

    return param_dict
