/* Self-contained C99 self-test for the SafeVM runtime (optional, built by
 * build_host.py into safevm_tests.exe).  It exercises the C API directly
 * (without Python) so the same sources prove themselves on the target
 * compiler family (MinGW / arm-none-eabi).
 */
#include <stdio.h>
#include <string.h>

#include "crypto_mini.h"
#include "safevm.h"

static int g_checks;
static int g_fails;

#define CHECK(cond, msg)                                          \
    do {                                                          \
        g_checks++;                                               \
        if (!(cond)) {                                            \
            printf("FAIL: %s (%s:%d)\n", (msg), __FILE__, __LINE__);\
            g_fails++;                                            \
        }                                                         \
    } while (0)

static void put_uvarint(uint8_t *buf, size_t *pos, uint32_t v)
{
    *pos += svm_encode_uvarint(v, buf + *pos, 8);
}

static void put_svarint(uint8_t *buf, size_t *pos, int32_t v)
{
    *pos += svm_encode_svarint(v, buf + *pos, 8);
}

static int hex_eq(const uint8_t *got, const char *want_hex)
{
    static const char *hexd = "0123456789abcdef";
    size_t i;
    for (i = 0; i < 32; i++) {
        unsigned int hi = (unsigned int)(got[i] >> 4);
        unsigned int lo = (unsigned int)(got[i] & 0x0Fu);
        if (hexd[hi] != want_hex[i * 2] || hexd[lo] != want_hex[i * 2 + 1]) {
            return 0;
        }
    }
    return 1;
}

static void test_crypto(void)
{
    uint8_t digest[32];
    uint8_t zero = 0;

    CHECK(crc32_ieee((const uint8_t *)"123456789", 9) == 0xCBF43926u,
          "crc32 check vector 0xCBF43926");
    CHECK(crc32_ieee(&zero, 0) == 0u, "crc32 empty");

    sha256_digest((const uint8_t *)"abc", 3, digest);
    CHECK(hex_eq(digest, "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb"
                         "410ff61f20015ad"), "sha256(abc) vector");
    sha256_digest(&zero, 0, digest);
    CHECK(hex_eq(digest, "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca4"
                         "95991b7852b855"), "sha256('') vector");

    hmac_sha256((const uint8_t *)"Jefe", 4,
                (const uint8_t *)"what do ya want for nothing?", 28, digest);
    CHECK(hex_eq(digest, "5bdcc146bf60754e6a042426089575c75a003f089d2739839d"
                         "ec58b964ec3843"), "hmac-sha256 RFC4231 TC2");

    {
        const uint8_t a[4] = {1, 2, 3, 4};
        const uint8_t b[4] = {1, 2, 3, 4};
        const uint8_t c[4] = {1, 2, 3, 5};
        CHECK(const_time_eq(a, b, 4) == 1, "const_time_eq equal");
        CHECK(const_time_eq(a, c, 4) == 0, "const_time_eq different");
    }
}

static void test_varint(void)
{
    uint8_t buf[8];
    size_t n;
    size_t pos;
    uint32_t u;
    int32_t s;

    n = svm_encode_uvarint(300, buf, sizeof(buf));
    CHECK(n == 2 && buf[0] == 0xAC && buf[1] == 0x02, "uvarint 300 encoding");
    pos = 0;
    CHECK(svm_decode_uvarint(buf, n, &pos, &u) == 0 && u == 300, "uvarint 300");
    pos = 0;
    CHECK(svm_decode_uvarint(buf, 1, &pos, &u) == -1, "uvarint truncated");

    n = svm_encode_uvarint(0xFFFFFFFFu, buf, sizeof(buf));
    pos = 0;
    CHECK(svm_decode_uvarint(buf, n, &pos, &u) == 0 && u == 0xFFFFFFFFu,
          "uvarint 2^32-1 roundtrip");

    buf[0] = 0xFF;
    buf[1] = 0xFF;
    buf[2] = 0xFF;
    buf[3] = 0xFF;
    buf[4] = 0x10; /* 5th byte overflow */
    pos = 0;
    CHECK(svm_decode_uvarint(buf, 5, &pos, &u) == -1, "uvarint 5th byte overflow");

    n = svm_encode_svarint(-12345, buf, sizeof(buf));
    pos = 0;
    CHECK(svm_decode_svarint(buf, n, &pos, &s) == 0 && s == -12345,
          "svarint -12345 roundtrip");
    n = svm_encode_svarint(INT32_MIN, buf, sizeof(buf));
    pos = 0;
    CHECK(svm_decode_svarint(buf, n, &pos, &s) == 0 && s == INT32_MIN,
          "svarint INT32_MIN roundtrip");
}

