"""Single source of truth for TrustLogic ABI, bytecode, wire and storage constants."""

ABI_VERSION = 1
PKG_FORMAT_VERSION = 1
PROTO_VER = 1
SAFEVM_NAME = "SafeVM"
SLIR_NAME = "SLIR"

FLASH_BASE = 0x08000000
FLASH_SIZE = 64 * 1024
FLASH_PAGE_SIZE = 1024
APP_BASE = 0x08000000
APP_MAX_BYTES = 60 * 1024  # pages 0..59
APP_FIRST_PAGE = 0
APP_LAST_PAGE = 59
SCRIPT_NUM_PAGES = 4
SCRIPT_PAGE_SIZE = 1024
SCRIPT_PAGE_ADDRS = [0x0800F000, 0x0800F400, 0x0800F800, 0x0800FC00]

# Flash record header inside each 1 KB script page (16 bytes, little-endian)
FLASH_REC_COMMIT_OFF = 0    # u16: 0xFFFF -> 0xC0DE (last write)
FLASH_REC_CONFIRM_OFF = 2   # u16: 0xFFFF -> 0xC0F1 (after trial, virgin halfword)
FLASH_REC_SEQ_OFF = 4       # u32: monotonic_seq
FLASH_REC_LEN_OFF = 8       # u32: pkg_len (total package bytes)
FLASH_REC_CRC_OFF = 12      # u32: IEEE CRC32 of package bytes
FLASH_REC_HDR_SIZE = 16
FLASH_REC_PKG_OFF = 16
COMMIT_MAGIC = 0xC0DE
CONFIRM_MAGIC = 0xC0F1
VIRGIN_U16 = 0xFFFF

# Package: 64B header + body + 32B HMAC-SHA256 over (header || body)
PKG_MAGIC_BYTES = [0x53, 0x4C]  # 'S', 'L'
PKG_HDR_FMT = "<2sHIIHBBIIHHIII24s"
PKG_HDR_SIZE = 64
PKG_HMAC_SIZE = 32
PKG_MAX_BODY = 768
PKG_MAX_TOTAL = 64 + 768 + 32  # 864

PERIOD_CODES = [20, 50, 100, 200, 500, 1000]
PERIOD_MS_DEFAULT = 50
PERIOD_CODE_DEFAULT = 1
MAX_STEPS_PER_TICK_DEFAULT = 200
MAX_STEPS_PER_TICK_LIMIT = 2000
MAX_YIELD_MS = 60000

# (name, hex, operand_kind, stack_delta)
OPCODES = [
    ("NOP", 0x00, "none", 0),
    ("PUSH", 0x01, "svarint", 1),
    ("LD", 0x02, "uvarint", 1),
    ("ST", 0x03, "uvarint", -1),
    ("LD_IN", 0x04, "uvarint", 1),
    ("LD_FLAG", 0x05, "uvarint", 1),
    ("ADD", 0x10, "none", -1),
    ("SUB", 0x11, "none", -1),
    ("MUL", 0x12, "none", -1),
    ("DIV", 0x13, "none", -1),
    ("MOD", 0x14, "none", -1),
    ("ABS", 0x15, "none", 0),
    ("MIN", 0x16, "none", -1),
    ("MAX", 0x17, "none", -1),
    ("CLAMP", 0x18, "none", -2),
    ("LT", 0x19, "none", -1),
    ("GT", 0x1A, "none", -1),
    ("LE", 0x1B, "none", -1),
    ("GE", 0x1C, "none", -1),
    ("EQ", 0x1D, "none", -1),
    ("NE", 0x1E, "none", -1),
    ("AND", 0x1F, "none", -1),
    ("OR", 0x20, "none", -1),
    ("NOT", 0x21, "none", 0),
    ("JZ", 0x30, "svarint", -1),
    ("JNZ", 0x31, "svarint", -1),
    ("JMP", 0x32, "svarint", 0),
    ("YIELD", 0x33, "uvarint", 0),
    ("STOP", 0x3E, "none", 0),
    ("HALT", 0x3F, "none", 0),
    ("WR", 0x40, "uvarint", -1),
    ("EMIT", 0x41, "uvarint", 0),
]
OPCODE_MAP = {name: code for name, code, _, _ in OPCODES}
OPCODE_BY_HEX = {code: (name, kind, delta) for name, code, kind, delta in OPCODES}

MAX_LOCAL_VARS = 16
MAX_STACK_DEPTH = 16
IN_FIELD_COUNT = 16
FLAG_ID_COUNT = 5
WR_CAP_COUNT = 8
EMIT_CAP_BIT = 8
EMIT_MAX_EVENT_ID = 63

# Extended read-only host input registers (LD_IN fid 6..14). Original fid 0..5
# keep exact 100% backward-compatible semantics reading InputImage fields.
# Permission capability bit mapping reuses existing host input capability bits:
# acc -> bit 2, gyro -> bit 3, uptime_ms -> bit 5, pitch -> bit 0 (fid 15 reserved).
IN_EXT_ACC_X = 6
IN_EXT_ACC_Y = 7
IN_EXT_ACC_Z = 8
IN_EXT_GYRO_X = 9
IN_EXT_GYRO_Y = 10
IN_EXT_GYRO_ABS = 11
IN_EXT_LIN_ACC = 12
IN_EXT_DT_MS = 13
IN_EXT_ACC_ABS = 14

