import yaml
from dfir_ogre_common import PluginDescription

from .configuration import build_configuration
from .parser_execution import run_batch_parser, run_parser
from .parser_results import FileStat, OutputStat, RunResult, metadata_to_dict
from .run_preparation import (
    OgreRunConfiguration,
    PrepareRunResult,
    PluginDefinition,
    RunConfigGrouper,
    RunPreparationContext,
    clear_plugin_parser_cache,
    discover_plugins,
    load_config,
    load_plugin_parser,
    load_plugins,
    prepare_runs,
)

CASE_PARAM = "case"
RunConfigMap = RunConfigGrouper


def list_parsers(
    conf_file: str, global_vars: dict[str, str]
) -> list[PluginDescription]:
    """List the parsers discovered by the runner for this configuration."""
    with open(conf_file) as conf:
        config = build_configuration(yaml.safe_load(conf), global_vars)
    return [description for description, _, _ in discover_plugins(config.plugin_prefixes)]
