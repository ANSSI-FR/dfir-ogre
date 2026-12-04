from pathlib import Path
from struct import pack_into
from tempfile import TemporaryDirectory
from unittest import TestCase

from ogre import ese_headers


DATABASE_SIGNATURE = bytes(range(1, 29))
LOG_SIGNATURE = bytes(range(31, 59))
CREATED = bytes.fromhex("002d0c19037d9b04")
PREVIOUS_CREATED = bytes.fromhex("002c0b19037d3706")


def _checksum(header):
    value = 0x89ABCDEF
    for offset in range(4, len(header), 4):
        value ^= int.from_bytes(header[offset : offset + 4], "little")
    pack_into("<I", header, 0, value)


def _database_page(
    page_size=16384, *, state=2, file_type=1, bounds=(5, 6), committed=8
):
    header = bytearray(page_size or 4096)
    pack_into("<II", header, 4, 0x89ABCDEF, 0x620)
    header[24:52] = DATABASE_SIGNATURE
    pack_into("<I", header, 52, state)
    header[108:136] = LOG_SIGNATURE
    pack_into("<I", header, 236, page_size)
    pack_into("<ii", header, 296, *bounds)
    pack_into("<i", header, 416, committed)
    pack_into("<I", header, 667, file_type)
    _checksum(header)
    return header


def _log_page(*, file_type=3, generation=92, sectors=16):
    header = bytearray(4096)
    pack_into("<i4H", header, 4, generation, 4096, 1, sectors, 4096)
    header[16:24] = CREATED
    header[24:32] = PREVIOUS_CREATED
    pack_into("<III", header, 32, 8, 4000, 90)
    header[44:72] = LOG_SIGNATURE
    pack_into("<I", header, 667, file_type)
    _checksum(header)
    return header


def _checkpoint_page(*, generation=92, file_type=4):
    header = bytearray(4096)
    pack_into("<HHi", header, 4, 0, 2, 20)
    pack_into("<HHi", header, 12, 0, 6, generation)
    header[20:48] = LOG_SIGNATURE
    pack_into("<I", header, 667, file_type)
    _checksum(header)
    return header


class TestEseHeaders(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "sample"

    def test_database_reads_distinct_required_and_committed_bounds(self):
        page = _database_page()
        self.path.write_bytes(page * 2 + bytes(len(page)))

        header = ese_headers.read_database_header(self.path)

        self.assertEqual(header.state, 2)
        self.assertEqual(header.database_signature, DATABASE_SIGNATURE)
        self.assertEqual(header.log_signature, LOG_SIGNATURE)
        self.assertEqual((header.min_generation, header.max_generation), (5, 6))
        self.assertEqual(header.max_committed_generation, 8)
        self.assertEqual(header.page_size, 16384)

    def test_legacy_clean_database_uses_default_page_size(self):
        page = _database_page(0, state=3, file_type=0, bounds=(0, 0), committed=0)
        self.path.write_bytes(page * 2 + bytes(len(page)))

        header = ese_headers.read_database_header(self.path)

        self.assertEqual(header.state, 3)
        self.assertEqual(header.page_size, 4096)

    def test_database_reads_shadow_page_when_primary_checksum_or_magic_is_damaged(self):
        shadow = _database_page(32768)
        for offset in (2049, 4):
            with self.subTest(offset=offset):
                primary = shadow.copy()
                primary[offset] ^= 1
                self.path.write_bytes(primary + shadow + bytes(len(shadow)))

                header = ese_headers.read_database_header(self.path)

                self.assertEqual(header.state, 2)
                self.assertEqual(header.page_size, 32768)

    def test_database_distinguishes_non_ese_and_malformed_ese(self):
        self.path.write_bytes(b"not an ESE database")
        self.assertIsNone(ese_headers.read_database_header(self.path))

        page = _database_page()
        invalid_checksum = page.copy()
        invalid_checksum[8192] ^= 1
        for malformed in (
            page[:700],
            invalid_checksum * 2 + bytes(len(page)),
            _database_page(file_type=2) * 2 + bytes(len(page)),
        ):
            with self.subTest(size=len(malformed), file_type=malformed[667]):
                self.path.write_bytes(malformed)
                with self.assertRaises(ValueError):
                    ese_headers.read_database_header(self.path)

    def test_database_propagates_io_errors(self):
        with self.assertRaises(FileNotFoundError):
            ese_headers.read_database_header(self.path)

    def test_log_reads_generation_signature_and_chain_times(self):
        self.path.write_bytes(_log_page() + bytes(61440))

        header = ese_headers.read_log_header(self.path)

        self.assertEqual(header.generation, 92)
        self.assertEqual(header.log_signature, LOG_SIGNATURE)
        self.assertEqual(header.created, CREATED)
        self.assertEqual(header.previous_created, PREVIOUS_CREATED)
        self.assertEqual(header.page_size, 4096)

    def test_log_rejects_bad_checksum_invalid_type_and_truncation(self):
        invalid_checksum = _log_page()
        invalid_checksum[4095] ^= 1
        for malformed in (
            invalid_checksum + bytes(61440),
            _log_page(file_type=7) + bytes(61440),
            _log_page(generation=-1) + bytes(61440),
            _log_page(),
        ):
            with self.subTest(size=len(malformed), file_type=malformed[667]):
                self.path.write_bytes(malformed)
                with self.assertRaises(ValueError):
                    ese_headers.read_log_header(self.path)

    def test_checkpoint_reads_actual_checkpoint_generation_from_shadow(self):
        shadow = _checkpoint_page()
        primary = shadow.copy()
        primary[4095] ^= 1
        self.path.write_bytes(primary + shadow)

        header = ese_headers.read_checkpoint(self.path)

        self.assertEqual(header.generation, 92)
        self.assertEqual(header.log_signature, LOG_SIGNATURE)

    def test_checkpoint_rejects_bad_checksum_type_and_generation(self):
        invalid_checksum = _checkpoint_page()
        invalid_checksum[4095] ^= 1
        for page in (
            invalid_checksum,
            _checkpoint_page(file_type=3),
            _checkpoint_page(generation=0),
        ):
            with self.subTest(file_type=page[667], generation=page[16]):
                self.path.write_bytes(page * 2)
                with self.assertRaises(ValueError):
                    ese_headers.read_checkpoint(self.path)
