"""Pytest tests for wire/frame.py and wire/package.py (no hardware required)."""
from __future__ import annotations

import random
import struct
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from compiler import constants as C
from wire.frame import (
    FrameStreamParser, cobs_decode, cobs_encode, crc16_ccitt_false, encode_frame, pack_inner,
)
from wire.package import (
    build_and_sign_package, crc32_ieee, pack_flash_record, unpack_pkg_header, verify_package,
)


def test_crc_vectors():
    assert crc16_ccitt_false(b"123456789") == 0x29B1
    assert crc32_ieee(b"123456789") == 0xCBF43926
    assert crc32_ieee(b"") == 0


def test_cobs_random_roundtrip():
    rng = random.Random(1234)
    for _ in range(300):
        n = rng.randint(0, 600)
        data = bytes(rng.choice([0, 0, 0xFF, rng.randrange(256)]) for _ in range(n))
        enc = cobs_encode(data)
        assert b"\x00" not in enc
        assert cobs_decode(enc) == data


def test_cobs_known_edge_cases():
    assert cobs_encode(b"") == b"\x01"
    assert cobs_encode(b"\x00") == b"\x01\x01"
    assert cobs_encode(b"\x01\x02\x00\x03") == b"\x03\x01\x02\x02\x03"


def test_frame_parser_handles_split_and_noise():
    f1 = encode_frame(C.ADDR_HOST, C.ADDR_STM32_A, C.MSG_PING, 10, b"hello")
    f2 = encode_frame(C.ADDR_STM32_A, C.ADDR_HOST, C.MSG_PONG, 10, bytes(range(16)))
    p = FrameStreamParser()
    out = []
    stream = f1 + f2
    for i in range(0, len(stream), 3):
        out.extend(p.feed(stream[i: i + 3]))
    assert len(out) == 2
    assert out[0].payload == b"hello"
    assert out[1].msg_type == C.MSG_PONG

    # Inject bad CRC frame before good frame -> only good passes
    bad = bytearray(f1)
    bad[-2] ^= 0xFF  # corrupt COBS last byte -> invalid COBS or CRC
    p2 = FrameStreamParser()
    out2 = p2.feed(bytes(bad) + f1)
    assert len(out2) == 1 and out2[0].payload == b"hello"


def test_package_sign_verify_and_replay_metadata():
    body = bytes([0x00, 0x00, 0x3F])  # minimal body header init_len=0 + main=HALT
    pkg, h = build_and_sign_package(body, monotonic_seq=42, caps_read=3, caps_write=0x105, max_steps_per_tick=120)
    ok, info = verify_package(pkg, expected_target=C.NODE_A_PKG)
    assert ok
    assert info["monotonic_seq"] == 42
    assert info["body"] == body
    assert info["caps_write"] == 0x105

    # Wrong target rejected
    ok_w, why = verify_package(pkg, expected_target=C.NODE_B_PKG)
    assert not ok_w and why == "PKG_WRONG_TARGET_NODE"

    # Single bit tamper rejected
    for idx in (0, 10, 20, 70, len(pkg) - 1):
        bad = bytearray(pkg)
        bad[idx] ^= 1
        ok_b, _ = verify_package(bytes(bad))
        assert not ok_b

    # Flash page record image matches offsets
    page = pack_flash_record(0, pkg, confirmed=False)
    assert len(page) == 1024
    assert struct.unpack_from("<H", page, C.FLASH_REC_COMMIT_OFF)[0] == C.COMMIT_MAGIC
    assert struct.unpack_from("<H", page, C.FLASH_REC_CONFIRM_OFF)[0] == 0xFFFF
    assert struct.unpack_from("<I", page, C.FLASH_REC_SEQ_OFF)[0] == 42
