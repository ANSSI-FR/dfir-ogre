import importlib.metadata
import json
import logging
from dataclasses import asdict, dataclass, is_dataclass
from math import fsum
from typing import Any

from typing_extensions import override

from .parser_results import RunResult

logger = logging.getLogger(__name__)


def _get_ogre_version() -> str:
    try:
        return importlib.metadata.version("dfir-ogre")
    except importlib.metadata.PackageNotFoundError:
        return "unknown"


@dataclass
class ParserResult:
    """Aggregated statistics for a single parser across many files."""

    parser: str
    runs: int
    rows: int
    time: float
    errors: list[str]


@dataclass
class ArchiveReport:
    """JSON-serialisable report for a prepared parsing run."""

    timestamp: str
    command_line: str
    ogre_version: str
    computer: str
    orc_id: str | None
    output_folder: str
    extract_errors: list[str]
    parsing_errors: list[str]
    summary: list[ParserResult]
    run_results: list[RunResult]
    registry_replay: list[dict[str, Any]] | None = None
    registry_replay_summary: dict[str, int | float] | None = None
    sqlite_wal: list[dict[str, Any]] | None = None
    sqlite_wal_summary: dict[str, int | float] | None = None

    def as_dict(self) -> dict[str, Any]:
        data = asdict(self)
        if self.registry_replay is None:
            del data["registry_replay"]
            del data["registry_replay_summary"]
        if self.sqlite_wal is None:
            del data["sqlite_wal"]
            del data["sqlite_wal_summary"]
        return data


def registry_replay_summary(entries: list[dict[str, Any]]) -> dict[str, int | float]:
    return {
        "hives_evaluated": len(entries),
        "total_preparation_ms": fsum(entry["preparation_ms"] for entry in entries),
        "total_engine_ms": fsum(entry["engine_ms"] for entry in entries),
    }


def sqlite_wal_summary(entries: list[dict[str, Any]]) -> dict[str, int | float]:
    return {
        "databases_evaluated": len(entries),
        "frames_applied": sum(entry["frames_applied"] for entry in entries),
        "total_preparation_ms": fsum(entry["preparation_ms"] for entry in entries),
        "total_engine_ms": fsum(entry["engine_ms"] for entry in entries),
    }


class ReportBuilder:
    timestamp: str
    command_line: str
    computer: str
    orc_id: str | None
    output_folder: str
    extract_errors: list[str]
    parsing_errors: list[str]
    run_results: list[RunResult]
    summary_builder: dict[str, ParserResult]

    def __init__(
        self,
        timestamp: str,
        command_line: str,
        computer: str,
        orc_id: str | None,
        output_folder: str,
        *,
        registry_replay: list[dict[str, Any]] | None = None,
        sqlite_wal: list[dict[str, Any]] | None = None,
    ):
        self.timestamp = timestamp
        self.command_line = command_line
        self.computer = computer
        self.orc_id = orc_id
        self.output_folder = output_folder
        self.extract_errors = []
        self.parsing_errors = []
        self.run_results = []
        self.summary_builder = {}
        self.registry_replay = registry_replay
        self.sqlite_wal = sqlite_wal

    def add_extract_error(self, error: str):
        self.extract_errors.append(error)

    def add_parsing_error(self, error: str):
        self.parsing_errors.append(error)

    def add_result(self, result: RunResult, file):
        self.run_results.append(result)

        parser_result = self.summary_builder.get(result.mapping_label, None)
        if not parser_result:
            parser_result = ParserResult(result.mapping_label, 0, 0, 0.0, [])
        parser_result.runs += 1
        parser_result.rows += result.rows
        parser_result.time += result.time_s

        if result.num_errors or result.last_error:
            error = f"{result.num_errors} error(s) occurred while parsing data: '{result.mapping_label}', file: '{file}', parser: '{result.parser}'"
            if result.last_error:
                error += f", last error: {result.last_error}"
            logger.error(error)
            parser_result.errors.append(error)
            self.parsing_errors.append(error)

        self.summary_builder[result.mapping_label] = parser_result

    def get_report(self) -> ArchiveReport:
        summary = []
        for val in self.summary_builder.values():
            summary.append(val)
        summary.sort(key=lambda x: x.parser)

        return ArchiveReport(
            self.timestamp,
            self.command_line,
            _get_ogre_version(),
            self.computer,
            self.orc_id,
            self.output_folder,
            self.extract_errors,
            self.parsing_errors,
            summary,
            self.run_results,
            self.registry_replay,
            registry_replay_summary(self.registry_replay)
            if self.registry_replay is not None
            else None,
            self.sqlite_wal,
            sqlite_wal_summary(self.sqlite_wal) if self.sqlite_wal is not None else None,
        )


class DataclassJSONEncoder(json.JSONEncoder):
    """JSON encoder capable of serialising dataclass instances."""

    @override
    def default(self, o):
        if isinstance(o, ArchiveReport):
            return o.as_dict()
        if is_dataclass(o):
            return asdict(o)  # ignore  # pyright: ignore[reportArgumentType]
        return super().default(o)
