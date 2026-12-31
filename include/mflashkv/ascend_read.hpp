#pragma once
#include <cstdint>

namespace mflashkv::ascend {
// Experimental, per-link read controls. Zero initialization retains the wave protocol.
struct ReadOptions {
    bool chain_submit = false;   // SQ writes, readback and SQ doorbell in one ordered group
    bool prefetch_cq = false;    // append the next CQ snapshot to payload reads
    bool tail_ack = false;       // append an ordered CQ doorbell to the final payload group
    bool merge_pages = false;    // caller guarantees one registration for adjacent destinations
    bool collect_stats = false;  // collect per-batch counters in LinkStatus
    uint32_t probe_entries = 0;  // initial CQ window and fallback after an empty poll
    uint32_t backoff_cycles = 0; // AIV system counter ticks after an empty poll
    uint32_t refill_threshold = 0; // 0 = waves, 1 = immediate, 2..255 = accumulate free slots
};

// Borrowed device state. Counters describe the last successful read with
// collect_stats enabled. The sticky fault flag is valid for all operations.
struct LinkStatus {
    uint32_t fault = 0;
    uint32_t udma_wqes = 0;
    uint32_t udma_waits = 0;
    uint32_t early_refill_pages = 0; // submitted while older requests remain outstanding
    uint64_t cq_polls = 0;
    uint64_t empty_polls = 0;
    uint64_t cq_entries = 0;         // includes entries beyond the ready prefix
};
} // namespace mflashkv::ascend
