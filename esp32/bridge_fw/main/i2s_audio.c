/* I2S microphone / amplifier path using the ESP-IDF v6 "i2s_std" driver.
 *
 * Deliberately lazy: no I2S channel exists until BR_AUDIO_CTRL asks for one, so
 * a board without the audio modules boots clean with zero I2S errors.
 */
#include "i2s_audio.h"

#include <string.h>

#include "board_pins_gen.h"
#include "bridge_proto.h"
#include "driver/i2s_std.h"
#include "esp_log.h"
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"
#include "freertos/task.h"
#include "safevm_abi.h"

static const char *TAG = "i2s_audio";

#define AUDIO_MIC_SAMPLES 240u /* 240 * 4 B (32-bit slot) -> 240 * 2 B PCM = 480 B */
#define AUDIO_MIC_TASK_STACK 4096
#define AUDIO_MIC_TASK_PRIO 5

typedef struct {
    SemaphoreHandle_t mtx;
    i2s_chan_handle_t rx;
    i2s_chan_handle_t tx;
    TaskHandle_t mic_task;
    volatile bool mic_stop;
    volatile bool mic_on;
    volatile bool spk_on;
    volatile bool loopback;
    uint16_t frame_idx;
    bool inited;
} audio_state_t;

static audio_state_t s_aud;

/* ------------------------------------------------------------------------- */
/* Channel bring-up                                                          */
/* ------------------------------------------------------------------------- */

static esp_err_t mic_open(void)
{
    if (s_aud.rx != NULL) {
        return ESP_OK;
    }
    i2s_chan_config_t chan_cfg =
        I2S_CHANNEL_DEFAULT_CONFIG(I2S_NUM_0, I2S_ROLE_MASTER);
    chan_cfg.auto_clear = true;

    esp_err_t err = i2s_new_channel(&chan_cfg, NULL, &s_aud.rx);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "i2s_new_channel(rx) failed: %d", (int)err);
        s_aud.rx = NULL;
        return err;
    }

    /* INMP441 puts 24 valid bits inside a 32-bit slot on the left channel. */
    i2s_std_config_t std_cfg = {
        .clk_cfg = I2S_STD_CLK_DEFAULT_CONFIG(AUDIO_SAMPLE_RATE),
        .slot_cfg = I2S_STD_PHILIPS_SLOT_DEFAULT_CONFIG(I2S_DATA_BIT_WIDTH_32BIT,
                                                       I2S_SLOT_MODE_MONO),
        .gpio_cfg = {
            .mclk = I2S_GPIO_UNUSED,
            .bclk = (gpio_num_t)BOARD_I2S_MIC_SCK_GPIO,
            .ws = (gpio_num_t)BOARD_I2S_MIC_WS_GPIO,
            .dout = I2S_GPIO_UNUSED,
            .din = (gpio_num_t)BOARD_I2S_MIC_DIN_GPIO,
            .invert_flags = { .mclk_inv = 0, .bclk_inv = 0, .ws_inv = 0 },
        },
    };
    err = i2s_channel_init_std_mode(s_aud.rx, &std_cfg);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "i2s_channel_init_std_mode(rx) failed: %d", (int)err);
        (void)i2s_del_channel(s_aud.rx);
        s_aud.rx = NULL;
        return err;
    }
    return ESP_OK;
}

