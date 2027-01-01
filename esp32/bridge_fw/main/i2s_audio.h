/* I2S audio support for the "no microphone" fallback path.
 *
 * Two independent simplex I2S controllers are used (ESP32-S3 has I2S0 and I2S1):
 *   I2S_NUM_0 RX <- INMP441 microphone   (WS=4, SCK=5, DIN=6 by default)
 *   I2S_NUM_1 TX -> MAX98357A amplifier  (DOUT=7, BCLK=15, LRCK=16 by default)
 *
 * Nothing is started at boot: with no modules attached the drivers would only
 * report errors, so the channels are created lazily when the PC sends
 * BR_AUDIO_CTRL (0x4B, payload [cmd u8, param u8]).
 *
 * Uplink/downlink frames (this firmware's append-only message ids):
 *   type 0x50 (MSG_AUDIO_UP)   payload [sample_rate u16][frame_idx u16][pcm <=480]
 *   type 0x51 (MSG_AUDIO_DOWN) same payload layout, PC -> ESP32
 *
 * cmd: 0 stop mic, 1 start mic, 2 start speaker, 3 stop speaker,
 *      4 loopback (param 0 = off, non-zero = on): every downlink 0x51 PCM packet
 *        is echoed back as an uplink 0x50 packet, which proves the audio framing
 *        and bridge forwarding path without any microphone hardware attached.
 */
#ifndef TRUSTLOGIC_I2S_AUDIO_H
#define TRUSTLOGIC_I2S_AUDIO_H

#include <stdbool.h>
#include <stdint.h>

#include "esp_err.h"

#define AUDIO_SAMPLE_RATE 16000u
#define AUDIO_PCM_FRAME_MAX 480u

#define AUDIO_CMD_MIC_STOP 0u
#define AUDIO_CMD_MIC_START 1u
#define AUDIO_CMD_SPK_START 2u
#define AUDIO_CMD_SPK_STOP 3u
#define AUDIO_CMD_LOOPBACK 4u

esp_err_t audio_init(void);
esp_err_t audio_ctrl(uint8_t cmd, uint8_t param);
void audio_downlink_pcm(const uint8_t *pcm, uint16_t len);
bool audio_loopback_active(void);

#endif /* TRUSTLOGIC_I2S_AUDIO_H */
