"""Read bounded ESE headers for offline recovery preflight."""

from contextlib import nullcontext
from dataclasses import dataclass
from os import fstat
from pathlib import Path
from struct import iter_unpack, unpack_from
from typing import BinaryIO


# Microsoft ESE DBFILEHDR (daedef.hxx), LGFILEHDR and CHECKPOINT (log.hxx).
_MAGIC = b"\xef\xcd\xab\x89"
_HEADER_SIZE = 4096
_DATABASE_PAGE_SIZES = (2048, 4096, 8192, 16384, 32768)
_DATABASE_PAGE_SIZE_OFFSET = 236
_FILE_TYPE_OFFSET = 667
_DATABASE_FILE_TYPE = 1
_LOG_FILE_TYPE = 3
_CHECKPOINT_FILE_TYPE = 4
_UNKNOWN_FILE_TYPE = 0  # Before ESE wrote the common file-type field.


@dataclass(frozen=True)
class EseDatabaseHeader:
    state: int
    database_signature: bytes
    log_signature: bytes
    min_generation: int
    max_generation: int
    max_committed_generation: int = 0
    page_size: int = 4096


@dataclass(frozen=True)
class EseLogHeader:
    log_signature: bytes
    generation: int
    created: bytes
    previous_created: bytes
    page_size: int = 4096


@dataclass(frozen=True)
class EseCheckpointHeader:
    log_signature: bytes
    generation: int


def _checksum_matches(header: bytes) -> bool:
    # ESE uses the original XOR checksum for these headers, even with ECC data pages.
    checksum = 0x89ABCDEF
    for (word,) in iter_unpack("<I", memoryview(header)[4:]):
        checksum ^= word
    return checksum == unpack_from("<I", header)[0]


def _has_file_type(header: bytes, expected_type: int) -> bool:
    (file_type,) = unpack_from("<I", header, _FILE_TYPE_OFFSET)
    return file_type in (_UNKNOWN_FILE_TYPE, expected_type)


def _validated_database_page(stream: BinaryIO, offset: int) -> tuple[bool, bytes]:
    stream.seek(offset)
    prefix = stream.read(_DATABASE_PAGE_SIZE_OFFSET + 4)
    if prefix[4:8] != _MAGIC:
        return False, b""
    if len(prefix) < _DATABASE_PAGE_SIZE_OFFSET + 4:
        return True, b""
    (stored_page_size,) = unpack_from("<I", prefix, _DATABASE_PAGE_SIZE_OFFSET)
    page_size = stored_page_size or _HEADER_SIZE
    if page_size not in _DATABASE_PAGE_SIZES or (offset and offset != page_size):
        return True, b""
    page = prefix + stream.read(page_size - len(prefix))
    if len(page) == page_size and _checksum_matches(page):
        return True, page
    return True, b""


def read_database_header(
    path: Path, *, stream: BinaryIO | None = None
) -> EseDatabaseHeader | None:
    """Use a checksummed database header, falling back to the shadow after a torn write."""
    with nullcontext(stream) if stream is not None else path.open("rb") as source:
        found_magic, page = _validated_database_page(source, 0)
        if not page:
            for offset in _DATABASE_PAGE_SIZES:
                shadow_magic, page = _validated_database_page(source, offset)
                found_magic = found_magic or shadow_magic
                if page:
                    break
        if not found_magic:
            return None
        if not page or fstat(source.fileno()).st_size < 2 * len(page):
            raise ValueError(f"Invalid or truncated ESE database header in {path}")

    if unpack_from("<I", page, 12)[0] or not _has_file_type(page, _DATABASE_FILE_TYPE):
        raise ValueError(f"Invalid ESE database file type in {path}")
    (state,) = unpack_from("<I", page, 52)
    database_signature = page[24:52]
    min_generation, max_generation = unpack_from("<ii", page, 296)
    (max_committed_generation,) = unpack_from("<i", page, 416)
    if (
        state not in range(1, 9)
        or not any(database_signature)
        or min(min_generation, max_generation, max_committed_generation) < 0
    ):
        raise ValueError(
            f"Invalid ESE database state, signature, or generation in {path}"
        )
    return EseDatabaseHeader(
        state,
        database_signature,
        page[108:136],
        min_generation,
        max_generation,
        max_committed_generation,
        len(page),
    )


def read_log_header(path: Path) -> EseLogHeader:
    """Read a complete log header and confirm the declared file length."""
    with path.open("rb") as stream:
        page = stream.read(_HEADER_SIZE)
        file_size = fstat(stream.fileno()).st_size

    if (
        len(page) != _HEADER_SIZE
        or not _checksum_matches(page)
        or not _has_file_type(page, _LOG_FILE_TYPE)
    ):
        raise ValueError(f"Invalid ESE log header in {path}")
    generation, sector_size, header_sectors, total_sectors, page_size = unpack_from(
        "<i4H", page, 4
    )
    log_signature = page[44:72]
    page_size = page_size or _HEADER_SIZE
    if (
        generation <= 0
        or not any(log_signature)
        or page_size not in _DATABASE_PAGE_SIZES
        or sector_size < 512
        or sector_size * header_sectors != _HEADER_SIZE
        or total_sectors <= header_sectors
        or sector_size * total_sectors != file_size
    ):
        raise ValueError(f"Invalid ESE log generation, signature, or size in {path}")
    return EseLogHeader(log_signature, generation, page[16:24], page[24:32], page_size)


def read_checkpoint(path: Path) -> EseCheckpointHeader:
    """Read the checkpoint position and stream signature from a checksummed copy."""
    with path.open("rb") as stream:
        for _ in range(2):
            page = stream.read(_HEADER_SIZE)
            if len(page) == _HEADER_SIZE and _checksum_matches(page):
                break
        else:
            raise ValueError(f"Invalid ESE checkpoint checksum in {path}")

    (generation,) = unpack_from("<i", page, 16)
    log_signature = page[20:48]
    if (
        not _has_file_type(page, _CHECKPOINT_FILE_TYPE)
        or generation <= 0
        or not any(log_signature)
    ):
        raise ValueError(f"Invalid ESE checkpoint header in {path}")
    return EseCheckpointHeader(log_signature, generation)
