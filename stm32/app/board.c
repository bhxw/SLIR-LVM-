#include "board.h"

#include <string.h>

#include "app_config.h"

/* ---------------------------------------------------------------- handles */

static UART_HandleTypeDef s_huart1;
static UART_HandleTypeDef s_huart3;
I2C_HandleTypeDef g_hi2c1;
static TIM_HandleTypeDef s_htim1;

static uint8_t s_rx_storage_esp32[UART_RX_RING_SIZE];
static uint8_t s_rx_storage_peer[UART_RX_RING_SIZE];

static uart_ring_t s_ring_esp32;
static uart_ring_t s_ring_peer;

static uint32_t s_reset_cause;
static uint32_t s_sysclk_hz = 72000000u;
static uint16_t s_servo_us = 1500u;
static uint8_t s_led_mask;

/* ------------------------------------------------------------ clock setup */

static __attribute__((unused)) int clock_init_hse_72mhz(void) {
    RCC_OscInitTypeDef osc = {0};
    RCC_ClkInitTypeDef clk = {0};

    osc.OscillatorType = RCC_OSCILLATORTYPE_HSE;
    osc.HSEState = RCC_HSE_ON;
    osc.HSEPredivValue = RCC_HSE_PREDIV_DIV1;
    osc.HSIState = RCC_HSI_ON;
    osc.PLL.PLLState = RCC_PLL_ON;
    osc.PLL.PLLSource = RCC_PLLSOURCE_HSE;
    osc.PLL.PLLMUL = RCC_PLL_MUL9; /* 8 MHz * 9 = 72 MHz */
    if (HAL_RCC_OscConfig(&osc) != HAL_OK) return -1;

    clk.ClockType = RCC_CLOCKTYPE_HCLK | RCC_CLOCKTYPE_SYSCLK |
                    RCC_CLOCKTYPE_PCLK1 | RCC_CLOCKTYPE_PCLK2;
    clk.SYSCLKSource = RCC_SYSCLKSOURCE_PLLCLK;
    clk.AHBCLKDivider = RCC_SYSCLK_DIV1;
    clk.APB1CLKDivider = RCC_HCLK_DIV2; /* 36 MHz max */
    clk.APB2CLKDivider = RCC_HCLK_DIV1; /* 72 MHz max */
    if (HAL_RCC_ClockConfig(&clk, FLASH_LATENCY_2) != HAL_OK) return -1;

    s_sysclk_hz = 72000000u;
    return 0;
}

static int clock_init_hsi_64mhz(void) {
    RCC_OscInitTypeDef osc = {0};
    RCC_ClkInitTypeDef clk = {0};

    /* HSE missing / broken: fall back to HSI/2 * 16 = 64 MHz so the UART
     * baud rates stay accurate (SystemCoreClockUpdate below fixes the HAL). */
    osc.OscillatorType = RCC_OSCILLATORTYPE_HSI;
    osc.HSEState = RCC_HSE_OFF;
    osc.HSIState = RCC_HSI_ON;
    osc.HSICalibrationValue = RCC_HSICALIBRATION_DEFAULT;
    osc.PLL.PLLState = RCC_PLL_ON;
    osc.PLL.PLLSource = RCC_PLLSOURCE_HSI_DIV2;
    osc.PLL.PLLMUL = RCC_PLL_MUL16; /* 4 MHz * 16 = 64 MHz */
    if (HAL_RCC_OscConfig(&osc) != HAL_OK) return -1;

    clk.ClockType = RCC_CLOCKTYPE_HCLK | RCC_CLOCKTYPE_SYSCLK |
                    RCC_CLOCKTYPE_PCLK1 | RCC_CLOCKTYPE_PCLK2;
    clk.SYSCLKSource = RCC_SYSCLKSOURCE_PLLCLK;
    clk.AHBCLKDivider = RCC_SYSCLK_DIV1;
    clk.APB1CLKDivider = RCC_HCLK_DIV2;
    clk.APB2CLKDivider = RCC_HCLK_DIV1;
    if (HAL_RCC_ClockConfig(&clk, FLASH_LATENCY_2) != HAL_OK) return -1;

    SystemCoreClockUpdate();
    s_sysclk_hz = SystemCoreClock;
    return 0;
}

