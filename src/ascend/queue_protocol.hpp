#pragma once
#include "queue.hpp"

#if defined(__CCE_AICORE__)
#define MFLASH_QUEUE_FN __aicore__
#define MFLASH_QUEUE_GM __gm__
#else
#define MFLASH_QUEUE_FN
#define MFLASH_QUEUE_GM
#endif

namespace mflashkv::ascend::protocol {
MFLASH_QUEUE_FN inline void set_status(MFLASH_QUEUE_GM Status& s, Result code, uint16_t raw = 0) {
    s.code = code;
    s.nvme_sct = (raw >> 9) & 7;
    s.nvme_sc = uint8_t(raw >> 1);
    s.reserved = 0;
}
MFLASH_QUEUE_FN inline void fill_status(MFLASH_QUEUE_GM Status* s, unsigned n, Result code) {
    for (unsigned i = 0; i < n; ++i)
        set_status(s[i], code);
}

// Each transfer group returns after local completion. A transport failure faults the link.
template <class Transport>
MFLASH_QUEUE_FN inline bool publish(Transport& xfer, MFLASH_QUEUE_GM Link* l,
                                    MFLASH_QUEUE_GM const Request* r, MFLASH_QUEUE_GM Status* s, unsigned n,
                                    uint8_t op, const uint16_t* recycled = nullptr, unsigned begin = 0) {
    const unsigned lbas = page_bytes / l->geometry.lba_bytes;
    const unsigned tail = l->tail;
    for (unsigned i = 0; i < n; ++i) {
        const uint64_t block = r[begin + i].block_id;
        if (block >= l->geometry.block_count)
            return false;
        // 65535 usable CIDs = 257 generations of 255 slots. Advancing a
        // recycled CID by 255 preserves its slot even across CID wrap.
        static_assert(65535u % (depth - 1) == 0);
        const unsigned slot = recycled ? recycled[i] : i;
        const auto cid = recycled ? nvme::advance_cid(l->slot_cid[slot], depth - 1)
                                  : nvme::advance_cid(l->next_cid, i);
        nvme::fill_rw(l->staging[i], op, cid, l->geometry.nsid, l->geometry.slot_dma[slot],
                      l->geometry.first_block + block, lbas);
    }
    if (op == nvme::kWrite) {
        for (unsigned i = 0; i < n; ++i) {
            if (!xfer.write_page(i, uintptr_t(r[i].address))) {
                l->status.fault = 1;
                return false;
            }
        }
    }
    const unsigned first = n < depth - tail ? n : depth - tail;
    l->doorbell.value = nvme::ring_advance(tail, n, depth);
    // The SQ readback orders the command and payload before the doorbell.
    const bool chain = op == nvme::kRead && l->read.chain_submit;
    const bool ok = chain ? xfer.publish_chain(l, n, first)
                          : xfer.write_sq(tail, l->staging, first) &&
                                (n == first || xfer.write_sq(0, l->staging + first, n - first)) &&
                                xfer.read_sq_word(nvme::ring_advance(tail, n - 1, depth), &l->ordering_word) &&
                                xfer.ring(true, &l->doorbell);
    if (!ok) {
        l->status.fault = 1;
        return false;
    }
    l->tail = l->doorbell.value;
    if (op == nvme::kRead && l->read.refill_threshold && l->batch_count >= depth) {
        for (unsigned i = 0; i < n; ++i) {
            const unsigned slot = recycled ? recycled[i] : i;
            l->slot_request[slot] = begin + i;
            l->slot_cid[slot] = l->staging[i].cid;
        }
    }
    if (!recycled) {
        l->base_cid = l->next_cid;
        l->count = n;
        l->opcode = op;
    }
    l->next_cid = nvme::advance_cid(l->next_cid, n);
    fill_status(s + begin, n, Result::Pending);
    return true;
}

// A snapshot never spans the phase change at the end of the CQ.
MFLASH_QUEUE_FN inline unsigned snapshot_size(unsigned head, unsigned left) {
    return left < depth - head ? left : depth - head;
}

template <class Transport>
MFLASH_QUEUE_FN inline bool retire(Transport& xfer, MFLASH_QUEUE_GM Link* l, MFLASH_QUEUE_GM const Request* r,
                                   MFLASH_QUEUE_GM Status* s, unsigned max_polls, unsigned limit) {
    const bool read = l->opcode == nvme::kRead;
    const bool refill = limit > l->count;
    bool stop = false;
    uint32_t seen[(depth + 31) / 32]{};
    // The prefix holds copied slots waiting for a CQ acknowledgement. Append
    // each new set after it. At most depth - 1 slots can be in either set.
    uint16_t pages[depth];
    unsigned free_count = 0, issued = l->count, done = 0, stale = 0;
    unsigned prefetched = 0;
    const bool collect = read && l->read.collect_stats;
    const unsigned window = read ? l->read.probe_entries : 0;
    bool probe = window != 0;
    while (done < issued && stale < max_polls) {
        const unsigned available = snapshot_size(l->head, issued - done);
        const unsigned n = prefetched ? prefetched : (probe && window < available ? window : available);
        if (!prefetched && !xfer.read_cq(l->head, l->snapshot, n))
            break;
        prefetched = 0;
        unsigned ready = 0, page_count = 0;
        bool invalid = false;
        for (; ready < n; ++ready) {
            const auto& c = l->snapshot[ready];
            if ((c.status & 1u) != l->phase) {
                ++stale;
                break;
            }
            const unsigned distance = nvme::cid_slot(c.cid, l->base_cid);
            const unsigned slot = refill ? distance % (depth - 1) : distance;
            const uint32_t bit = 1u << (slot % 32);
            if (c.sq_id != l->geometry.qid || c.sq_head >= depth || c.cid == 0xffffu || slot >= l->count ||
                (seen[slot / 32] & bit) || (refill && c.cid != l->slot_cid[slot])) {
                invalid = true;
                break;
            }
            seen[slot / 32] |= bit;
            const unsigned index = refill ? l->slot_request[slot] : slot;
            if (c.status >> 1) {
                set_status(s[index], Result::NvmeError, c.status);
                stop = true; // drain outstanding commands without publishing more
            } else if (read) {
                pages[free_count + page_count++] = slot;
            } else {
                set_status(s[index], Result::Success);
            }
        }
        if (invalid)
            break;
        if (collect) {
            ++l->status.cq_polls;
            l->status.cq_entries += n;
            if (!ready)
                ++l->status.empty_polls;
        }
        if (!ready) {
            probe = window != 0;
            if (read && l->read.backoff_cycles && stale < max_polls)
                xfer.backoff(l->read.backoff_cycles);
            continue;
        }
        probe = false;
        if (refill)
            stale = 0; // bound consecutive empty polls during a continuous stream
        done += ready;
        l->head += ready;
        if (l->head == depth) {
            l->head = 0;
            l->phase ^= 1;
        }

        const bool more = !stop && issued < limit;
        const bool ack = done == issued || (more && free_count + page_count >= l->read.refill_threshold);
        if (ack)
            l->doorbell.value = l->head;
        const bool tail = ack && page_count && l->read.tail_ack;
        if (!ack && page_count && l->read.prefetch_cq)
            prefetched = snapshot_size(l->head, issued - done);

        if (page_count) {
            // If the whole wave succeeded, all slots are valid even for shuffled CIDs.
            if (l->read.merge_pages && !refill && page_count == l->count)
                for (unsigned i = 0; i < page_count; ++i)
                    pages[i] = i;
            const auto* group = pages + free_count;
            if (!xfer.read_pages(l, r, group, page_count, refill, prefetched, tail)) {
                l->status.fault = 1;
                break;
            }
            for (unsigned i = 0; i < page_count; ++i) {
                const unsigned slot = group[i];
                set_status(s[refill ? l->slot_request[slot] : slot], Result::Success);
            }
            free_count += page_count;
        }
        if (!ack)
            continue;
        if (!tail && !xfer.ring(false, &l->doorbell)) {
            l->status.fault = 1;
            break;
        }
        if (more) {
            // Both the page transfer and CQ credit return precede slot reuse.
            const unsigned count = free_count < limit - issued ? free_count : limit - issued;
            if (!publish(xfer, l, r, s, count, nvme::kRead, pages, issued)) {
                if (l->status.fault) {
                    fill_status(s + issued, count, Result::TransportError);
                    break;
                }
                stop = true; // invalid block, leave the unsubmitted suffix untouched
            } else {
                for (unsigned i = 0; i < count; ++i)
                    seen[pages[i] / 32] &= ~(1u << (pages[i] % 32));
                if (collect && done < issued)
                    l->status.early_refill_pages += count;
                issued += count;
            }
        }
        free_count = 0;
    }
    if (done != issued || l->status.fault) {
        l->status.fault = 1;
        for (unsigned i = 0; i < issued; ++i)
            if (s[i].code == Result::Pending)
                set_status(s[i], Result::TransportError);
    }
    l->count = 0;
    return !stop && !l->status.fault;
}

template <class Transport>
MFLASH_QUEUE_FN inline void submit(Transport& xfer, MFLASH_QUEUE_GM Link* l, MFLASH_QUEUE_GM const Request* r,
                                   MFLASH_QUEUE_GM Status* s, unsigned n, unsigned capacity, uint8_t op) {
    l->count = 0;
    l->batch_count = n;
    if (!n)
        return;
    if (l->status.fault || n > capacity || (op != nvme::kRead && op != nvme::kWrite)) {
        fill_status(s, n < capacity ? n : capacity,
                    l->status.fault ? Result::TransportError : Result::NotCompleted);
        return;
    }
    const unsigned wave = nvme::wave_size(n, depth);
    if (!publish(xfer, l, r, s, wave, op))
        fill_status(s, wave, l->status.fault ? Result::TransportError : Result::NotCompleted);
    fill_status(s + wave, n - wave, Result::NotCompleted);
}

template <class Transport>
MFLASH_QUEUE_FN inline void finish(Transport& xfer, MFLASH_QUEUE_GM Link* l, MFLASH_QUEUE_GM const Request* r,
                                   MFLASH_QUEUE_GM Status* s, unsigned max_polls) {
    unsigned begin = 0;
    while (l->count) {
        const bool refill = l->opcode == nvme::kRead && l->read.refill_threshold;
        const unsigned next = refill ? l->batch_count : begin + l->count;
        if (!retire(xfer, l, r + begin, s + begin, max_polls, next - begin) || next == l->batch_count)
            break;
        begin = next;
        const unsigned wave = nvme::wave_size(l->batch_count - begin, depth);
        if (!publish(xfer, l, r + begin, s + begin, wave, l->opcode) && l->status.fault)
            fill_status(s + begin, wave, Result::TransportError);
    }
    l->batch_count = 0;
}
} // namespace mflashkv::ascend::protocol
#undef MFLASH_QUEUE_FN
#undef MFLASH_QUEUE_GM
