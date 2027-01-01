"""Python reference COBS + CRC16-CCITT-FALSE + inner frame codec for TrustLogic."""
from __future__ import annotations

import struct
from dataclasses import dataclass

from compiler.constants import (
    FRAME_BYTE0, FRAME_BYTE1, MAX_PAYLOAD, PROTO_VER, FRAME_HDR_STRUCT,
)


def cobs_encode(data: bytes) -> bytes:
    out = bytearray()
    code_index = 0
    out.append(0)
    code = 1
    for b in data:
        if b == 0:
            out[code_index] = code
            code = 1
            code_index = len(out)
            out.append(0)
        else:
            out.append(b)
            code += 1
            if code == 0xFF:
                out[code_index] = code
                code = 1
                code_index = len(out)
                out.append(0)
    out[code_index] = code
    return bytes(out)


def cobs_decode(data: bytes) -> bytes:
    if not data:
        raise ValueError("empty cobs block")
    out = bytearray()
    i = 0
    while i < len(data):
        code = data[i]
        if code == 0:
            raise ValueError("zero byte inside cobs block")
        i += 1
        end = i + code - 1
        if end > len(data):
            raise ValueError("cobs block overrun")
        out.extend(data[i:end])
        i = end
        if code != 0xFF and i < len(data):
            out.append(0)
    return bytes(out)


def crc16_ccitt_false(data: bytes) -> int:
    crc = 0xFFFF
    for b in data:
        crc ^= (b << 8)
        for _ in range(8):
            if crc & 0x8000:
                crc = ((crc << 1) ^ 0x1021) & 0xFFFF
            else:
                crc = (crc << 1) & 0xFFFF
    return crc


def pack_inner(src: int, dst: int, msg_type: int, seq: int, payload: bytes = b"") -> bytes:
    if len(payload) > MAX_PAYLOAD:
        raise ValueError(f"payload too long: {len(payload)} > {MAX_PAYLOAD}")
    hdr = FRAME_HDR_STRUCT.pack(FRAME_BYTE0, FRAME_BYTE1, PROTO_VER, src, dst, msg_type, seq & 0xFFFF, len(payload))
    body = hdr + payload
    crc = crc16_ccitt_false(body)
    return body + struct.pack("<H", crc)


def encode_frame(src: int, dst: int, msg_type: int, seq: int, payload: bytes = b"") -> bytes:
    return cobs_encode(pack_inner(src, dst, msg_type, seq, payload)) + b"\x00"


@dataclass
class Frame:
    src: int
    dst: int
    msg_type: int
    seq: int
    payload: bytes
    raw_inner: bytes


class FrameStreamParser:
    """Feed arbitrary byte chunks; yields validated Frame objects and counts errors."""

    def __init__(self) -> None:
        self._buf = bytearray()
        self.errors = 0
        self.dropped_oversize = 0

    def feed(self, data: bytes) -> list[Frame]:
        self._buf.extend(data)
        frames: list[Frame] = []
        while True:
            idx = self._buf.find(0)
            if idx < 0:
                # Protect against unbounded garbage without delimiter
                if len(self._buf) > 1200:
                    cut = max(0, len(self._buf) - 1024)
                    del self._buf[:cut]
                    self.dropped_oversize += 1
                break
            block = bytes(self._buf[:idx])
            del self._buf[: idx + 1]
            if not block:
                continue  # consecutive delimiters are harmless
            try:
                inner = cobs_decode(block)
            except ValueError:
                self.errors += 1
                continue
            if len(inner) < 12:
                self.errors += 1
                continue
            b0, b1, ver, src, dst, mtype, seq, ln = FRAME_HDR_STRUCT.unpack(inner[:10])
            if b0 != FRAME_BYTE0 or b1 != FRAME_BYTE1:
                # Plain text log line or other noise: ignore quietly
                continue
            if ver != PROTO_VER or ln != len(inner) - 12 or ln > MAX_PAYLOAD:
                self.errors += 1
                continue
            want_crc = struct.unpack("<H", inner[-2:])[0]
            got_crc = crc16_ccitt_false(inner[:-2])
            if want_crc != got_crc:
                self.errors += 1
                continue
            frames.append(Frame(src=src, dst=dst, msg_type=mtype, seq=seq, payload=inner[10:-2], raw_inner=inner))
        return frames