#ifndef TL_USE_HSE_PLL
#define TL_USE_HSE_PLL 1
#endif

static void clock_init(void) {
#if TL_USE_HSE_PLL
    if (clock_init_hse_72mhz() != 0) {
        (void)clock_init_hsi_64mhz();
    } else {
        SystemCoreClockUpdate();
        s_sysclk_hz = SystemCoreClock;
    }
#else
    /* Use factory-trimmed internal HSI PLL (64 MHz) by default: many C8T6 minimal
     * boards ship a 12 MHz crystal rather than 8 MHz, and assuming HSE=8 MHz makes
     * HSE*9=108 MHz overrun Flash latency 2WS. HSI 64 MHz is crystal-independent. */
    (void)clock_init_hsi_64mhz();
    SystemCoreClockUpdate();
    s_sysclk_hz = SystemCoreClock;
#endif
}

/* ---------------------------------------------------------------- GPIOs  */

static void gpio_init_board(void) {
    GPIO_InitTypeDef g = {0};

    __HAL_RCC_GPIOA_CLK_ENABLE();
    __HAL_RCC_GPIOB_CLK_ENABLE();
    __HAL_RCC_GPIOC_CLK_ENABLE();
    __HAL_RCC_AFIO_CLK_ENABLE();

    /* Onboard LED (PC13, active low) + spare LED (PB12, active high). */
    HAL_GPIO_WritePin(GPIOC, GPIO_PIN_13, GPIO_PIN_SET); /* off */
    HAL_GPIO_WritePin(GPIOB, GPIO_PIN_12, GPIO_PIN_RESET);
    g.Pin = GPIO_PIN_13;
    g.Mode = GPIO_MODE_OUTPUT_PP;
    g.Pull = GPIO_NOPULL;
    g.Speed = GPIO_SPEED_FREQ_LOW;
    HAL_GPIO_Init(GPIOC, &g);
    g.Pin = GPIO_PIN_12;
    HAL_GPIO_Init(GPIOB, &g);

    /* Buttons: pull-up inputs, pressed = low. */
#if NODE_IS_A
    g.Pin = GPIO_PIN_0 | GPIO_PIN_1; /* PA0 btn0, PA1 btn1 (estop) */
    g.Mode = GPIO_MODE_INPUT;
    g.Pull = GPIO_PULLUP;
    HAL_GPIO_Init(GPIOA, &g);
#else
    g.Pin = GPIO_PIN_1 | GPIO_PIN_0; /* PB1 btn0, PB0 btn1 (estop) */
    g.Mode = GPIO_MODE_INPUT;
    g.Pull = GPIO_PULLUP;
    HAL_GPIO_Init(GPIOB, &g);
#endif
}

/* ---------------------------------------------------------------- UARTs  */

static void uart_init_one(UART_HandleTypeDef *h, USART_TypeDef *inst, uint32_t baud) {
    h->Instance = inst;
    h->Init.BaudRate = baud;
    h->Init.WordLength = UART_WORDLENGTH_8B;
    h->Init.StopBits = UART_STOPBITS_1;
    h->Init.Parity = UART_PARITY_NONE;
    h->Init.Mode = UART_MODE_TX_RX;
    h->Init.HwFlowCtl = UART_HWCONTROL_NONE;
    h->Init.OverSampling = UART_OVERSAMPLING_16;
    (void)HAL_UART_Init(h);
}

