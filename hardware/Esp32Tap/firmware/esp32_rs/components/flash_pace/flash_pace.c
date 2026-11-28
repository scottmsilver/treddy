// Every flash erase in the firmware, paced so RELAY_PULSE keeps up (bd precor-9_3x-dh2).
//
// An erase turns the flash cache off, and every task whose code lives in flash
// freezes until it ends: the RELAY_PULSE toggler and whatever renews its
// permission among them. Measured on Rev E board 1 with the relay held: one
// 4 KB erase freezes them for 20-26 ms, which the relay rides through (it lets
// go 88.5 ms after the pulses stop). Erases back to back do not let them run in
// between: from 5 in a row the relay chatters, from 8 it can open. A pause of
// 2 ms after each erase cured it over 100 to 500 erases.
//
// So every erase goes through here, one sector at a time, and the pause after
// each is taken while holding one lock that every eraser shares: the next
// erase, from any task, cannot start until the pause is over. A large range is
// split on purpose: in one call ESP-IDF would use 64 KB block erases, each a
// single freeze (94-98 ms on board 1) longer than the relay's 88 ms.
//
// The linker sends every call to esp_partition_erase_range here
// (-Wl,--wrap=esp_partition_erase_range): LittleFS, NVS, OTA and PHY
// calibration all erase through it. tools/check_flash_pace.py fails the build
// if anything erases around it.
//
// Not covered, by design: an erase from an esp_timer callback still occupies
// the task that runs the RELAY_PULSE toggler, pause or not. Nothing may erase
// flash from an esp_timer callback.

#include <stdatomic.h>
#include <stdbool.h>
#include <stddef.h>

#include "esp_err.h"
#include "esp_partition.h"
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"
#include "freertos/task.h"
#include "flash_pace.h"

esp_err_t __real_esp_partition_erase_range(const esp_partition_t *partition, size_t offset, size_t size);

static atomic_uint_fast32_t s_sectors_paced;
static StaticSemaphore_t s_lock_buffer;
static SemaphoreHandle_t s_lock;

// Before app_main and before the scheduler, so no eraser can race the creation.
__attribute__((constructor)) static void flash_pace_init(void) { s_lock = xSemaphoreCreateMutexStatic(&s_lock_buffer); }

uint32_t flash_pace_sectors(void) { return (uint32_t)atomic_load_explicit(&s_sectors_paced, memory_order_relaxed); }

static bool can_wait(void) {
    // Not from an ISR or a critical section, and not before the scheduler runs
    // or while it is suspended: there is nothing to yield to, and a blocking
    // call would assert. Those callers erase unpaced, exactly as before.
    return s_lock != NULL && xTaskGetSchedulerState() == taskSCHEDULER_RUNNING && xPortCanYield();
}

esp_err_t __wrap_esp_partition_erase_range(const esp_partition_t *partition, size_t offset, size_t size) {
    // Anything the real function would refuse goes to it whole, so it is
    // refused exactly as before and nothing is erased first: a range that runs
    // past the end must not lose its first sectors before the error.
    if (partition == NULL || partition->erase_size == 0 || size == 0 || offset > partition->size ||
        size > partition->size - offset || offset % partition->erase_size != 0 || size % partition->erase_size != 0 ||
        !can_wait()) {
        return __real_esp_partition_erase_range(partition, offset, size);
    }
    const size_t step = partition->erase_size;
    for (size_t done = 0; done < size; done += step) {
        xSemaphoreTake(s_lock, portMAX_DELAY);
        esp_err_t err = __real_esp_partition_erase_range(partition, offset + done, step);
        if (err == ESP_OK) {
            vTaskDelay(FLASH_PACE_TICKS);
            atomic_fetch_add_explicit(&s_sectors_paced, 1, memory_order_relaxed);
        }
        xSemaphoreGive(s_lock);
        if (err != ESP_OK) return err;
    }
    return ESP_OK;
}
