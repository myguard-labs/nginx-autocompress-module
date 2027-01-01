// Copyright (C) 2026 Thijs Eilander
// SPDX-License-Identifier: BSD-2-Clause

// Loaded into a test nginx with LD_PRELOAD by test_memory.py. The module reads CLOCK_MONOTONIC
// to see how long it has worked, and lets other connections go first after a while. While the
// test wants it, each reading is some milliseconds later than the last, as on a host where
// other processes run in between. So the module pauses as soon as it looks at the clock, on
// any host. nginx's own time comes from CLOCK_MONOTONIC_COARSE, which stays as it is.

#define _GNU_SOURCE
#include <fcntl.h>
#include <stdint.h>
#include <stdlib.h>
#include <sys/mman.h>
#include <sys/syscall.h>
#include <time.h>
#include <unistd.h>

// What the test and the workers share: how much later each reading is, in milliseconds.
static uint32_t none;
static volatile uint32_t *step = &none;
// All steps so far, in nanoseconds: the clock never goes back.
static int64_t late;

// Before main(): the workers inherit the mapping, but nginx takes the variables away.
__attribute__((constructor)) static void start(void)
{
    const char *path = getenv("SLOW_CLOCK");
    int file = path ? open(path, O_RDWR | O_CLOEXEC) : -1;
    if (file < 0) {
        return;
    }
    void *shared = mmap(NULL, sizeof(*step), PROT_READ, MAP_SHARED, file, 0);
    if (shared != MAP_FAILED) {
        step = shared;
    }
    close(file);
}

int clock_gettime(clockid_t clock, struct timespec *now)
{
    int status = (int)syscall(SYS_clock_gettime, clock, now);
    if (status == 0 && clock == CLOCK_MONOTONIC) {
        late += *step * INT64_C(1000000);
        int64_t nanoseconds = now->tv_nsec + late;
        now->tv_sec += nanoseconds / 1000000000;
        now->tv_nsec = nanoseconds % 1000000000;
    }
    return status;
}
