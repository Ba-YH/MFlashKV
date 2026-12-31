#pragma once
#include "target.hpp"

enum Option : unsigned {
    Chain = 1,
    Probe = 2,
    Pause = 4,
    Piggyback = 8,
    Tail = 16,
    Merge = 32,
    Fused = 64,
    Deferred = 128
};
#ifdef __CUDACC__
#define K __device__
#define LANE threadIdx.x
#define WIDTH 32u
#define SYNC() __syncwarp()
#else
#define K
#define LANE 0u
#define WIDTH 1u
#define SYNC() ((void)0)
#endif

struct Scratch {
    unsigned slots[Max], seen[Max], ready;
    unsigned pi;
    uint64_t header;
};

K void submit(Queue& q, Time& t, const Batch b, const uint64_t* blocks, unsigned i) {
    unsigned n = b.size(i);
    if (!LANE) {
        t = {};
        t.begin = now();
        q.local->tail = b.seq;
        q.local->head = b.seq;
    }
    SYNC();
    for (unsigned j = LANE; j < n; j += WIDTH)
        fill(*q.local, b, blocks, i, j);
    fence();
    SYNC();
    if (LANE)
        return;
    bool chain = b.flags & Chain;
    auto& l = *q.local;
    auto& p = *q.peer;
    auto h = prepare(q, q.pi, true, chain ? 0 : Signal, l.sq, p.sq, n * 64, q.lkey);
    if (!chain && !send_group(q, t, 1, h))
        return;
    h = prepare(q, q.pi + unsigned(chain), false, chain ? 0 : Signal, &l.readback, p.sq + n - 1, 8, q.lkey);
    if (!chain && !send_group(q, t, 1, h))
        return;
    if (b.flags & Deferred) {
        // The first signaled finish group also retires this SQ chain.
        h = prepare(q, q.pi + 2, true, MLX5_WQE_CTRL_FENCE, &l.tail, &p.tail, 4, q.lkey);
        q.pi += 3;
        post(q, q.pi, q.db++, h);
        t.submitted = now();
        return;
    }
    h = prepare(q, q.pi + 2 * unsigned(chain), true, chain ? Ordered : Signal, &l.tail, &p.tail, 4, q.lkey);
    if (!send_group(q, t, chain ? 3 : 1, h))
        return;
    t.submitted = now();
}

K uint64_t fetch(Queue& q, Time& t, unsigned pi, unsigned pos, unsigned n, unsigned flags = Signal) {
    t.polls++;
    t.cq_bytes += n * sizeof(Cqe);
    return prepare(q, pi, false, flags, q.local->entries + pos, q.peer->entries + pos, n * sizeof(Cqe),
                   q.lkey);
}

// Consume the longest prefix of the current generation. Every payload read
// must have its own valid completion, even when the SSD completes out of order.
K void scan(Queue& q, Time& t, Scratch& s, unsigned pos, unsigned count, const Batch b, unsigned n) {
    unsigned j = 0;
    for (; j < count; j += WIDTH) {
        auto tags = (volatile Cqe*)q.local->entries;
        uint64_t tag = j + LANE < count ? tags[pos + j + LANE].tag : 0;
        bool valid = (tag >> 32) == b.seq;
#ifdef __CUDACC__
        unsigned prefix = __ffs(~__ballot_sync(0xffffffffu, valid)) - 1;
        if (prefix == ~0u)
            prefix = WIDTH;
#else
        unsigned prefix = valid;
#endif
        if (LANE < prefix) {
            unsigned slot = nvme::cid_slot(uint16_t(tag), b.base_cid());
            if ((unsigned(tag) >> 16) || slot >= n) {
#ifdef __CUDACC__
                atomicExch(&t.error, 5);
#else
                t.error = 5;
#endif
            } else {
                s.slots[j + LANE] = slot;
#ifdef __CUDACC__
                if (atomicAdd(&s.seen[slot], 1u))
                    atomicExch(&t.error, 6);
#else
                if (s.seen[slot]++)
                    t.error = 6;
#endif
            }
        }
        if (prefix < WIDTH) {
            j += prefix;
            break;
        }
    }
    if (!LANE)
        s.ready = j;
    SYNC();
}