#if NODE_IS_A
static void i2c1_init(void) {
    g_hi2c1.Instance = I2C1;
    g_hi2c1.Init.ClockSpeed = 100000u; /* 100 kHz standard mode: dupont wires */
    g_hi2c1.Init.DutyCycle = I2C_DUTYCYCLE_2;
    g_hi2c1.Init.OwnAddress1 = 0;
    g_hi2c1.Init.AddressingMode = I2C_ADDRESSINGMODE_7BIT;
    g_hi2c1.Init.DualAddressMode = I2C_DUALADDRESS_DISABLE;
    g_hi2c1.Init.OwnAddress2 = 0;
    g_hi2c1.Init.GeneralCallMode = I2C_GENERALCALL_DISABLE;
    g_hi2c1.Init.NoStretchMode = I2C_NOSTRETCH_DISABLE;
    (void)HAL_I2C_Init(&g_hi2c1);
}
#endif /* NODE_IS_A */

static void tim1_pwm_init(void) {
    TIM_OC_InitTypeDef oc = {0};

    s_htim1.Instance = TIM1;
    uint32_t tim_clk = HAL_RCC_GetPCLK2Freq(); /* APB2 timer clock (x2 if APB2 prescaled) */
    uint32_t apb2_div = (RCC->CFGR & RCC_CFGR_PPRE2) >> RCC_CFGR_PPRE2_Pos;
    if (apb2_div >= 4u) tim_clk *= 2u;
    s_htim1.Init.Prescaler = (tim_clk / 1000000u) - 1u; /* 1 MHz -> 1 us tick at any SYSCLK */
    s_htim1.Init.CounterMode = TIM_COUNTERMODE_UP;
    s_htim1.Init.Period = SERVO_PERIOD_US - 1u; /* 20 ms */
    s_htim1.Init.ClockDivision = TIM_CLOCKDIVISION_DIV1;
    s_htim1.Init.RepetitionCounter = 0;
    s_htim1.Init.AutoReloadPreload = TIM_AUTORELOAD_PRELOAD_ENABLE;
    if (HAL_TIM_PWM_Init(&s_htim1) != HAL_OK) return;

    oc.OCMode = TIM_OCMODE_PWM1;
    oc.Pulse = s_servo_us;
    oc.OCPolarity = TIM_OCPOLARITY_HIGH;
    oc.OCNPolarity = TIM_OCNPOLARITY_HIGH;
    oc.OCFastMode = TIM_OCFAST_DISABLE;
    oc.OCIdleState = TIM_OCIDLESTATE_RESET;
    oc.OCNIdleState = TIM_OCNIDLESTATE_RESET;
    if (HAL_TIM_PWM_ConfigChannel(&s_htim1, &oc, TIM_CHANNEL_1) != HAL_OK) return;
    (void)HAL_TIM_PWM_Start(&s_htim1, TIM_CHANNEL_1);
}

/* ------------------------------------------------------------- public API */

int board_init(void) {
    if (HAL_Init() != HAL_OK) return -1;

    s_reset_cause = RCC->CSR; /* snapshot before the flags get cleared */
    __HAL_RCC_CLEAR_RESET_FLAGS();

    clock_init();

    /* Vector table lives at 0x08000000 (no bootloader offset). */
    SCB->VTOR = APP_BASE;
    __DSB();
    __ISB();

    uart_ring_init(&s_ring_esp32, s_rx_storage_esp32, UART_RX_RING_SIZE);
    uart_ring_init(&s_ring_peer, s_rx_storage_peer, UART_RX_RING_SIZE);

    gpio_init_board();

    uart_init_one(&s_huart1, USART1, APP_UART1_BAUD); /* ESP32 bridge / PC */
    uart_init_one(&s_huart3, USART3, APP_UART1_BAUD); /* direct A<->B      */

#if NODE_IS_A
    i2c1_init();
#endif
    tim1_pwm_init();

    board_apply_leds(0);
    return 0;
}