# For fid in 0..15, base input fid whose capability bit is checked:
IN_CAP_BASE_FID = [0, 1, 2, 3, 4, 5, 2, 2, 2, 3, 3, 3, 2, 5, 2, 0]
# Canonical dictionary keys used by host run_trace / reference_vm inputs:
# fid -> input dict key (for fid 0..5 keys match InputImage field names).
EXT_INPUT_DICT_KEYS = [
    "pitch_cdeg", "roll_cdeg", "acc_mg", "gyro_z_dps10", "ext_lux", "tick_ms",
    "acc_x_mg", "acc_y_mg", "acc_z_mg",
    "gyro_x_dps10", "gyro_y_dps10", "gyro_abs_dps10", "lin_acc_mg", "dt_ms", "acc_abs_mg",
    "ext_reserved_15",
]

IN_FLAG_BTN0 = 0x01
IN_FLAG_BTN1 = 0x02
IN_FLAG_MPU_OK = 0x04
IN_FLAG_MPU_STALE = 0x08
IN_FLAG_LUX_VALID = 0x10

IN_FIELD_NAMES = ["pitch_cdeg", "roll_cdeg", "acc_mg", "gyro_z_dps10", "ext_lux", "tick_ms"]
IN_FLAG_NAMES = ["btn0", "btn1_estop", "mpu_ok", "mpu_stale", "lux_valid"]
WR_FIELD_NAMES = [
    "servo1_cdeg", "servo2_cdeg", "led_on_mask", "led_blink_mask",
    "alarm_level", "event_code", "param_id", "param_value",
]

INPUT_IMAGE_FIELDS = [
    ("seq", "uint32_t", "I"),
    ("tick_ms", "uint32_t", "I"),
    ("pitch_cdeg", "int32_t", "i"),
    ("roll_cdeg", "int32_t", "i"),
    ("acc_mg", "int32_t", "i"),
    ("gyro_z_dps10", "int32_t", "i"),
    ("ext_lux", "int32_t", "i"),
    ("flags", "uint32_t", "I"),
]
OUTPUT_IMAGE_FIELDS = [
    ("servo1_cdeg", "int32_t", "i"),
    ("servo2_cdeg", "int32_t", "i"),
    ("led_on_mask", "uint32_t", "I"),
    ("led_blink_mask", "uint32_t", "I"),
    ("alarm_level", "int32_t", "i"),
    ("event_code", "uint32_t", "I"),
    ("param_id", "uint32_t", "I"),
    ("param_value", "int32_t", "i"),
]

# VM execution return codes (0..3 non-fatal, >=100 faults)
SVM_RET_OK = 0
SVM_RET_YIELDED = 1
SVM_RET_WAITING = 2
SVM_RET_DONE = 3
SVM_ERR_STEP_BUDGET = 100
SVM_ERR_DIV_ZERO = 101
SVM_ERR_STACK_OVERFLOW = 102
SVM_ERR_STACK_UNDERFLOW = 103
SVM_ERR_CAP_DENIED = 104
SVM_ERR_BAD_OPCODE = 105
SVM_ERR_PC_OUT_OF_RANGE = 106
SVM_ERR_CORRUPT_BODY = 107

# Validator result codes (0 = valid)
SVM_VAL_OK = 0
SVM_VAL_BAD_BODY_LEN = 201
SVM_VAL_BAD_OPCODE = 202
SVM_VAL_TRUNC_OPERAND = 203
SVM_VAL_VAR_RANGE = 204
SVM_VAL_IN_RANGE_OR_CAP = 205
SVM_VAL_OUT_RANGE_OR_CAP = 206
SVM_VAL_JUMP_BACKWARD = 207
SVM_VAL_JUMP_TARGET_INVALID = 208
SVM_VAL_STACK_UNDERFLOW = 209
SVM_VAL_STACK_OVERFLOW = 210
SVM_VAL_STACK_MERGE = 211
SVM_VAL_STACK_AT_YIELD = 212
SVM_VAL_STEP_BUDGET = 213
SVM_VAL_INIT_OP_FORBIDDEN = 214
SVM_VAL_NO_MAIN_CODE = 215
SVM_VAL_BAD_PKG_FIELD = 216
SVM_VAL_EXT_CAP_DENIED = 217

PARAM_NONE = 0
PARAM_TILT_WARN_CDEG = 1
PARAM_USER_REPORT = 254

SAFETY_SERVO_MIN_CDEG = 3000
SAFETY_SERVO_MAX_CDEG = 15000
SAFETY_SERVO_HOME_CDEG = 9000
SAFETY_SLEW_MAX_CDEG_PER_20MS = 300
SAFETY_COOLDOWN_MS = 500
SAFETY_PARAM_MIN_CDEG = 500
SAFETY_PARAM_MAX_CDEG = 4500
SAFETY_MPU_STALE_MS = 200

