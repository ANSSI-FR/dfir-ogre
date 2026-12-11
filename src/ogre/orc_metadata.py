import json
import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional

import dateutil.parser


def validate_path_component(value: str, field: str, *, allow_dollar: bool = False) -> None:
    if (
        not isinstance(value, str)
        or not value
        or value.endswith((".", " "))
        or any(character in value for character in "/\\:\x00")
        or (not allow_dollar and "$" in value)
    ):
        raise ValueError(f"Invalid ORC {field} path component: {value!r}")


@dataclass
class OrcOutcome:
    id: str
    computer_name: str
    date: datetime
    dir_tree: Optional[str]
    archives: List[str]

    def __post_init__(self) -> None:
        validate_path_component(self.computer_name, "computer name")
        validate_path_component(self.id, "id")
        if self.dir_tree is not None and self.dir_tree != "":
            if not isinstance(self.dir_tree, str):
                raise ValueError("ORC dir_tree must be a relative directory path")
            for component in re.split(r"[/\\]", self.dir_tree):
                validate_path_component(component, "dir_tree")


def load_archive_metadata(archive_path: str) -> OrcOutcome:
    archive_path = archive_path.strip()
    if not archive_path:
        raise Exception("No archive path provided")

    if archive_path.endswith(".json"):
        return _load_outcome_file(archive_path)

    if archive_path[0] in "{[":
        return _load_json_definition(archive_path)

    archive_parts = archive_path.split(",")
    archive_parts = [arch.strip() for arch in archive_parts]
    if not any(archive_parts):
        raise Exception("No archive path provided")
    if any(
        not arch and any(archive_parts[:index]) and any(archive_parts[index + 1 :])
        for index, arch in enumerate(archive_parts)
    ):
        raise Exception("Empty archive path in archive list")
    archives = [arch for arch in archive_parts if arch]

    pattern = re.compile(
        ".+_(WorkStation|Server|DomainController)_(?P<machine_name>.+)_.+.7z"
    )
    matched = pattern.match(Path(archives[0]).name)
    if matched and "machine_name" in pattern.groupindex.keys():
        computer_name = matched.group("machine_name")
    else:
        computer_name = Path(archives[0]).stem

    start_date = datetime.now(timezone.utc)
    id = str(uuid.uuid4())

    return OrcOutcome(id, computer_name, start_date, None, archives)


def _load_json_definition(archive_path: str) -> OrcOutcome:
    json_data = json.loads(archive_path)
    if not isinstance(json_data, dict):
        raise Exception("Invalid json archive definition")

    archives = json_data.get("unencrypted_data_files", [])
    if (
        not isinstance(archives, list)
        or not archives
        or any(
            not isinstance(archive, str) or not archive.strip()
            for archive in archives
        )
    ):
        raise Exception("No unencrypted archives defined in the json archive definition")

    computer_name = json_data.get("hostname")
    if not computer_name:
        raise Exception("The hostname is not defined in the json archive definition")

    id = json_data.get("id", "")
    if not id:
        raise Exception("The orc id is not defined in the json archive definition")
    id = str(id)

    timestamp: str = json_data.get("timestamp", "")
    if not timestamp:
        raise Exception("No timestamp  defined in the json archive definition")

    date = dateutil.parser.isoparse(timestamp).replace(tzinfo=timezone.utc)
    dir_tree = json_data.get("dir_tree", None)

    return OrcOutcome(id, str(computer_name), date, dir_tree, archives)


def _load_outcome_file(outcome_file) -> OrcOutcome:
    with open(outcome_file) as f:
        json_data = json.load(f)
        if not isinstance(json_data, dict):
            raise Exception(
                f"{outcome_file} is not a valid Orc outcome file: root node must be an object"
            )

        dfir_orc = json_data.get("dfir-orc", None)
        if dfir_orc is None:
            raise Exception(
                f"{outcome_file} is not a valid Orc outcome file: 'dfir-orc' root node not found"
            )
        if not isinstance(dfir_orc, dict):
            raise Exception(
                f"{outcome_file} is not a valid Orc outcome file: 'dfir-orc' node must be an object"
            )

        outcome = dfir_orc.get("outcome", None)
        if outcome is None:
            raise Exception(
                f"{outcome_file} is not a valid Orc outcome file: 'outcome' node not found"
            )
        if not isinstance(outcome, dict):
            raise Exception(
                f"{outcome_file} is not a valid Orc outcome file: 'outcome' node must be an object"
            )

        id = outcome.get("id", None)
        if id:
            id = str(id).removeprefix("{").removesuffix("}")
        else:
            id = str(uuid.uuid4())

        computer_name = outcome.get("computer_name", None)
        if computer_name is None:
            pattern = re.compile(
                ".+_(WorkStation|Server|DomainController)_(?P<machine_name>.+)_.+.json"
            )
            matched = pattern.match(Path(outcome_file).name)
            if matched and "machine_name" in pattern.groupindex.keys():
                computer_name = matched.group("machine_name")
            else:
                computer_name = Path(outcome_file).stem

        start_date = outcome.get("start", None)
        if start_date is None:
            timestamp = datetime.now(timezone.utc)
        else:
            timestamp = dateutil.parser.isoparse(start_date).replace(tzinfo=timezone.utc)

        archives: List[str] = []
        command_set = outcome.get("command_set", None)
        if not isinstance(command_set, list):
            raise Exception(
                f"{outcome_file} is not a valid Orc outcome file: 'command_set' node must be a list"
            )

        path = Path(outcome_file).parent

        for command in command_set:
            if not isinstance(command, dict):
                raise Exception(
                    f"{outcome_file} is not a valid Orc outcome file: command entry must be an object"
                )
            archive = command.get("archive", None)
            if not isinstance(archive, dict):
                raise Exception(
                    f"{outcome_file} is not a valid Orc outcome file: command does not contains the 'archive' parameter "
                )
            archive_name = archive.get("name", None)
            if not isinstance(archive_name, str) or not archive_name.strip():
                raise Exception(
                    f"{outcome_file} is not a valid Orc outcome file: archive name is empty"
                )
            archive_name = archive_name.strip()
            archive_path = str(path / archive_name)
            archives.append(archive_path)
    return OrcOutcome(id, computer_name, timestamp, None, archives)