static esp_err_t spk_open(void)
{
    if (s_aud.tx != NULL) {
        return ESP_OK;
    }
    i2s_chan_config_t chan_cfg =
        I2S_CHANNEL_DEFAULT_CONFIG(I2S_NUM_1, I2S_ROLE_MASTER);
    chan_cfg.auto_clear = true;

    esp_err_t err = i2s_new_channel(&chan_cfg, &s_aud.tx, NULL);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "i2s_new_channel(tx) failed: %d", (int)err);
        s_aud.tx = NULL;
        return err;
    }

    i2s_std_config_t std_cfg = {
        .clk_cfg = I2S_STD_CLK_DEFAULT_CONFIG(AUDIO_SAMPLE_RATE),
        .slot_cfg = I2S_STD_PHILIPS_SLOT_DEFAULT_CONFIG(I2S_DATA_BIT_WIDTH_16BIT,
                                                       I2S_SLOT_MODE_MONO),
        .gpio_cfg = {
            .mclk = I2S_GPIO_UNUSED,
            .bclk = (gpio_num_t)BOARD_I2S_SPK_BCLK_GPIO,
            .ws = (gpio_num_t)BOARD_I2S_SPK_LRCK_GPIO,
            .dout = (gpio_num_t)BOARD_I2S_SPK_DOUT_GPIO,
            .din = I2S_GPIO_UNUSED,
            .invert_flags = { .mclk_inv = 0, .bclk_inv = 0, .ws_inv = 0 },
        },
    };
    err = i2s_channel_init_std_mode(s_aud.tx, &std_cfg);
    if (err != ESP_OK) {
        ESP_LOGE(TAG, "i2s_channel_init_std_mode(tx) failed: %d", (int)err);
        (void)i2s_del_channel(s_aud.tx);
        s_aud.tx = NULL;
        return err;
    }
    return ESP_OK;
}

/* ------------------------------------------------------------------------- */
/* Uplink framing                                                            */
/* ------------------------------------------------------------------------- */

static void audio_send_uplink(const uint8_t *pcm, uint16_t len)
{
    uint8_t payload[4u + AUDIO_PCM_FRAME_MAX];
    uint16_t rate = (uint16_t)AUDIO_SAMPLE_RATE;

    if (pcm == NULL || len == 0u || len > AUDIO_PCM_FRAME_MAX) {
        return;
    }
    payload[0] = (uint8_t)(rate & 0xFFu);
    payload[1] = (uint8_t)((rate >> 8) & 0xFFu);
    payload[2] = (uint8_t)(s_aud.frame_idx & 0xFFu);
    payload[3] = (uint8_t)((s_aud.frame_idx >> 8) & 0xFFu);
    s_aud.frame_idx++;
    memcpy(&payload[4], pcm, len);
    (void)tl_tx_frame(BOARD_BRIDGE_UART_NUM, (uint8_t)ADDR_ESP32, (uint8_t)ADDR_HOST,
                      (uint8_t)TL_MSG_AUDIO_UP, s_aud.frame_idx, payload,
                      (uint16_t)(4u + len));
}

static void audio_mic_task(void *arg)
{
    int32_t raw[AUDIO_MIC_SAMPLES];
    uint8_t pcm[AUDIO_PCM_FRAME_MAX];

    (void)arg;
    while (!s_aud.mic_stop) {
        size_t bytes_read = 0;
        esp_err_t err = i2s_channel_read(s_aud.rx, raw, sizeof(raw), &bytes_read, 100);
        if (err != ESP_OK || bytes_read < sizeof(int32_t)) {
            continue;
        }
        size_t nsamp = bytes_read / sizeof(int32_t);
        if (nsamp > AUDIO_MIC_SAMPLES) {
            nsamp = AUDIO_MIC_SAMPLES;
        }
        for (size_t i = 0; i < nsamp; i++) {
            /* 32-bit slot -> 16-bit PCM: drop the 14 low bits (INMP441 data
             * occupies bits 31..8 of the slot). */
            int32_t v = raw[i] >> 14;
            if (v > 32767) {
                v = 32767;
            } else if (v < -32768) {
                v = -32768;
            }
            pcm[i * 2u] = (uint8_t)(v & 0xFF);
            pcm[i * 2u + 1u] = (uint8_t)((v >> 8) & 0xFF);
        }
        if (nsamp == AUDIO_MIC_SAMPLES) {
            audio_send_uplink(pcm, (uint16_t)AUDIO_PCM_FRAME_MAX);
        }
    }
    s_aud.mic_task = NULL;
    vTaskDelete(NULL);
}

/* ------------------------------------------------------------------------- */
/* Public API                                                                */
/* ------------------------------------------------------------------------- */

