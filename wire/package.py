"""Package header packing, HMAC-SHA256 signing and verification, flash record codec."""
from __future__ import annotations

import hashlib
import hmac
import zlib
from pathlib import Path

from compiler import constants as C


def crc32_ieee(data: bytes) -> int:
    return zlib.crc32(data) & 0xFFFFFFFF


def load_hmac_key(env_file: str | Path | None = None) -> bytes:
    import os
    key_hex = os.environ.get("TRUSTLOGIC_HMAC_KEY_HEX", "").strip()
    if not key_hex and env_file and Path(env_file).exists():
        for line in Path(env_file).read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line.startswith("TRUSTLOGIC_HMAC_KEY_HEX="):
                key_hex = line.split("=", 1)[1].strip().strip('"').strip("'")
                break
    if not key_hex:
        key_hex = C.DEFAULT_DEV_HMAC_KEY_HEX
    key = bytes.fromhex(key_hex)
    if len(key) != 32:
        raise ValueError("HMAC key must be 32 bytes (64 hex chars)")
    return key


def pack_pkg_header(
    *,
    monotonic_seq: int,
    parent_seq: int = 0,
    target_node: int = C.NODE_A_PKG,
    period_code: int = C.PERIOD_CODE_DEFAULT,
    caps_read: int = 0,
    caps_write: int = 0,
    body_len: int = 0,
    max_steps_per_tick: int = C.MAX_STEPS_PER_TICK_DEFAULT,
    body_crc32: int = 0,
    template_id: int = 0,
    flags: int = 0,
) -> bytes:
    return C.PKG_HDR_STRUCT.pack(
        bytes(C.PKG_MAGIC_BYTES),
        C.PKG_FORMAT_VERSION,
        monotonic_seq & 0xFFFFFFFF,
        parent_seq & 0xFFFFFFFF,
        C.ABI_VERSION,
        target_node,
        period_code,
        caps_read & 0xFFFFFFFF,
        caps_write & 0xFFFFFFFF,
        body_len,
        max_steps_per_tick,
        body_crc32 & 0xFFFFFFFF,
        template_id & 0xFFFFFFFF,
        flags & 0xFFFFFFFF,
        b"\x00" * 24,
    )


def unpack_pkg_header(hdr_bytes: bytes) -> dict:
    if len(hdr_bytes) < C.PKG_HDR_SIZE:
        raise ValueError("header too short")
    magic, fmt_ver, seq, parent, abi, node, pcode, cr, cw, blen, msteps, bcrc, tid, flags, _res = C.PKG_HDR_STRUCT.unpack(
        hdr_bytes[: C.PKG_HDR_SIZE]
    )
    if list(magic) != C.PKG_MAGIC_BYTES:
        raise ValueError("bad package magic")
    return {
        "format_ver": fmt_ver,
        "monotonic_seq": seq,
        "parent_seq": parent,
        "abi_version": abi,
        "target_node": node,
        "period_code": pcode,
        "period_ms": C.PERIOD_CODES[pcode] if 0 <= pcode < len(C.PERIOD_CODES) else None,
        "caps_read": cr,
        "caps_write": cw,
        "body_len": blen,
        "max_steps_per_tick": msteps,
        "body_crc32": bcrc,
        "template_id": tid,
        "flags": flags,
    }


def build_and_sign_package(
    body: bytes,
    *,
    monotonic_seq: int,
    caps_read: int,
    caps_write: int,
    max_steps_per_tick: int = C.MAX_STEPS_PER_TICK_DEFAULT,
    target_node: int = C.NODE_A_PKG,
    period_code: int = C.PERIOD_CODE_DEFAULT,
    parent_seq: int = 0,
    template_id: int = 0,
    flags: int = 0,
    key: bytes | None = None,
) -> tuple[bytes, dict]:
    if len(body) > C.PKG_MAX_BODY:
        raise ValueError(f"body too large: {len(body)} > {C.PKG_MAX_BODY}")
    bcrc = crc32_ieee(body)
    hdr = pack_pkg_header(
        monotonic_seq=monotonic_seq,
        parent_seq=parent_seq,
        target_node=target_node,
        period_code=period_code,
        caps_read=caps_read,
        caps_write=caps_write,
        body_len=len(body),
        max_steps_per_tick=max_steps_per_tick,
        body_crc32=bcrc,
        template_id=template_id,
        flags=flags,
    )
    k = key if key is not None else load_hmac_key()
    sig = hmac.new(k, hdr + body, hashlib.sha256).digest()
    pkg = hdr + body + sig
    hinfo = unpack_pkg_header(hdr)
    return pkg, hinfo


