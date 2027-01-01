# TrustLogic STM32F103C8T6 node firmware (node A / node B)

Resident FreeRTOS firmware for the two Blue Pill nodes.

* Node **A** (`TRUSTLOGIC_NODE_ID=1`, wire addr `2`): MPU6050 on I2C1, buttons PA0/PA1,
  drives a servo on PA8 (TIM1_CH1, 50 Hz) and two LEDs, forwards every input snapshot to
  node B over USART3.
* Node **B** (`TRUSTLOGIC_NODE_ID=2`, wire addr `3`): no IMU; mirrors node A's snapshot
  (stale after 500 ms), buttons PB1/PB0, can run an independent *shadow* SafeVM for
  co-verification without touching the physical outputs.

Both nodes speak the frozen COBS + CRC16 protocol from `spec/wire_and_semantics.md`
over USART1 (460800 8N1) to the ESP32 bridge.

## Layout

```
stm32/
  app/                    firmware sources (ASCII, -Werror clean)
    main.c                boot flow, FreeRTOS hooks
    board.c/.h            clock tree (HSE 8 MHz -> 72 MHz, HSI 64 MHz fallback),
                          GPIO/USART/I2C1/TIM1 PWM, UART rings
    stm32f1xx_hal_msp.c   HAL MSP: peripheral clocks + AF pins
    stm32_it.c            SysTick (HAL + FreeRTOS), USART1/3 IRQ, HardFault capture
    fault.c/.h            .noinit fault record (survives NVIC_SystemReset)
    app_config.h          node/pin/timing constants, internal MSG_PEER_INPUT
    app_state.h           shared state + cross-module API
    app_proto.h           frame sizes, TX helpers, handler prototypes
    script_store.c/.h     4-page rotation + crash-safe write transaction (host testable)
    flash_port.h          flash backend abstraction (3+1 function pointers)
    flash_port_stm32.c    STM32 HAL flash backend (halfword PGERR-safe)
    pkg_ops.c             MSG_PKG_CHUNK/INFO/ACTIVATE/CONFIRM/ROLLBACK/SHADOW
    vmtest.c              MSG_VM_LOAD_RAW / MSG_TEST_RUN (raw fuzz VM)
    proto_link.c          COBS/CRC16 framing, dispatch, TX queue, telemetry, APP_HELLO
    tasks_sensor.c        50 Hz MPU6050 / button debounce / peer snapshot publish
    tasks_control.c       20 ms base tick: VM (or C hook) -> Safety Kernel -> outputs
    tasks_comm.c          5 ms poll loop: RX dispatch, TX flush, housekeeping
    user_hook.h           fixed L0/L1 injection contract
    user_hook_default.c   default (safe) C hook
    safevm_compat.h       single include point for the frozen ABI header
  linker/linker.ld        FLASH 60 KiB @0x08000000, RAM 20 KiB, .noinit NOLOAD
  tests_host/             MinGW host power-loss tests for script_store.c
  build_firmware.py       one-shot cross-build driver (Python, no CMake needed)
  link_user_hook.py       ~0.3 s relink with a different user_hook.c
  emit_metrics.py         writes artifacts/metrics/stm32_build.json
  out/                    delivered app_nodeA.bin / app_nodeB.bin
```

## Build

```bat
python trustlogic\stm32\build_firmware.py                 :: both nodes, real link
python trustlogic\stm32\build_firmware.py --node 1        :: node A only
python trustlogic\stm32\build_firmware.py --stub          :: stub-link validation only
python trustlogic\stm32\tests_host\run_host_tests.py      :: MinGW power-loss tests
python trustlogic\stm32\link_user_hook.py --hook-c my_hook.c --out-bin out.bin --node 1
python trustlogic\stm32\emit_metrics.py --rebuild         :: evidence JSON
```

`build_firmware.py` compiles every object, packs `libtrustlogic_core.a` (all core
objects incl. `main.c`; the `user_hook` object and the startup object stay out of
the archive), links `startup.o + user_hook.o + lib + newlib` with
`-T linker/linker.ld`, then verifies:

* `.isr_vector` is at `0x08000000` and every probed vector points at the strong
  firmware handler (not at the CMSIS `Default_Handler`);