esp_err_t audio_init(void)
{
    if (s_aud.inited) {
        return ESP_OK;
    }
    memset(&s_aud, 0, sizeof(s_aud));
    s_aud.mtx = xSemaphoreCreateMutex();
    if (s_aud.mtx == NULL) {
        return ESP_ERR_NO_MEM;
    }
    s_aud.inited = true;
    ESP_LOGI(TAG, "audio subsystem ready (lazy; nothing started)");
    return ESP_OK;
}

static esp_err_t mic_start_locked(void)
{
    esp_err_t err = mic_open();
    if (err != ESP_OK) {
        return err;
    }
    if (!s_aud.mic_on) {
        err = i2s_channel_enable(s_aud.rx);
        if (err != ESP_OK) {
            return err;
        }
        s_aud.mic_on = true;
    }
    if (s_aud.mic_task == NULL) {
        s_aud.mic_stop = false;
        if (xTaskCreate(audio_mic_task, "audio_mic", AUDIO_MIC_TASK_STACK, NULL,
                        AUDIO_MIC_TASK_PRIO, &s_aud.mic_task) != pdPASS) {
            s_aud.mic_task = NULL;
            s_aud.mic_stop = true;
            return ESP_ERR_NO_MEM;
        }
    }
    return ESP_OK;
}

static esp_err_t mic_stop_locked(void)
{
    s_aud.mic_stop = true;
    vTaskDelay(pdMS_TO_TICKS(150)); /* let the blocked read time out */
    if (s_aud.mic_on) {
        (void)i2s_channel_disable(s_aud.rx);
        s_aud.mic_on = false;
    }
    return ESP_OK;
}

static esp_err_t spk_start_locked(void)
{
    esp_err_t err = spk_open();
    if (err != ESP_OK) {
        return err;
    }
    if (!s_aud.spk_on) {
        err = i2s_channel_enable(s_aud.tx);
        if (err != ESP_OK) {
            return err;
        }
        s_aud.spk_on = true;
    }
    return ESP_OK;
}

static esp_err_t spk_stop_locked(void)
{
    if (s_aud.spk_on) {
        (void)i2s_channel_disable(s_aud.tx);
        s_aud.spk_on = false;
    }
    return ESP_OK;
}

esp_err_t audio_ctrl(uint8_t cmd, uint8_t param)
{
    esp_err_t err = ESP_OK;

    if (!s_aud.inited) {
        return ESP_ERR_INVALID_STATE;
    }
    if (xSemaphoreTake(s_aud.mtx, pdMS_TO_TICKS(500)) != pdTRUE) {
        return ESP_ERR_TIMEOUT;
    }
    switch (cmd) {
    case AUDIO_CMD_MIC_STOP:
        err = mic_stop_locked();
        break;
    case AUDIO_CMD_MIC_START:
        err = mic_start_locked();
        break;
    case AUDIO_CMD_SPK_START:
        err = spk_start_locked();
        break;
    case AUDIO_CMD_SPK_STOP:
        err = spk_stop_locked();
        break;
    case AUDIO_CMD_LOOPBACK:
        s_aud.loopback = (param != 0u);
        break;
    default:
        err = ESP_ERR_INVALID_ARG;
        break;
    }
    (void)xSemaphoreGive(s_aud.mtx);
    return err;
}

bool audio_loopback_active(void)
{
    return s_aud.loopback;
}

void audio_downlink_pcm(const uint8_t *pcm, uint16_t len)
{
    if (pcm == NULL || len == 0u || len > AUDIO_PCM_FRAME_MAX) {
        return;
    }
    if (s_aud.loopback) {
        /* No microphone attached: echo the PC's PCM straight back as an uplink
         * frame so the whole audio framing/forwarding path can be validated. */
        audio_send_uplink(pcm, len);
        return;
    }
    if (s_aud.spk_on && s_aud.tx != NULL) {
        size_t written = 0;
        (void)i2s_channel_write(s_aud.tx, pcm, len, &written, 200);
    }
}