FRAME_HDR_STRUCT_FMT = "<BBBBBBHH"  # b0=0x54 'T', b1=0x4C 'L', b2=ver, b3=src, b4=dst, b5=type, seq u16, len u16
FRAME_BYTE0 = 0x54
FRAME_BYTE1 = 0x4C
MAX_PAYLOAD = 512

ADDR_HOST = 0
ADDR_ESP32 = 1
ADDR_STM32_A = 2
ADDR_STM32_B = 3
ADDR_BROADCAST = 255

NODE_A_PKG = 1
NODE_B_PKG = 2

MSG_PING = 0x01
MSG_PONG = 0x02
MSG_ACK = 0x03
MSG_NACK = 0x04
MSG_TELEMETRY = 0x10
MSG_FAULT_EVENT = 0x11
MSG_PKG_CHUNK = 0x20
MSG_PKG_STORED = 0x21
MSG_PKG_INFO_REQ = 0x22
MSG_PKG_INFO = 0x23
MSG_PKG_ACTIVATE = 0x24
MSG_PKG_CONFIRM = 0x25
MSG_PKG_ROLLBACK = 0x26
MSG_PKG_SHADOW = 0x27
MSG_USER_REPORT = 0x28
MSG_TEST_MODE = 0x30
MSG_TEST_INPUT = 0x31
MSG_VM_LOAD_RAW = 0x32
MSG_TEST_RUN = 0x33
MSG_TEST_RESULT = 0x34
MSG_SET_EXEC_MODE = 0x35
MSG_TEST_RUN_FULL = 0x36  # additive full-output batch test: [pc,n,rsv] + n*InputImage -> n*(ret4,steps2,mod1,rsv1,raw32,safe32)

BR_PING = 0x40
BR_PONG = 0x41
BR_SET_BAUD = 0x42
BR_FILE_BEGIN = 0x43
BR_FILE_CHUNK = 0x44
BR_FILE_END = 0x45
BR_FLASH_STM32 = 0x46
BR_GET_STATUS = 0x47
BR_FLASH_PROGRESS = 0x48
BR_FLASH_RESULT = 0x49
BR_SET_APP_BAUD = 0x4A
BR_NRST_NODE = 0x4D  # [target u8: 0=all,1=A,2=B][hold_ms u8] pulse NRST with BOOT0=0 (no flash erase)

ST_OK = 0
ST_ERR_UNKNOWN_TYPE = 1
ST_ERR_BAD_PARAM = 2
ST_ERR_NO_SPACE = 3
ST_ERR_TIMEOUT = 4
ST_ERR_BAD_CRC = 5
ST_ERR_BUSY = 6

BR_STAGE_SYNC = 1
BR_STAGE_ERASE = 2
BR_STAGE_WRITE = 3
BR_STAGE_VERIFY = 4
BR_STAGE_BOOT_CHECK = 5
BR_STAGE_ROLLBACK = 6
BR_STAGE_DONE = 7

TELEMETRY_FIELDS = [
    ("node", "B"), ("state", "B"), ("flags", "H"),
    ("active_seq", "I"), ("confirmed_seq", "I"), ("max_seq", "I"), ("uptime_ms", "I"),
    ("mpu_pitch_cdeg", "i"), ("mpu_roll_cdeg", "i"), ("mpu_acc_mg", "i"),
    ("out_servo1_cdeg", "i"), ("out_servo2_cdeg", "i"),
    ("out_led_mask", "I"), ("out_alarm", "i"),
    ("vm_fault_cnt", "I"), ("safety_reject_cnt", "I"), ("rollback_cnt", "I"),
    ("last_err", "H"), ("reset_cause", "H"),
]
TELEMETRY_FMT = "<" + "".join(f[1] for f in TELEMETRY_FIELDS)

FRAME_RESULT_FIELDS = [
    ("ret_code", "B"), ("safety_modified", "B"), ("steps", "H"),
    ("raw_servo1_cdeg", "i"), ("raw_led_mask", "I"),
    ("safe_servo1_cdeg", "i"), ("safe_led_mask", "I"),
]
FRAME_RESULT_FMT = "<" + "".join(f[1] for f in FRAME_RESULT_FIELDS)
TEST_RUN_MAX_FRAMES = 10
RAW_FUZZ_MAX_BODY = 440

BR_FLASH_RESULT_FIELDS = [
    ("status", "B"), ("stage_done", "B"), ("node", "B"), ("rollback_done", "B"),
    ("sync_ms", "I"), ("erase_ms", "I"), ("write_ms", "I"), ("verify_ms", "I"),
    ("boot_check_ms", "I"), ("total_ms", "I"), ("reserved", "I"),
]
BR_FLASH_RESULT_FMT = "<" + "".join(f[1] for f in BR_FLASH_RESULT_FIELDS)

# Fixed 32-byte development/test key: bytes 1..32
DEFAULT_DEV_HMAC_KEY_HEX = bytes(range(1, 33)).hex()
