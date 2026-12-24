// Copyright (C) 2026 Thijs Eilander
// SPDX-License-Identifier: BSD-2-Clause

// Loaded into a test nginx with LD_PRELOAD by test_comparison.py; needs glibc.
// Writes a line to the file $MALLOC_TRACE for each large block that is allocated, freed
// or made small. While the file $MALLOC_TRACE.fail exists, no large block can be allocated.

#include <errno.h>
#include <fcntl.h>
#include <malloc.h>
#include <stdio.h>
#include <stdlib.h>
#include <unistd.h>

// Only compressors are this large, not the buffers of nginx.
#define LARGE 100000

extern void *__libc_malloc(size_t size);
extern void *__libc_memalign(size_t alignment, size_t size);
extern void *__libc_realloc(void *block, size_t size);
extern void __libc_free(void *block);

static int trace = -1;
static char fail[512];

// Before main(): nginx takes the variables away from its workers.
__attribute__((constructor)) static void start(void)
{
    const char *path = getenv("MALLOC_TRACE");

    if (path) {
        trace = open(path, O_WRONLY | O_APPEND);
        snprintf(fail, sizeof(fail), "%s.fail", path);
    }
}

static void *allocate(size_t alignment, size_t size)
{
    if (size >= LARGE && trace >= 0) {
        if (access(fail, F_OK) == 0) {
            errno = ENOMEM;
            return NULL;
        }
        dprintf(trace, "malloc %zu\n", size);
    }
    return alignment ? __libc_memalign(alignment, size) : __libc_malloc(size);
}

void *malloc(size_t size)
{
    return allocate(0, size);
}

void *aligned_alloc(size_t alignment, size_t size)
{
    return allocate(alignment, size);
}

int posix_memalign(void **block, size_t alignment, size_t size)
{
    *block = allocate(alignment, size);
    return *block ? 0 : ENOMEM;
}

void *realloc(void *block, size_t size)
{
    if (trace >= 0 && size < LARGE && malloc_usable_size(block) >= LARGE) {
        dprintf(trace, "shrink\n");
    }
    return __libc_realloc(block, size);
}

void free(void *block)
{
    int saved = errno;

    if (trace >= 0 && malloc_usable_size(block) >= LARGE) {
        dprintf(trace, "free\n");
    }
    __libc_free(block);
    errno = saved;
}
