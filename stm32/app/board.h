/* Board support: clock tree, GPIOs, USART1/USART3, I2C1, TIM1 PWM, LEDs. */
#ifndef BOARD_H
#define BOARD_H

#include <stdint.h>

#include "stm32f1xx_hal.h"
#include "uart_ring.h"

extern I2C_HandleTypeDef g_hi2c1;

/* Bring up HAL + clocks + all peripherals. Returns 0 on success. */
int board_init(void);

uint32_t board_uptime_ms(void);
uint32_t board_reset_cause(void);
void board_clear_reset_cause(void);
uint32_t board_system_clock_hz(void);

/* UART plumbing (comm task is the single transmitter). */
uart_ring_t *board_ring_esp32(void);
uart_ring_t *board_ring_peer(void);
void board_uart_enable_rx(void);
int board_uart_tx(uint8_t uart, const uint8_t *data, uint16_t len);
uint32_t board_uart_rx_overflow(uint8_t uart);

/* Actuators / indicators. */
void board_set_servo_us(uint16_t us);
void board_apply_leds(uint8_t on_mask);
void board_led_alert(void);

/* Raw (not debounced) button level: 1 = pressed. */
uint8_t board_button_raw(uint8_t idx);

/* Node A: probe MPU6050 WHO_AM_I. Node B always returns 0. */
int board_mpu_present(void);

#endif /* BOARD_H */