* no section reaches the script pages at `0x0800F000`;
* flash <= 60 KiB, RAM <= 20 KiB (target: RAM <= 18 KiB).

The strong ISR handlers live inside `libtrustlogic_core.a`, while the vendor startup
defines *weak* vector symbols, so the link passes `-Wl,-u,...` for the handlers and
`_init`/`_fini`. Without that the archive member would never be extracted and every
interrupt would land in `Default_Handler`.

## Memory budget (measured, node A / node B)

| item | A | B |
|---|---|---|
| flash (of 61440 B) | 32460 B (52.8 %) | 26340 B (42.9 %) |
| RAM (of 20480 B) | 17560 B (85.7 %) | 16776 B (81.9 %) |

RAM is dominated by `ucHeap` 6144 B (FreeRTOS heap_4), UART RX rings 2x1024 B,
Flash package staging 864 B, the two protocol frame buffers, the SafeVM validator
static workspace (~2.3 KiB from `runtime_c/src/validator.c`) and the 1 KiB MSP stack
reservation. Task stacks: sensor 1024 B, control 1024 B, comm 1536 B, idle 512 B.

## Protocol behaviour

| message | handling |
|---|---|
| `MSG_PING` | replies `MSG_PONG` (16 B `'<BBHIII'`); same frame is sent unsolicited every 500 ms for the first 15 s after boot (`APP_HELLO`) |
| `MSG_TELEMETRY` | broadcast every 200 ms (5 Hz), 64 B `TelemetryPayload`; in shadow mode the `out_*` fields carry the shadow result and `flags` bit1 marks it valid |
| `MSG_PKG_CHUNK` | sequential staging in `stage_buf[864]`, HMAC + header + body CRC + static validator before *any* flash erase; then 4-page rotation write, reply `MSG_PKG_STORED` |
| `MSG_PKG_INFO_REQ` | 56 B: 4 x 12 B slot records + `active_seq` + `max_seq` |
| `MSG_PKG_ACTIVATE` | load verified page into `active_vm`, mark trial when not confirmed |
| `MSG_PKG_CONFIRM` | program the virgin `confirm_word = 0xC0F1` halfword |
| `MSG_PKG_ROLLBACK` | back to last confirmed page (or builtin default), `MSG_FAULT_EVENT` + ACK |
| `MSG_PKG_SHADOW` | independent shadow VM fed by the same input image |
| `MSG_SET_EXEC_MODE` | 0 = SafeVM, 1 = C `user_hook` (L0/L1), `user_hook_reset()` on switch |
| `MSG_TEST_MODE` / `MSG_TEST_INPUT` | test input image replaces the sensor snapshot |
| `MSG_VM_LOAD_RAW` | raw bytecode into a *separate* `raw_vm` (optional validation), 4 B `<HH` reply |
| `MSG_TEST_RUN` | up to 10 frames through `raw_vm` (or `user_hook`), 20 B `FrameResult` each |

ACK/NACK frames echo the request `seq`; payload is the frozen 4 B
`[ack_type u8][ack_seq u16][status u8]`.

Safety rules implemented in `tasks_control.c`:

* `safety_apply()` runs on **every** 20 ms base tick, even when the VM yields,
  waits, is stopped or faults; on a VM fault the candidate output of that tick is
  discarded and the previous approved output is re-clamped.
* trial (unconfirmed) script fault -> same-tick rollback to the last confirmed page,
  `rollback_cnt++`, `MSG_FAULT_EVENT(detail=fault code)`.
* confirmed script fault 3x in a row -> builtin safe default (servos home, LED shows
  the native `tilt_warn_cdeg` whitelist parameter).
* during a flash page erase the control task parks the servo at home (`SAFE_HOLD`).
* the active and last-confirmed script pages are never erased by the rotation planner.

## Host tests

`tests_host/run_host_tests.py` compiles the *same* `app/script_store.c` with MinGW gcc
against a 64 KiB mock flash array (halfword 1->0 only, PGERR on illegal writes,
operation-granular power-cut injection) and checks rotation, crash safety, confirm
and replay behaviour. Latest run: 7851 assertions, 0 failures, 964 power-loss cut
points across 4 base layouts.
