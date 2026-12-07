"""Shared identifiers from GetThis metadata and encoded sample names."""

import re


_GETTHIS_MEMBER = re.compile(
    r"(?P<volume>[0-9a-f]+)_[0-9a-f]+_[0-9a-f]+_[0-9]+_.+_"
    r"\{(?P<snapshot>[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12})\}\.data"
)


def getthis_member_identifiers(name: str) -> tuple[str, str] | None:
    encoded = _GETTHIS_MEMBER.fullmatch(name.casefold())
    if encoded:
        return normalize_volume(encoded["volume"]), encoded["snapshot"]
    return None


def normalize_snapshot(value: str | None) -> str:
    return (value or "").strip("{}").casefold()


def normalize_volume(value: str | None) -> str:
    hex_volume = (value or "").casefold().removeprefix("0x")
    return hex_volume.lstrip("0") or ("0" if hex_volume else "")
