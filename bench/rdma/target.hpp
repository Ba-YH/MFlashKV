#pragma once
#include "link.cuh"

// Generation numbers never wrap in a run. Disk addresses follow the same
// seeded, shuffled pool for every mode in a pair.
struct Batch {
    unsigned seq, pages, qp, offset, flags;
    HD uint16_t base_cid() const { return nvme::advance_cid(0, seq * Max); }
    HD uint16_t cid(unsigned slot) const { return nvme::advance_cid(base_cid(), slot); }
    HD unsigned size(unsigned i) const { return pages / qp + (i < pages % qp); }
    HD unsigned start(unsigned i) const { return i * (pages / qp) + (i < pages % qp ? i : pages % qp); }
    HD unsigned index(unsigned i, unsigned slot) const { return (offset + start(i) + slot) % Pool; }
};
HD void fill(Page& p, const Batch& b, const uint64_t* blocks, unsigned i, unsigned slot) {
    nvme::fill_rw(p.sq[slot], nvme::kRead, b.cid(slot), 1, Bytes * (slot + 1), blocks[b.index(i, slot)], 1);
}

// The CPU owns the SSD's Linux request queue. It only learns that a batch
// is ready via RDMA tail writes and publishes CQ entries in io_getevents order.
struct Target {
    Page* peer;
    int fd;
    const uint64_t* blocks;
    io_context_t ctx{};
    std::atomic<unsigned> wake{0}, completed{0};
    Batch batch{};
    std::thread service;
    unsigned reordered = 0;
    Target(Page* peer, int fd, const uint64_t* blocks) : peer(peer), fd(fd), blocks(blocks) {
        REQUIRE(io_setup(Max * 2, &ctx) == 0);
        service = std::thread([this]() {
            unsigned prev = 0;
            for (;;) {
                unsigned next = wake.load();
                if (next == prev) {
                    __builtin_ia32_pause();
                    continue;
                }
                if (next == ~0u)
                    break;
                handle(batch);
                completed.store(next);
                prev = next;
            }
        });
    }
    ~Target() {
        wake.store(~0u);
        service.join();
        io_destroy(ctx);
    }
    void begin(Batch b) {
        batch = b;
        wake.store(b.seq);
    }
    void wait(unsigned seq) {
        while (completed.load() != seq)
            __builtin_ia32_pause();
    }

    void handle(const Batch b) {
        iocb jobs[Max], *list[Max];
        io_event events[Max];
        unsigned count[N]{}, posted = 0, done = 0, mask = 0;
        auto start = now();
        reordered = 0;
        while (done < b.pages) {
            REQUIRE(now() - start < 5000000000ULL);
            for (unsigned i = 0; i < b.qp; i++) {
                auto& p = peer[i];
                if ((mask >> i) & 1 || __atomic_load_n(&p.tail, __ATOMIC_ACQUIRE) != b.seq)
                    continue;
                mask |= 1u << i;
                const unsigned n = b.size(i);
                for (unsigned j = 0; j < n; j++) {
                    auto& cmd = p.sq[j];
                    REQUIRE(cmd.opcode == nvme::kRead && cmd.cid == b.cid(j) && cmd.nlb == 0 &&
                            cmd.nsid == 1 && cmd.slba == blocks[b.index(i, j)] &&
                            cmd.prp1 == (j + 1) * Bytes);
                    auto& req = jobs[b.start(i) + j];
                    io_prep_pread(&req, fd, p.data[j], Bytes, cmd.slba * Bytes);
                    req.data = reinterpret_cast<void*>(uintptr_t((i << 16) | j));
                    list[j] = &req;
                }
                for (unsigned j = 0; j < n;) {
                    int rc = io_submit(ctx, n - j, list + j);
                    REQUIRE(rc > 0);
                    j += rc;
                }
                posted += n;
            }
            if (posted == done)
                continue;
            int n = io_getevents(ctx, 0, posted - done, events, nullptr);
            REQUIRE(n >= 0);
            for (int k = 0; k < n; k++) {
                REQUIRE(events[k].res == Bytes && !events[k].res2);
                unsigned id = uintptr_t(events[k].data), i = id >> 16, slot = id & 65535;
                REQUIRE(i < b.qp && slot < b.size(i) && count[i] < b.size(i));
                reordered += slot != count[i];
                auto& tag = peer[i].entries[count[i]++].tag;
                __atomic_store_n(&tag, (uint64_t(b.seq) << 32) | b.cid(slot), __ATOMIC_RELEASE);
                done++;
            }
        }
    }
};
