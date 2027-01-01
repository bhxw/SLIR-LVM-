/* Fixed C injection point for the L0/L1 baselines (spec S6). */
#ifndef USER_HOOK_H
#define USER_HOOK_H

#include <stdint.h>

#include "safevm_compat.h"

#ifdef __cplusplus
extern "C" {
#endif

/* Reset all file-scope state of the injected logic (called when switching to
 * C-hook mode and before every MSG_TEST_RUN batch). */
void user_hook_reset(void);

/* One control period. 'out' already holds the last approved output. */
void user_hook_tick(const InputImage *in, OutputImage *out, uint32_t now_ms);

#ifdef __cplusplus
}
#endif
#endif /* USER_HOOK_H */
