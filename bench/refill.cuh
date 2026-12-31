#pragma once
#include "local.cuh"

namespace mflashkv::cuda::detail {
inline constexpr unsigned max_requests = 1024;
static_assert(kQueueDepth == 256);

// Read-only experiment. The normal issue kernel posts the first D-1 reads.
// Each CID identifies a request across the entire batch, even after slot reuse.
template <unsigned DoorbellBatch>
__device__ inline bool drain(const IoBatch& b, DeviceLink* q, LocalReadScratch& scratch,
                             IoRequest* active, int* slot_of, int* free_slots) {
    const auto L = group();
    const auto wave = q->state.submit;
    const auto nv = q->remote.nvme;
    auto& state = q->state.nvme;
    auto& stats = q->statistics;
    const auto count = *b.requests.count;
    if (!wave.count || wave.op != Operation::Read || count > max_requests || count > b.requests.capacity ||
        nv.depth != kQueueDepth || wave.count != nvme::wave_size(count, nv.depth))
        return false;
    for (unsigned i = L.rank; i < wave.count; i += 32) {
        active[i] = b.requests.items[i];
        slot_of[i] = i;
    }
    sync(L);
    unsigned issued = wave.count, done = 0, cq_pending = 0, free_count = 0;
    auto* cq = reinterpret_cast<const nvme::Completion*>(q->remote.memory.cq.addr);
    auto* sq = reinterpret_cast<nvme::Command*>(q->remote.memory.sq.addr);
    while (done < count) {
        if (bcast(L, now_ns()) > wave.deadline_ns)
            return false;
        const auto head = state.cq_head, phase = state.cq_phase;
        uint64_t entry = 0;
        if (L.rank < issued - done) {
            auto* cqe = cq + nvme::ring_advance(head, L.rank, nv.depth);
            asm volatile("ld.acquire.sys.global.u64 %0, [%1];" : "=l"(entry)
                         : "l"(reinterpret_cast<const uint64_t*>(cqe) + 1) : "memory");
        }
        const unsigned status = entry >> 48;
        const unsigned live = __ballot_sync(L.mask, L.rank < issued - done &&
            (status & 1) == (phase ^ (head + L.rank >= nv.depth)));
        const unsigned ready = ~live ? __ffs(~live) - 1 : 32;
        if (!L.rank) {
            ++stats.cq_reads;
            q->empty_rounds += !ready;
        }
        if (!ready)
            continue;
        const bool take = L.rank < ready;
        const auto id = nvme::cid_slot(uint16_t(entry >> 32), wave.base_cid);
        if (__any_sync(L.mask, take && (id >= issued || status >> 1 || uint16_t(entry >> 16) != nv.qid ||
                                        uint16_t(entry) >= nv.depth)))
            return false;
        const int slot = take ? atomicExch(slot_of + id, -1) : -1;
        if (__any_sync(L.mask, take && (slot < 0 || unsigned(slot) >= wave.count)))
            return false;
        if (take)
            scratch.slots[L.rank] = slot;
        dispatch_slots<true>(q, L, scratch, active, ready);
        // All TMA workers have finished. Return CQ credits before ringing SQ.
        if (take)
            b.results[id] = {IoCode::Success};
        for (unsigned i = L.rank; i < ready; i += L.size)
            free_slots[free_count + i] = scratch.slots[i];
        sync(L);
        free_count += ready;
        done += ready;
        if (!L.rank) {
            state.cq_head = nvme::ring_advance(head, ready, nv.depth);
            state.cq_phase = phase ^ (head + ready >= nv.depth);
        }
        cq_pending += ready;
        // Wait to replenish slots until their CQ entries are acknowledged.
        // Otherwise new commands could finish into CQEs that wrap over
        // consumed-but-unacknowledged entries.
        if (cq_pending >= DoorbellBatch || done == count) {
            if (!L.rank) {
                nvme_doorbell(q->remote.memory.cqdb.addr, state.cq_head);
                ++stats.cq_doorbells;
            }
            cq_pending = 0;
            sync(L);
            const auto n = min(free_count, count - issued);
            bool bad_block = false;
            for (unsigned i = L.rank; i < n; i += L.size)
                bad_block |= b.requests.items[issued + i].block_id >= nv.block_count;
            if (__any_sync(L.mask, bad_block))
                return false;
            for (unsigned i = L.rank; i < n; i += L.size) {
                const auto next = issued + i;
                const auto slot = unsigned(free_slots[i]);
                const auto r = b.requests.items[next];
                active[slot] = r;
                slot_of[next] = slot;
                auto cmd = block_command(q, Operation::Read, slot, r.block_id);
                cmd.cid = nvme::advance_cid(wave.base_cid, next);
                sq[nvme::ring_advance(state.sq_tail, i, nv.depth)] = cmd;
                b.results[next] = {IoCode::Pending};
            }
            sync(L);
            if (n) {
                if (!L.rank) {
                    state.sq_tail = nvme::ring_advance(state.sq_tail, n, nv.depth);
                    state.next_cid = nvme::advance_cid(state.next_cid, n);
                    nvme_doorbell(q->remote.memory.sqdb.addr, state.sq_tail);
                    stats.nvme_submitted += n;
                    ++stats.sq_doorbells;
                    ++stats.batches;
                }
                issued += n;
                free_count -= n;
            }
        }
        sync(L);
    }
    return true;
}

__global__ void __launch_bounds__(kFinishThreads) refill(const IoBatch* batches) {
    __shared__ int slot_of[max_requests];
    __shared__ int free_slots[max_requests];
    auto& scratch = local_read_scratch();
    auto* active = reinterpret_cast<IoRequest*>(&scratch + 1);
    const auto b = batches[0];
    auto* q = static_cast<DeviceLink*>(b.link);
    init_read_barriers(scratch);
    if (threadIdx.x >= 32) {
        local_read_worker<true>(q, scratch, nullptr);
        return;
    }
    const bool ok = drain<1>(b, q, scratch, active, slot_of, free_slots);
    if (!threadIdx.x) {
        if (!ok) {
            ++q->statistics.failures;
            q->state.fault = 1;
        }
        q->state.submit.count = 0;
        scratch.count = 0;
    }
    read_barrier<1>();
}

template <unsigned DoorbellBatch>
__global__ void __launch_bounds__(kFinishThreads) refill_batched(const IoBatch* batches) {
    static_assert(DoorbellBatch == 32 || DoorbellBatch == 64 || DoorbellBatch == 128);
    static_assert(DoorbellBatch + 31 < kQueueDepth,
                  "the pending CQ acknowledgement batch must leave ring credits available");
    __shared__ int slot_of[max_requests];
    __shared__ int free_slots[max_requests];
    auto& scratch = local_read_scratch();
    auto* active = reinterpret_cast<IoRequest*>(&scratch + 1);
    const auto b = batches[0];
    auto* q = static_cast<DeviceLink*>(b.link);
    init_read_barriers(scratch);
    if (threadIdx.x >= 32) {
        local_read_worker<true>(q, scratch, nullptr);
        return;
    }
    const bool ok = drain<DoorbellBatch>(b, q, scratch, active, slot_of, free_slots);
    if (!threadIdx.x) {
        if (!ok) {
            ++q->statistics.failures;
            q->state.fault = 1;
        }
        q->state.submit.count = 0;
        scratch.count = 0;
    }
    read_barrier<1>();
}
} // namespace mflashkv::cuda::detail
