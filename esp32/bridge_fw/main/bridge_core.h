/* TrustLogic ESP32-S3 bridge: UART routing, trusted file delivery, STM32 flash
 * orchestration, diagnostics ring.
 *
 * Topology (single Type-C to the PC):
 *   UART0 <-> PC         115200 8N1 boot, negotiable to 921600
 *   UART1 <-> STM32-A    460800 8N1 application, 115200 8E1 during AN3155
 *   UART2 <-> STM32-B    460800 8N1 application, 115200 8E1 during AN3155
 */
#ifndef TRUSTLOGIC_BRIDGE_CORE_H
#define TRUSTLOGIC_BRIDGE_CORE_H

#include <stdbool.h>
#include <stdint.h>

/* Allocate everything (UARTs, GPIO, SPIFFS, mutexes). Does not spawn tasks. */
bool bridge_init(void);

/* Spawn the three UART service tasks + audio uplink support. */
bool bridge_start(void);

/* Store a diagnostic line in the 32-entry RAM ring (and mirror it to the UART0
 * console until the first PC frame arrives). */
void bridge_log(const char *fmt, ...) __attribute__((format(printf, 1, 2)));

/* Stop all ESP_LOG text output on UART0 so only binary frames remain. */
void bridge_suppress_console_logs(void);

bool bridge_console_suppressed(void);

#endif /* TRUSTLOGIC_BRIDGE_CORE_H */
