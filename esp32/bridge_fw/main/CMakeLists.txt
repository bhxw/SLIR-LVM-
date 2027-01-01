# TrustLogic ESP32-S3 bridge firmware - main component.
#
# The COBS + CRC16 primitives are shared with the STM32 firmware and host
# reference implementation; they are compiled *in place* from runtime_c/proto
# (never copied, never modified) so there is exactly one implementation.
set(TL_ROOT "${CMAKE_CURRENT_LIST_DIR}/../../..")

idf_component_register(
    SRCS
        "main.c"
        "bridge_proto.c"
        "bridge_core.c"
        "an3155.c"
        "sha256_mini.c"
        "i2s_audio.c"
        "${TL_ROOT}/runtime_c/proto/cobs.c"
        "${TL_ROOT}/runtime_c/proto/crc16.c"
    INCLUDE_DIRS
        "."
        "${TL_ROOT}/runtime_c/proto"
        "${TL_ROOT}/runtime_c/include"
    REQUIRES
        esp_driver_uart
        esp_driver_gpio
        esp_driver_i2s
        esp_timer
        spiffs
        log
)
