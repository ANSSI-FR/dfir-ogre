import os
import shutil
import struct
from functools import reduce
from operator import xor
from pathlib import Path
from unittest import TestCase

from . import TEMP_FOLDER


def registry_dirt_fixture(value: int = 42) -> tuple[bytes, bytes]:
    fixture = Path(__file__).resolve().parents[2] / "dfir-ogre-common/test_data/hive/testhive"
    primary = bytearray(fixture.read_bytes())
    struct.pack_into("<II", primary, 4, 21, 20)
    struct.pack_into("<I", primary, 0x14CC, 7)

    log = bytearray(1536)
    log[:512] = primary[:512]
    struct.pack_into("<II", log, 4, 21, 21)
    struct.pack_into("<I", log, 28, 1)
    log[512:516] = b"DIRT"
    log[516] = 1 << 2
    log[1024:] = primary[0x1400:0x1600]
    struct.pack_into("<I", log, 1024 + 0xCC, value)

    for data in (primary, log):
        checksum = reduce(xor, struct.unpack_from("<127I", data))
        checksum = {0: 1, 0xFFFFFFFF: 0xFFFFFFFE}.get(checksum, checksum)
        struct.pack_into("<I", data, 508, checksum)
    return bytes(primary), bytes(log)


class TempFolderTestCase(TestCase):
    temp_name = "hardening"

    def setUp(self):
        self.temp_folder = os.path.join(
            TEMP_FOLDER,
            self.temp_name,
            self.__class__.__name__,
            self._testMethodName,
        )
        shutil.rmtree(self.temp_folder, ignore_errors=True)
        os.makedirs(self.temp_folder, exist_ok=True)

    def tearDown(self):
        shutil.rmtree(self.temp_folder, ignore_errors=True)