def verify_package(pkg: bytes, *, key: bytes | None = None, expected_target: int | None = None) -> tuple[bool, dict | str]:
    if len(pkg) < C.PKG_HDR_SIZE + C.PKG_HMAC_SIZE:
        return False, "PKG_TOO_SHORT"
    try:
        hdr = unpack_pkg_header(pkg[: C.PKG_HDR_SIZE])
    except ValueError as e:
        return False, str(e)
    blen = hdr["body_len"]
    if blen > C.PKG_MAX_BODY or len(pkg) != C.PKG_HDR_SIZE + blen + C.PKG_HMAC_SIZE:
        return False, "PKG_LEN_MISMATCH"
    if hdr["format_ver"] != C.PKG_FORMAT_VERSION or hdr["abi_version"] != C.ABI_VERSION:
        return False, "PKG_ABI_MISMATCH"
    if hdr["period_code"] >= len(C.PERIOD_CODES):
        return False, "PKG_BAD_PERIOD_CODE"
    if not (1 <= hdr["max_steps_per_tick"] <= C.MAX_STEPS_PER_TICK_LIMIT):
        return False, "PKG_BAD_STEPS_BUDGET"
    if hdr["target_node"] not in (C.NODE_A_PKG, C.NODE_B_PKG):
        return False, "PKG_BAD_NODE"
    if expected_target is not None and hdr["target_node"] != expected_target:
        return False, "PKG_WRONG_TARGET_NODE"
    body = pkg[C.PKG_HDR_SIZE : C.PKG_HDR_SIZE + blen]
    if crc32_ieee(body) != hdr["body_crc32"]:
        return False, "PKG_BODY_CRC_FAIL"
    sig = pkg[-C.PKG_HMAC_SIZE:]
    k = key if key is not None else load_hmac_key()
    want = hmac.new(k, pkg[: C.PKG_HDR_SIZE + blen], hashlib.sha256).digest()
    if not hmac.compare_digest(sig, want):
        return False, "PKG_HMAC_FAIL"
    hdr["body"] = body
    return True, hdr


def pack_flash_record(page_slot_idx: int, pkg: bytes, confirmed: bool = False, committed: bool = True) -> bytes:
    """Build in-RAM byte image of a 1 KB flash page after programming operations (test helper)."""
    if len(pkg) > C.PKG_MAX_TOTAL:
        raise ValueError("pkg exceeds script page capacity")
    page = bytearray(b"\xff" * C.FLASH_PAGE_SIZE)
    struct_pack_into = __import__("struct").pack_into
    seq = unpack_pkg_header(pkg[:64])["monotonic_seq"]
    struct_pack_into("<H", page, C.FLASH_REC_COMMIT_OFF, C.COMMIT_MAGIC if committed else 0xFFFF)
    struct_pack_into("<H", page, C.FLASH_REC_CONFIRM_OFF, C.CONFIRM_MAGIC if confirmed else 0xFFFF)
    struct_pack_into("<I", page, C.FLASH_REC_SEQ_OFF, seq)
    struct_pack_into("<I", page, C.FLASH_REC_LEN_OFF, len(pkg))
    struct_pack_into("<I", page, C.FLASH_REC_CRC_OFF, crc32_ieee(pkg))
    page[C.FLASH_REC_PKG_OFF : C.FLASH_REC_PKG_OFF + len(pkg)] = pkg
    return bytes(page)
