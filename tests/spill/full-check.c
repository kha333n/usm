// full-check: what reads see while a compressed VRAM tier is full and keeps getting writes.
//
// Usage (root): full-check DEV [SECONDS=30] [WRITERS=4] [READERS=2] [DISCARD_PCT=0]
//   DEV must be a USM tier device (USM_VRAMD_COMPRESS) that is NOT in use as swap: this overwrites it.
//
// 1. fill: incompressible pages from the start until the device refuses a write (VRAM full) or ends;
//    then DISCARD_PCT % of them, picked at random, are discarded (as swap does with pages it frees): dead
//    space spread thinly over every segment, which only the compactor can turn into room again;
// 2. SECONDS of writers rewriting random even pages (refused writes keep the old content) while readers
//    read random odd pages, check them and time every read;
// 3. every page read back and checked against the last version written successfully.
// Prints the read latency (median, 99%, 99.9%, max), writes done/refused and any bad page. Exit 1 on a bad page.
// Build: cc -O2 -pthread -o full-check full-check.c
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <linux/fs.h>
#include <pthread.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <time.h>
#include <unistd.h>

#define PG 4096
static int fd;
static size_t npages;               // pages filled
static uint32_t *ver;               // per page: last version written successfully (0 = never)
static volatile int stop;
static unsigned long w_ok, w_refused, r_done, r_bad;
static double *lat;                 // read latencies, us
static size_t lat_n, lat_cap;
static pthread_mutex_t mx = PTHREAD_MUTEX_INITIALIZER;

static double now_us(void) {
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return t.tv_sec * 1e6 + t.tv_nsec / 1e3;
}

static void content(size_t page, uint32_t v, uint64_t *buf) {   // incompressible, depends on page and version
    uint64_t x = (page + 1) * 0x9E3779B97F4A7C15ull ^ ((uint64_t)v << 32) ^ v;
    for (int i = 0; i < PG / 8; i++) {
        x ^= x << 13;
        x ^= x >> 7;
        x ^= x << 17;
        buf[i] = x;
    }
}

static int check(size_t page, const uint64_t *got, uint64_t *want) {
    if (ver[page])
        content(page, ver[page], want);
    else
        memset(want, 0, PG);   // discarded: reads back as zeros
    return memcmp(got, want, PG) != 0;
}

static uint64_t rnd(uint64_t *s) {
    *s ^= *s << 13;
    *s ^= *s >> 7;
    *s ^= *s << 17;
    return *s;
}

static void *writer(void *arg) {
    uint64_t seed = (uintptr_t)arg * 7919 + 1, *buf;
    if (posix_memalign((void **)&buf, PG, PG))
        return NULL;
    while (!stop) {
        size_t p = (rnd(&seed) % (npages / 2)) * 2;   // even pages only
        uint32_t v = ver[p] + 1;
        content(p, v, buf);
        if (pwrite(fd, buf, PG, (off_t)p * PG) == PG) {
            ver[p] = v;
            __atomic_add_fetch(&w_ok, 1, __ATOMIC_RELAXED);
        } else {
            __atomic_add_fetch(&w_refused, 1, __ATOMIC_RELAXED);
            usleep(200);   // as the kernel would: not straight back
        }
    }
    free(buf);
    return NULL;
}

static void *reader(void *arg) {
    uint64_t seed = (uintptr_t)arg * 104729 + 3, *buf, *want = malloc(PG);
    if (posix_memalign((void **)&buf, PG, PG) || !want)
        return NULL;
    while (!stop) {
        size_t p = (rnd(&seed) % (npages / 2)) * 2 + 1;   // odd pages only (stable while this runs)
        double t0 = now_us();
        ssize_t n = pread(fd, buf, PG, (off_t)p * PG);
        double us = now_us() - t0;
        int bad = n != PG || check(p, buf, want);
        pthread_mutex_lock(&mx);
        if (lat_n < lat_cap)
            lat[lat_n++] = us;
        r_done++;
        r_bad += bad;
        pthread_mutex_unlock(&mx);
        if (bad)
            fprintf(stderr, "BAD read of page %zu (n=%zd)\n", p, n);
    }
    free(buf);
    free(want);
    return NULL;
}

static int cmp(const void *a, const void *b) {
    double x = *(const double *)a, y = *(const double *)b;
    return x < y ? -1 : x > y;
}