void board_uart_enable_rx(void) {
    /* Our USART IRQ handlers read SR/DR directly; arm RXNE only. */
    __HAL_UART_ENABLE_IT(&s_huart1, UART_IT_RXNE);
    __HAL_UART_ENABLE_IT(&s_huart3, UART_IT_RXNE);
    /* Priority 4 < configMAX_SYSCALL_INTERRUPT_PRIORITY (5): FreeRTOS critical
     * sections (BASEPRI=0x50) must NOT mask the byte-level UART RX ISR, otherwise
     * multi-ms critical/flash sections overflow the 1-byte F1 USART and corrupt
     * whole COBS frames. This ISR only reads SR/DR and pushes to a RAM ring. */
    HAL_NVIC_SetPriority(USART1_IRQn, 4, 0);
    HAL_NVIC_EnableIRQ(USART1_IRQn);
    HAL_NVIC_SetPriority(USART3_IRQn, 4, 0);
    HAL_NVIC_EnableIRQ(USART3_IRQn);
}

uart_ring_t *board_ring_esp32(void) { return &s_ring_esp32; }
uart_ring_t *board_ring_peer(void) { return &s_ring_peer; }

uint32_t board_uart_rx_overflow(uint8_t uart) {
    if (uart == APP_UART_ESP32) return s_ring_esp32.overflow;
    return s_ring_peer.overflow;
}

int board_uart_tx(uint8_t uart, const uint8_t *data, uint16_t len) {
    UART_HandleTypeDef *h = (uart == APP_UART_PEER) ? &s_huart3 : &s_huart1;
    HAL_StatusTypeDef rc = HAL_UART_Transmit(h, (uint8_t *)data, len, 200u);
    return (rc == HAL_OK) ? 0 : -1;
}

uint32_t board_uptime_ms(void) { return HAL_GetTick(); }

uint32_t board_reset_cause(void) { return s_reset_cause; }

void board_clear_reset_cause(void) {
    __HAL_RCC_CLEAR_RESET_FLAGS();
    s_reset_cause = 0u;
}

uint32_t board_system_clock_hz(void) { return s_sysclk_hz; }

void board_set_servo_us(uint16_t us) {
    if (us < SERVO_PWM_MIN_US) us = SERVO_PWM_MIN_US;
    if (us > SERVO_PWM_MAX_US) us = SERVO_PWM_MAX_US;
    s_servo_us = us;
    __HAL_TIM_SET_COMPARE(&s_htim1, TIM_CHANNEL_1, (uint32_t)us);
}

void board_apply_leds(uint8_t on_mask) {
    s_led_mask = on_mask;
    /* PC13 onboard LED is active low. */
    HAL_GPIO_WritePin(GPIOC, GPIO_PIN_13,
                      (on_mask & 0x01u) ? GPIO_PIN_RESET : GPIO_PIN_SET);
    /* PB12 external LED is active high. */
    HAL_GPIO_WritePin(GPIOB, GPIO_PIN_12,
                      (on_mask & 0x02u) ? GPIO_PIN_SET : GPIO_PIN_RESET);
}

void board_led_alert(void) {
    s_led_mask = 0xFFu;
    HAL_GPIO_WritePin(GPIOC, GPIO_PIN_13, GPIO_PIN_RESET);
    HAL_GPIO_WritePin(GPIOB, GPIO_PIN_12, GPIO_PIN_SET);
}

uint8_t board_button_raw(uint8_t idx) {
#if NODE_IS_A
    GPIO_TypeDef *port = GPIOA;
    uint16_t pin = (idx == 0u) ? GPIO_PIN_0 : GPIO_PIN_1;
#else
    GPIO_TypeDef *port = GPIOB;
    uint16_t pin = (idx == 0u) ? GPIO_PIN_1 : GPIO_PIN_0;
#endif
    return (HAL_GPIO_ReadPin(port, pin) == GPIO_PIN_RESET) ? 1u : 0u;
}

int board_mpu_present(void) {
#if NODE_IS_A
    uint8_t who = 0;
    if (HAL_I2C_Mem_Read(&g_hi2c1, MPU6050_ADDR, MPU6050_WHO_AM_I,
                         I2C_MEMADD_SIZE_8BIT, &who, 1, 50) != HAL_OK) {
        return 0;
    }
    return (who == MPU6050_EXPECT_WHO) ? 1 : 0;
#else
    return 0;
#endif
}
