/* Host-test shim: silence ESP_LOG while still "using" its tag argument so that
 * -Wall -Werror does not flag the real source's `static const char *TAG`. */
#ifndef TL_SHIM_ESP_LOG_H
#define TL_SHIM_ESP_LOG_H

#define ESP_LOGE(tag, fmt, ...) do { (void)(tag); } while (0)
#define ESP_LOGW(tag, fmt, ...) do { (void)(tag); } while (0)
#define ESP_LOGI(tag, fmt, ...) do { (void)(tag); } while (0)
#define ESP_LOGD(tag, fmt, ...) do { (void)(tag); } while (0)

#endif /* TL_SHIM_ESP_LOG_H */