K void finish(Queue& q, Time& t, Scratch& s, const Batch b, unsigned i) {
    if (t.error)
        return;
    unsigned n = b.size(i);
    if (!LANE)
        t.finish = now();
    for (unsigned j = LANE; j < n; j += WIDTH)
        s.seen[j] = 0;
    SYNC();
    unsigned pos = 0, window = (b.flags & Probe) ? 1 : n;
    bool prefetched = false;
    if (b.flags & Fused) {
        // Optimistic first snapshot. Only the prefix confirmed by that
        // snapshot can be consumed. Later completions MUST be fetched again.
        if (!LANE) {
            s.pi = q.pi;
            fetch(q, t, s.pi, 0, n, 0);
            t.reads += n;
            t.groups++;
        }
        SYNC();
        for (unsigned j = LANE; j < n; j += WIDTH) {
            unsigned f = (j ? 0 : MLX5_WQE_CTRL_FENCE) | (j + 1 == n ? Signal : 0);
            auto h =
                prepare(q, s.pi + 1 + j, false, f, q.dest + j * Bytes, q.peer->data[j], Bytes, q.data_key);
            if (j + 1 == n)
                s.header = h;
        }
        fence();
        SYNC();
        if (!LANE)
            send_group(q, t, n + 1, s.header);
        SYNC();
        if (t.error)
            return;
        scan(q, t, s, 0, n, b, n);
        if (t.error)
            return;
        pos = s.ready;
        if (!LANE) {
            t.redundant = n - pos;
            t.empty += !pos;
        }
        SYNC();
    }
    while (pos < n) {
        unsigned count = n - pos < window ? n - pos : window;
        if (!LANE) {
            if (now() - t.finish > 2000000000ULL)
                t.error = 4;
            if (!t.error && !prefetched) {
                auto h = fetch(q, t, q.pi, pos, count);
                send_group(q, t, 1, h);
            }
        }
        SYNC();
        if (t.error)
            return;
        scan(q, t, s, pos, count, b, n);
        if (t.error)
            return;
        unsigned ready = s.ready;
        prefetched = false;
        if (!ready) {
            if (!LANE) {
                ++t.empty;
                if (b.flags & Pause) {
                    uint64_t begin = now();
                    while (now() - begin < 2000) {
                    }
                }
            }
            SYNC();
            if (b.flags & Probe)
                window = 1;
            continue;
        }
        pos += ready;
        window = n;
        bool tail = (b.flags & Tail) && pos == n;
        prefetched = (b.flags & Piggyback) && pos < n;
        // Merge only if this ready set covers the entire contiguous slot
        // interval. One aligned RDMA read then suffices even with shuffled CIDs.
        bool merge = (b.flags & Merge) && ready == n;
        unsigned reads = merge ? 1 : ready;
        if (!LANE) {
            t.reads += reads;
            t.groups++;
            s.pi = q.pi;
        }
        SYNC();
        for (unsigned j = LANE; j < reads; j += WIDTH) {
            unsigned slot = merge ? 0 : s.slots[j];
            unsigned flags = (j + 1 == reads && !prefetched && !tail) ? Signal : 0;
            auto h = prepare(q, s.pi + j, false, flags, q.dest + slot * Bytes, q.peer->data[slot],
                             (merge ? n : 1) * Bytes, q.data_key);
            if (j + 1 == reads)
                s.header = h;
        }
        fence();
        SYNC();
        if (!LANE) {
            auto h = s.header;
            if (prefetched)
                h = fetch(q, t, s.pi + reads, pos, n - pos);
            if (tail)
                h = prepare(q, s.pi + reads, true, Ordered, &q.local->head, &q.peer->head, 4, q.lkey);
            send_group(q, t, reads + unsigned(prefetched || tail), h);
        }
        SYNC();
        if (t.error)
            return;
    }
    if (!LANE) {
        if (!(b.flags & Tail)) {
            auto h = prepare(q, q.pi, true, Signal, &q.local->head, &q.peer->head, 4, q.lkey);
            send_group(q, t, 1, h);
        }
        t.done = now();
    }
}
#ifdef __CUDACC__
__global__ void issue_kernel(Queue* qs, Time* ts, Batch b, const uint64_t* blocks) {
    unsigned i = blockIdx.x;
    submit(qs[i], ts[i], b, blocks, i);
}
__global__ void finish_kernel(Queue* qs, Time* ts, Batch b) {
    __shared__ Scratch scratch;
    unsigned i = blockIdx.x;
    finish(qs[i], ts[i], scratch, b, i);
}
#endif
