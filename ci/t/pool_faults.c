// Copyright (C) 2026 Thijs Eilander
// SPDX-License-Identifier: BSD-2-Clause

// Loaded into a test nginx with LD_PRELOAD by test_memory.py. The module calls the functions
// of nginx that take memory from a pool by the name flt_* there, and one call, of which the
// test chooses the number, gets nothing. nginx itself is left alone, unless the test wants the
// body filters called once more after an error. nginx never does that for a request, but a
// handler of another module can, such as a script that catches the error and sends on.

#include <fcntl.h>
#include <stddef.h>
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <unistd.h>

// What the test and the workers share: test_memory.py has the same layout.
struct faults {
    uint32_t refuse; // the number of the call to refuse, from 1; 0 is none
    uint32_t calls;
    char refused[32]; // the function that was refused
    uint32_t again;    // whether to call the body filters again after an error
    uint32_t repeated; // how often that was done
    uint32_t accepted; // how many of those calls did not fail
};

static struct faults none;
static struct faults *faults = &none;

// Before main(): the workers inherit the mapping, but nginx takes the variables away.
__attribute__((constructor)) static void start(void)
{
    const char *path = getenv("POOL_FAULTS");
    int file = path ? open(path, O_RDWR | O_CLOEXEC) : -1;
    if (file < 0) {
        return;
    }
    void *shared = mmap(NULL, sizeof(*faults), PROT_READ | PROT_WRITE, MAP_SHARED, file, 0);
    if (shared != MAP_FAILED) {
        faults = shared;
    }
    close(file);
}

typedef intptr_t body_filter(void *request, void *chain);

// The first body filter. Weak, because the programs that start nginx do not have it.
extern body_filter *ngx_http_top_body_filter __attribute__((weak));
static body_filter *first;

static intptr_t twice(void *request, void *chain)
{
    intptr_t status = first(request, chain);
    if (status == -1 && faults->again) { // NGX_ERROR
        faults->repeated++;
        faults->accepted += first(request, NULL) != -1;
    }
    return status;
}

static int refused(const char *name)
{
    if (++faults->calls != faults->refuse) {
        return 0;
    }
    strncpy(faults->refused, name, sizeof(faults->refused) - 1);
    // A worker serves a request now, so all filters are in place.
    if (faults->again && first == NULL) {
        first = ngx_http_top_body_filter;
        ngx_http_top_body_filter = twice;
    }
    return 1;
}

#define FAULTY(type, failure, name, parameters, arguments) \
    extern type ngx_##name parameters;                     \
    type flt_##name parameters;                            \
    type flt_##name parameters                             \
    {                                                      \
        return refused(#name) ? (failure) : ngx_##name arguments; \
    }

FAULTY(void *, NULL, palloc, (void *pool, size_t size), (pool, size))
FAULTY(void *, NULL, pnalloc, (void *pool, size_t size), (pool, size))
FAULTY(void *, NULL, pcalloc, (void *pool, size_t size), (pool, size))
FAULTY(void *, NULL, pmemalign, (void *pool, size_t size, size_t to), (pool, size, to))
FAULTY(void *, NULL, pool_cleanup_add, (void *pool, size_t size), (pool, size))
FAULTY(void *, NULL, create_temp_buf, (void *pool, size_t size), (pool, size))
FAULTY(void *, NULL, alloc_chain_link, (void *pool), (pool))
FAULTY(void *, NULL, list_push, (void *list), (list))
FAULTY(void *, NULL, array_push, (void *array), (array))
// NGX_ERROR
FAULTY(intptr_t, -1, chain_add_copy, (void *pool, void **chain, void *in), (pool, chain, in))
