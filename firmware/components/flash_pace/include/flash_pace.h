#pragma once

#include <stdint.h>

#include "freertos/FreeRTOS.h"

// The pause after each sector erase. Board 1: 1 tick still chattered, 2 ticks
// was clean; 3 leaves a tick of margin. At FREERTOS_HZ=1000 that is 2-3 ms per
// 4 KB sector, about +12% on the 20-26 ms erase itself.
#define FLASH_PACE_TICKS 3

// Sector erases that succeeded and were followed by the pause, since boot.
// Zero after an erase means the linker option is missing and erases are NOT
// paced.
uint32_t flash_pace_sectors(void);
