#!/usr/bin/env python3
"""Read STM32 SRAM contents via ESP32 bridge without disturbing existing RAM data.
Flashes a tiny register-level dumper (only touches Flash and high stack RAM above 0x20004C00)
that transmits [address, bytes...] in COBS MSG_FAULT_EVENT frames repeatedly.
"""
from __future__ import annotations
import argparse
import os
import struct
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
TMP = ROOT / "artifacts" / "tmp" / "ramreader"
TMP.mkdir(parents=True, exist_ok=True)
os.environ["TEMP"] = str(TMP)
os.environ["TMP"] = str(TMP)
BIN = Path(r"E:\tools\arm-gnu\xpack-arm-none-eabi-gcc-13.3.1-1.1\bin")


def read_ram(addr: int, nbytes: int, node: int = 1, chunk_bytes: int = 24) -> bytes:
    c_src = f"""
#include <stdint.h>
#define RCC_APB2ENR (*(volatile uint32_t*)0x40021018u)
#define GPIOA_CRH (*(volatile uint32_t*)0x40010804u)
#define USART1_SR (*(volatile uint32_t*)0x40013800u)
#define USART1_DR (*(volatile uint32_t*)0x40013804u)
#define USART1_BRR (*(volatile uint32_t*)0x40013808u)
#define USART1_CR1 (*(volatile uint32_t*)0x4001380Cu)
void reset_handler(void);
void default_h(void) {{ for(;;){{}} }}
__attribute__((section(".isr_vector"))) const void* vectors[16] = {{
    (void*)0x20005000u, (void*)reset_handler, (void*)default_h, (void*)default_h,
    (void*)default_h, (void*)default_h, (void*)default_h, 0, 0, 0, 0,
    (void*)default_h, (void*)default_h, 0, (void*)default_h, (void*)default_h
}};
static uint16_t crc16(const uint8_t *d, int n) {{
    uint16_t c = 0xFFFF;
    for (int i = 0; i < n; i++) {{ c ^= (uint16_t)(d[i]<<8); for(int b=0;b<8;b++) c = (c&0x8000)?((c<<1)^0x1021):(c<<1); }}
    return c;
}}
static void putc1(uint8_t c) {{ while(!(USART1_SR & (1u<<7))){{}} USART1_DR = c; }}
static void send_pkt(int idx, uint32_t base_addr, const uint8_t *pl) {{
    uint8_t inner[48], cobs[56];
    int plen = {chunk_bytes} + 6;
    int total = 10 + plen + 2;
    inner[0]=0x54; inner[1]=0x4C; inner[2]=1; inner[3]=2; inner[4]=1; inner[5]=0x11;
    inner[6]=idx&0xFF; inner[7]=(idx>>8)&0xFF; inner[8]=plen&0xFF; inner[9]=0;
    inner[10]=idx&0xFF; inner[11]=0xEE;
    inner[12]=base_addr&0xFF; inner[13]=(base_addr>>8)&0xFF; inner[14]=(base_addr>>16)&0xFF; inner[15]=(base_addr>>24)&0xFF;
    for (int i=0;i<{chunk_bytes};i++) inner[16+i]=pl[i];
    uint16_t crc = crc16(inner, 10+plen);
    inner[10+plen]=crc&0xFF; inner[11+plen]=crc>>8;
    int ci=0, cl=1, w=1;
    for (int r=0;r<total;r++) {{
        if (inner[r]==0) {{ cobs[ci]=cl; cl=1; ci=w++; }}
        else {{ cobs[w++]=inner[r]; cl++; if(cl==0xFF){{cobs[ci]=cl; cl=1; ci=w++;}} }}
    }}
    cobs[ci]=cl;
    for (int i=0;i<w;i++) putc1(cobs[i]);
    putc1(0);
}}
void reset_handler(void) {{
    RCC_APB2ENR = (1u<<0)|(1u<<2)|(1u<<14);
    GPIOA_CRH = (GPIOA_CRH & ~(0xFu<<4)) | (0xBu<<4);
    USART1_BRR = (8000000u + 57600u)/115200u;  /* 115200 exact on HSI 8MHz */
    USART1_CR1 = (1u<<13)|(1u<<3);
    /* Copy up to 1024 bytes from requested RAM address into local buffer before loop */
    uint8_t local[{nbytes + 16}];
    volatile const uint8_t *src = (volatile const uint8_t*)0x{addr:08X}u;
    for (int i=0;i<{nbytes};i++) local[i] = src[i];
    for (;;) {{
        for (int k=0; k<{nbytes}; k+={chunk_bytes}) {{
            send_pkt(k/{chunk_bytes}, 0x{addr:08X}u + k, local + k);
            for (volatile uint32_t d=30000; d>0; d--) __asm volatile("nop");
        }}
        for (volatile uint32_t d=800000; d>0; d--) __asm volatile("nop");
    }}
}}
"""
    ld_src = """ENTRY(reset_handler)
MEMORY { FLASH (rx) : ORIGIN = 0x08000000, LENGTH = 60K }
SECTIONS { .isr_vector : { KEEP(*(.isr_vector)) } > FLASH
           .text : { *(.text*) *(.rodata*) } > FLASH }
"""
    (TMP / "r.c").write_text(c_src, encoding="ascii")
    (TMP / "r.ld").write_text(ld_src, encoding="ascii")
    subprocess.run([str(BIN / "arm-none-eabi-gcc.exe"), "-mcpu=cortex-m3", "-mthumb", "-Os", "-nostdlib", "-ffreestanding",
                    "-T", str(TMP / "r.ld"), str(TMP / "r.c"), "-o", str(TMP / "r.elf")], check=True, capture_output=True)
    subprocess.run([str(BIN / "arm-none-eabi-objcopy.exe"), "-O", "binary", str(TMP / "r.elf"), str(TMP / "r.bin")], check=True)

    from tools.esp_bridge import BridgeClient
    from compiler import constants as C

    bc = BridgeClient(port="COM7")
    bc.connect()
    try:
        bc.request(C.ADDR_ESP32, C.BR_SET_APP_BAUD, struct.pack("<I", 115200), expected_types={C.MSG_ACK}, timeout_s=2.0)
        rd = bc.flash_stm32(node, (TMP / "r.bin").read_bytes(), opts=0x01)
        if rd.get("status") != 0:
            raise RuntimeError(f"RAM reader flash failed: {rd}")
        got: dict[int, bytes] = {}
        deadline = time.time() + 4.0
        while time.time() < deadline and len(got) * chunk_bytes < nbytes:
            try:
                f = bc.rx_queue.get(timeout=0.3)
            except Exception:
                continue
            if f.msg_type == C.MSG_FAULT_EVENT and len(f.payload) >= 16 and f.payload[1] == 0xEE:
                idx = f.payload[0]
                got[idx] = f.payload[6:6 + chunk_bytes]
        raw = bytearray()
        for k in range((nbytes + chunk_bytes - 1) // chunk_bytes):
            raw.extend(got.get(k, b"\x00" * chunk_bytes))
        return bytes(raw[:nbytes])
    finally:
        bc.close()


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--addr", required=True)
    ap.add_argument("--len", type=int, default=64)
    ap.add_argument("--node", type=int, default=1)
    a = ap.parse_args()
    b = read_ram(int(a.addr, 16), a.len, a.node)
    for off in range(0, len(b), 16):
        print(f"0x{int(a.addr,16)+off:08X}: {b[off:off+16].hex(' ')}")