static void test_vm(void)
{
    /* init: PUSH 5 ; ST 0      main: LD 0 ; PUSH 2 ; MUL ; WR 4 ; HALT */
    uint8_t body[32];
    size_t pos = 2;
    size_t init_len;
    SvmContext vm;
    InputImage in;
    OutputImage out;
    int ret;

    body[0] = 0;
    body[1] = 0;
    body[pos++] = OP_PUSH;
    put_svarint(body, &pos, 5);
    body[pos++] = OP_ST;
    put_uvarint(body, &pos, 0);
    init_len = pos - 2;
    body[0] = (uint8_t)(init_len & 0xFFu);
    body[1] = (uint8_t)((init_len >> 8) & 0xFFu);
    body[pos++] = OP_LD;
    put_uvarint(body, &pos, 0);
    body[pos++] = OP_PUSH;
    put_svarint(body, &pos, 2);
    body[pos++] = OP_MUL;
    body[pos++] = OP_WR;
    put_uvarint(body, &pos, 4);
    body[pos++] = OP_HALT;

    CHECK(safevm_validate_body(body, pos, 200, 0, 0, 0xFFFFFFFFu,
                               0xFFFFFFFFu) == SVM_VAL_OK, "validate tiny body");
    CHECK(safevm_load(&vm, body, pos, 200, 0, 0, 0xFFFFFFFFu,
                      0xFFFFFFFFu) == SVM_RET_OK, "safevm_load");
    CHECK(vm.main_len == 8, "main_len");
    CHECK(safevm_init_vars(&vm, 0) == SVM_RET_OK, "safevm_init_vars");
    CHECK(vm.vars[0] == 5, "init stored vars[0]=5");

    memset(&in, 0, sizeof(in));
    in.flags = 0x04u;
    memset(&out, 0, sizeof(out));
    ret = safevm_run_tick(&vm, &in, &out, 0);
    CHECK(ret == SVM_RET_OK, "run_tick OK");
    CHECK(out.alarm_level == 10, "alarm_level == 10");
    CHECK(vm.last_steps == 5, "last_steps == 5");

    /* stack overflow fault */
    {
        uint8_t ov[64];
        size_t p = 2;
        int i;
        SvmContext vm2;
        InputImage in2;
        OutputImage out2;
        ov[0] = 0;
        ov[1] = 0;
        for (i = 0; i < 17; i++) {
            ov[p++] = OP_PUSH;
            ov[p++] = 0x02; /* svarint 1 */
        }
        ov[p++] = OP_HALT;
        CHECK(safevm_validate_body(ov, p, 200, 0, 0, 0xFFFFFFFFu,
                                   0xFFFFFFFFu) == SVM_VAL_STACK_OVERFLOW,
              "validator stack overflow");
        CHECK(safevm_load(&vm2, ov, p, 200, 0, 0, 0xFFFFFFFFu, 0xFFFFFFFFu)
              == SVM_RET_OK, "load overflow body");
        memset(&in2, 0, sizeof(in2));
        in2.flags = 0x04u;
        memset(&out2, 0, sizeof(out2));
        CHECK(safevm_run_tick(&vm2, &in2, &out2, 0) == SVM_ERR_STACK_OVERFLOW,
              "runtime stack overflow");
        CHECK(vm2.pc == 0 && vm2.sp == 0, "fault resets pc/sp");
    }

    /* divide-by-zero fault */
    {
        uint8_t dv[16];
        size_t p = 2;
        SvmContext vm3;
        dv[0] = 0;
        dv[1] = 0;
        dv[p++] = OP_PUSH;
        dv[p++] = 0x02; /* 1 */
        dv[p++] = OP_PUSH;
        dv[p++] = 0x00; /* 0 */
        dv[p++] = OP_DIV;
        dv[p++] = OP_HALT;
        safevm_load(&vm3, dv, p, 200, 0, 1, 0xFFFFFFFFu, 0xFFFFFFFFu);
        memset(&in, 0, sizeof(in));
        memset(&out, 0, sizeof(out));
        CHECK(safevm_run_tick(&vm3, &in, &out, 0) == SVM_ERR_DIV_ZERO,
              "runtime div by zero");
    }
}

static void test_safety(void)
{
    SafetyState st;
    InputImage in;
    OutputImage out;
    uint8_t modified;

    safety_init_state(&st);
    CHECK(st.last_servo1_cdeg == SAFETY_SERVO_HOME_CDEG, "safety home");
    CHECK(st.tilt_warn_cdeg == 2000u, "safety tilt default");
    CHECK(st.last_event_ms == 0xFFFFFFFFu - 1000000u, "safety last_event_ms");

    memset(&in, 0, sizeof(in));
    in.flags = 0x04u; /* MPU ok */
    memset(&out, 0, sizeof(out));
    out.servo1_cdeg = 12000;
    out.servo2_cdeg = 12000;
    safety_apply(&in, &out, 10000u, 50u, &st, &modified);
    CHECK(out.servo1_cdeg == 9750, "slew limited servo1");
    CHECK(out.servo2_cdeg == 9750, "slew limited servo2");
    CHECK(modified == 1u, "modified flag");

    memset(&out, 0, sizeof(out));
    out.servo1_cdeg = 4000;
    out.alarm_level = 0;
    in.flags = 0x02u; /* estop */
    safety_apply(&in, &out, 20000u, 50u, &st, &modified);
    CHECK(out.alarm_level == 3, "estop alarm level 3");
    CHECK(out.led_blink_mask == 0x0Fu, "estop blink mask");
    CHECK(st.override_active == 1u, "estop override active");
}

