/* TrustLogic ESP32-S3 trusted-delivery + flashing bridge.
 *
 * The PC talks to this firmware over a single Type-C CDC/CH343 serial link.
 * Everything here is non-blocking init followed by three service tasks; the
 * actual protocol work lives in bridge_core.c / an3155.c.
 */
#include "board_pins_gen.h"
#include "bridge_core.h"
#include "esp_log.h"
#include "esp_system.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "safevm_abi.h"

static const char *TAG = "trustlogic";

void app_main(void)
{
    ESP_LOGI(TAG, "ESP32-S3 bridge firmware starting (ESP-IDF %s)", esp_get_idf_version());
    ESP_LOGI(TAG, "uart0(PC) num=%d tx=%d rx=%d @%u", BOARD_BRIDGE_UART_NUM,
             BOARD_BRIDGE_UART_TX_GPIO, BOARD_BRIDGE_UART_RX_GPIO,
             (unsigned)BOARD_BAUD_BRIDGE_BOOT);
    ESP_LOGI(TAG, "uartA num=%d tx=%d rx=%d boot0=%d nrst=%d @%u", BOARD_UART_A_NUM,
             BOARD_UART_A_TX_GPIO, BOARD_UART_A_RX_GPIO, BOARD_BOOT0_A_GPIO,
             BOARD_NRST_A_GPIO, (unsigned)BOARD_BAUD_APP_UART);
    ESP_LOGI(TAG, "uartB num=%d tx=%d rx=%d boot0=%d nrst=%d @%u", BOARD_UART_B_NUM,
             BOARD_UART_B_TX_GPIO, BOARD_UART_B_RX_GPIO, BOARD_BOOT0_B_GPIO,
             BOARD_NRST_B_GPIO, (unsigned)BOARD_BAUD_APP_UART);

    if (!bridge_init()) {
        ESP_LOGE(TAG, "bridge_init failed - system is not usable");
    } else if (!bridge_start()) {
        ESP_LOGE(TAG, "bridge_start failed - no UART service tasks");
    } else {
        ESP_LOGI(TAG, "bridge ready: send BR_PING; console text stops on first frame");
    }

    for (;;) {
        vTaskDelay(pdMS_TO_TICKS(1000));
    }
}