int main(int argc, char **argv) {
    if (argc < 2) {
        fprintf(stderr, "usage: %s DEV [SECONDS] [WRITERS] [READERS]\n", argv[0]);
        return 2;
    }
    int secs = argc > 2 ? atoi(argv[2]) : 30, nw = argc > 3 ? atoi(argv[3]) : 4, nr = argc > 4 ? atoi(argv[4]) : 2;
    int discard_pct = argc > 5 ? atoi(argv[5]) : 0;
    fd = open(argv[1], O_RDWR | O_DIRECT);
    uint64_t size = 0;
    if (fd < 0 || ioctl(fd, BLKGETSIZE64, &size)) {
        perror(argv[1]);
        return 2;
    }
    size_t max = size / PG;
    ver = calloc(max, sizeof *ver);
    lat_cap = 50u << 20;
    lat = malloc(lat_cap * sizeof *lat);
    uint64_t *buf, *want = malloc(PG);
    if (!ver || !lat || !want || posix_memalign((void **)&buf, PG, PG))
        return 2;
    double t0 = now_us();
    for (npages = 0; npages < max; npages++) {
        content(npages, 1, buf);
        if (pwrite(fd, buf, PG, (off_t)npages * PG) != PG)
            break;
        ver[npages] = 1;
    }
    npages &= ~(size_t)1;
    printf("fill: %zu of %zu pages (%zu MiB) in %.1f s, then the device refused a write (%s)\n", npages, max,
           npages * PG >> 20, (now_us() - t0) / 1e6, npages < max ? "VRAM full" : "device end");
    fflush(stdout);
    if (npages < 64) {
        fprintf(stderr, "too few pages filled\n");
        return 2;
    }
    if (discard_pct > 0) {
        uint64_t seed = 12345;
        size_t nd = 0;
        for (size_t p = 0; p < npages; p++)
            if (rnd(&seed) % 100 < (uint64_t)discard_pct) {
                uint64_t range[2] = {(uint64_t)p * PG, PG};
                if (ioctl(fd, BLKDISCARD, range)) {
                    perror("BLKDISCARD");
                    return 2;
                }
                ver[p] = 0;
                nd++;
            }
        printf("discarded: %zu pages (%zu MiB) at random\n", nd, nd * PG >> 20);
    }
    pthread_t th[64];
    int nt = 0;
    for (int i = 0; i < nw && nt < 64; i++)
        pthread_create(&th[nt++], NULL, writer, (void *)(uintptr_t)(i + 1));
    for (int i = 0; i < nr && nt < 64; i++)
        pthread_create(&th[nt++], NULL, reader, (void *)(uintptr_t)(i + 1));
    for (int s = 0; s < secs; s++) {
        sleep(1);
        if ((s + 1) % 10 == 0) {
            printf("  %3d s: writes %lu done, %lu refused; reads %lu\n", s + 1, w_ok, w_refused, r_done);
            fflush(stdout);
        }
    }
    stop = 1;
    for (int i = 0; i < nt; i++)
        pthread_join(th[i], NULL);
    qsort(lat, lat_n, sizeof *lat, cmp);
#define Q(q) (lat_n ? lat[(size_t)((q) * (lat_n - 1))] : 0)
    printf("reads: %lu (%.0f/s); latency us: median %.0f, 99%% %.0f, 99.9%% %.0f, max %.0f\n", r_done,
           r_done / (double)secs, Q(.5), Q(.99), Q(.999), lat_n ? lat[lat_n - 1] : 0);
    size_t slow = 0;
    for (size_t i = 0; i < lat_n; i++)
        slow += lat[i] >= 1e5;
    printf("reads over 100 ms: %zu; over 1 s: ", slow);
    slow = 0;
    for (size_t i = 0; i < lat_n; i++)
        slow += lat[i] >= 1e6;
    printf("%zu\n", slow);
    printf("writes: %lu done, %lu refused (%.1f%%)\n", w_ok, w_refused,
           100.0 * w_refused / (w_ok + w_refused ? w_ok + w_refused : 1));
    unsigned long bad = r_bad;
    for (size_t p = 0; p < npages; p++) {
        if (pread(fd, buf, PG, (off_t)p * PG) != PG || check(p, buf, want)) {
            if (bad - r_bad < 10)
                fprintf(stderr, "BAD page %zu at the end (version %u)\n", p, ver[p]);
            bad++;
        }
    }
    printf("check: %zu pages read back, %lu bad\n", npages, bad);
    return bad ? 1 : 0;
}