/* SLIR 2.0 extended observation registers: LD_IN fid 6..15 must read
 * svm_ext_inputs[] and must reuse the InputImage capability bits. */
static void test_ext_inputs(void)
{
    uint8_t body[16];
    size_t pos = 2;
    SvmContext vm;
    InputImage in;
    OutputImage out;
    int ret;

    svm_set_ext_input(IN_EXT_ACC_X, -150);
    svm_set_ext_input(IN_EXT_ACC_Y, 0);
    svm_set_ext_input(IN_EXT_ACC_Z, 1000);
    svm_set_ext_input(IN_EXT_GYRO_X, 10);
    svm_set_ext_input(IN_EXT_GYRO_Y, -20);
    svm_set_ext_input(IN_EXT_GYRO_ABS, 301);
    svm_set_ext_input(IN_EXT_LIN_ACC, 750);
    svm_set_ext_input(IN_EXT_DT_MS, 20);
    svm_set_ext_input(IN_EXT_ACC_ABS, 1234);
    svm_set_ext_input(IN_EXT_RESERVED_15, -7);
    CHECK(svm_ext_inputs[IN_EXT_ACC_X] == -150, "ext setter writes acc_x");
    CHECK(svm_ext_inputs[IN_EXT_RESERVED_15] == -7, "ext setter writes fid 15");
    svm_set_ext_input(IN_FIELD_COUNT, 999);      /* out of range: ignored     */
    svm_set_ext_input(0xFFFFFFFFu, 999);
    CHECK(svm_ext_inputs[IN_EXT_ACC_X] == -150, "ext setter ignores bad fids");

    CHECK(svm_in_cap_base(IN_EXT_ACC_X) == 2u, "acc family -> cap bit 2");
    CHECK(svm_in_cap_base(IN_EXT_LIN_ACC) == 2u, "lin_acc -> cap bit 2");
    CHECK(svm_in_cap_base(IN_EXT_GYRO_ABS) == 3u, "gyro family -> cap bit 3");
    CHECK(svm_in_cap_base(IN_EXT_DT_MS) == 5u, "dt_ms -> cap bit 5");
    CHECK(svm_in_cap_base(IN_EXT_RESERVED_15) == 0u, "fid 15 -> cap bit 0");

    /* body: LD_IN fid 9 ; WR 4 ; HALT  (gyro family => only bits 2 allowed?) */
    body[0] = 0;
    body[1] = 0;
    body[pos++] = OP_LD_IN;
    put_uvarint(body, &pos, IN_EXT_GYRO_X);
    body[pos++] = OP_WR;
    put_uvarint(body, &pos, 4);
    body[pos++] = OP_HALT;
    CHECK(safevm_validate_body(body, pos, 200, 0, 0, 1u << 3, 0xFFFFFFFFu) ==
              SVM_VAL_OK,
          "validator grants extended gyro read with bit 3");
    CHECK(safevm_validate_body(body, pos, 200, 0, 0, 1u << 2, 0xFFFFFFFFu) ==
              SVM_VAL_IN_RANGE_OR_CAP,
          "validator denies extended gyro read with acc bit only");

    CHECK(safevm_load(&vm, body, pos, 200, 0, 0, 0xFFFFFFFFu, 0xFFFFFFFFu) ==
              SVM_RET_OK,
          "load extended body");
    CHECK(safevm_init_vars(&vm, 0) == SVM_RET_OK, "init extended body");
    memset(&in, 0, sizeof(in));
    in.flags = 0x04u;
    memset(&out, 0, sizeof(out));
    ret = safevm_run_tick(&vm, &in, &out, 0);
    CHECK(ret == SVM_RET_OK, "run extended body OK");
    CHECK(out.alarm_level == 10, "extended gyro_x value reaches the output");

    /* Same body without the gyro capability bit: runtime CAP_DENIED (104). */
    {
        SvmContext vm2;
        OutputImage out2;
        CHECK(safevm_load(&vm2, body, pos, 200, 0, 0, 1u << 2, 0xFFFFFFFFu) ==
                  SVM_RET_OK,
              "load extended body (acc cap only)");
        safevm_init_vars(&vm2, 0);
        memset(&out2, 0, sizeof(out2));
        CHECK(safevm_run_tick(&vm2, &in, &out2, 0) == SVM_ERR_CAP_DENIED,
              "runtime extended read denied without the mapped cap bit");
    }
}

int main(void)
{
    test_crypto();
    test_varint();
    test_vm();
    test_safety();
    test_ext_inputs();
    printf("C self-test: %d checks, %d failures\n", g_checks, g_fails);
    return (g_fails == 0) ? 0 : 1;
}
