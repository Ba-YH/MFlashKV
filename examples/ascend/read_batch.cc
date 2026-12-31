// Read-only A5 validation. Capture reference bytes before handing the SSD to the target.
#include "runtime.hpp"
#include <algorithm>
#include <chrono>
#include <memory>
#include <sstream>
#include <vector>

namespace {
using namespace mflashkv;
constexpr unsigned capacity = 1024;
constexpr unsigned warmup = 10;

struct ReadStorage {
    IoBatch batch;
    uint32_t count;
    IoRequest requests[capacity];
    IoStatus results[capacity];
    alignas(64) uint8_t pages[capacity][kBlockBytes];
};

unsigned positive(const char* value, unsigned maximum)
{
    const uint64_t n = parse_block(value);
    if (!n || n > maximum)
        throw std::runtime_error(std::string("value out of range: ") + value);
    return unsigned(n);
}

ascend::ReadOptions parse_mode(const std::string& mode)
{
    ascend::ReadOptions o{};
    if (mode.empty() || mode.back() == '+')
        throw std::runtime_error("empty mode");
    std::istringstream input(mode);
    std::string part;
    while (std::getline(input, part, '+')) {
        if (part == "base")
            continue;
        if (part == "chain")
            o.chain_submit = true;
        else if (part == "next")
            o.prefetch_cq = true;
        else if (part == "tail")
            o.tail_ack = true;
        else if (part == "merge")
            o.merge_pages = true;
        else if (part == "joint")
            o.chain_submit = o.prefetch_cq = o.tail_ack = o.merge_pages = true;
        else if (part == "stats")
            o.collect_stats = true;
        else if (part.rfind("probe=", 0) == 0)
            o.probe_entries = positive(part.c_str() + 6, 255);
        else if (part.rfind("pause=", 0) == 0)
            o.backoff_cycles = positive(part.c_str() + 6, UINT32_MAX);
        else if (part.rfind("refill=", 0) == 0)
            o.refill_threshold = positive(part.c_str() + 7, 255);
        else
            throw std::runtime_error("unknown read option: " + part);
    }
    return o;
}

struct Mode {
    std::string name;
    ascend::ReadOptions options;
};

std::vector<std::string> split(const std::string& list)
{
    if (list.empty() || list.back() == ',')
        throw std::runtime_error("empty list entry");
    std::istringstream input(list);
    std::vector<std::string> entries;
    std::string item;
    while (std::getline(input, item, ','))
        entries.push_back(item);
    return entries;
}

void run_case(ascend::IoLink& link, const Mode& mode, uint64_t first, unsigned count, unsigned iterations,
              const std::vector<uint8_t>& reference, ReadStorage* device, aclrtStream stream)
{
    check(ascend::set_read_options(&link, mode.options), "configure read mode");
    const size_t bytes = size_t(count) * kBlockBytes;
    auto host = std::make_unique<ReadStorage>();
    host->batch = {link.device, {device->requests, &device->count, count}, device->results};
    host->count = count;
    const size_t used = offsetof(ReadStorage, pages) + bytes;
    std::vector<double> us;
    us.reserve(iterations);
    uint64_t polls = 0, empty = 0, entries = 0, early = 0, wqes = 0, waits = 0;
    for (unsigned sample = 0; sample < warmup + iterations; ++sample) {
        // Rotate LBAs on every replay. Complement each expected page before I/O
        // so even an all-zero SSD cannot make a missing transfer look successful.
        for (unsigned i = 0; i < count; ++i) {
            const unsigned block = (i + sample) % count;
            host->requests[i] = {block, device->pages[i], 0};
            host->results[i] = {};
            for (unsigned j = 0; j < kBlockBytes; ++j)
                host->pages[i][j] = uint8_t(~reference[block * kBlockBytes + j]);
        }
        check(aclrtMemcpy(device, sizeof(*device), host.get(), used, ACL_MEMCPY_HOST_TO_DEVICE), "upload");
        const auto start = std::chrono::steady_clock::now();
        check(ascend::submit_batches(&device->batch, 1, stream, Operation::Read), "submit");
        check(ascend::finish_batches(&device->batch, 1, stream), "finish");
        check(aclrtSynchronizeStream(stream), "synchronize");
        const auto elapsed = std::chrono::steady_clock::now() - start;
        ascend::LinkStatus info{};
        check(aclrtMemcpy(&info, sizeof(info), link.status, sizeof(info), ACL_MEMCPY_DEVICE_TO_HOST),
              "download link status");
        check(aclrtMemcpy(host.get(), sizeof(*host), device, used, ACL_MEMCPY_DEVICE_TO_HOST), "download");
        for (unsigned i = 0; i < count; ++i) {
            const auto& status = host->results[i];
            const unsigned block = (i + sample) % count;
            if (status.code != IoCode::Success ||
                std::memcmp(host->pages[i], reference.data() + block * kBlockBytes, kBlockBytes)) {
                std::fprintf(stderr, "sample=%u request=%u block=%llu code=%u sct=%u sc=%u fault=%u\n",
                             sample, i, static_cast<unsigned long long>(first + block), unsigned(status.code),
                             unsigned(status.nvme_sct), unsigned(status.nvme_sc), info.fault);
                throw std::runtime_error("read verification failed");
            }
        }
        if (info.fault)
            throw std::runtime_error("link fault after payload transfer");
        if (sample < warmup)
            continue;
        us.push_back(std::chrono::duration<double, std::micro>(elapsed).count());
        if (mode.options.collect_stats) {
            polls += info.cq_polls;
            empty += info.empty_polls;
            entries += info.cq_entries;
            early += info.early_refill_pages;
            wqes += info.udma_wqes;
            waits += info.udma_waits;
        }
    }
    std::sort(us.begin(), us.end());
    std::printf("mode=%s pages=%u warmup=%u samples=%u verified_pages=%llu "
                "host_p50_us=%.3f host_p95_us=%.3f host_p99_us=%.3f\n",
                mode.name.c_str(), count, warmup, iterations,
                static_cast<unsigned long long>(warmup + iterations) * count,
                us[(us.size() - 1) / 2], us[(95 * us.size() - 1) / 100], us[(99 * us.size() - 1) / 100]);
    if (mode.options.collect_stats)
        std::printf("mode=%s pages=%u avg_wqes=%.2f avg_waits=%.2f avg_cq_polls=%.2f "
                    "empty_pct=%.2f avg_cq_bytes=%.2f avg_early_pages=%.2f\n",
                    mode.name.c_str(), count, double(wqes) / iterations, double(waits) / iterations,
                    double(polls) / iterations, polls ? 100.0 * empty / polls : 0.0,
                    16.0 * entries / iterations, double(early) / iterations);
    std::fflush(stdout);
}

void run_reads(char** argv, const std::vector<Mode>& modes, uint64_t first, const std::vector<unsigned>& counts,
               unsigned iterations, void* storage, ReadStorage* device, aclrtStream stream)
{
    const auto count = *std::max_element(counts.begin(), counts.end());
    const size_t bytes = size_t(count) * kBlockBytes;
    std::vector<uint8_t> reference(bytes);
    if (!std::ifstream(argv[9], std::ios::binary).read(reinterpret_cast<char*>(reference.data()), bytes))
        throw std::runtime_error("reference file missing or too short");
    mflashkv_urma_endpoint endpoint{};
    if (!std::ifstream(argv[4], std::ios::binary).read(reinterpret_cast<char*>(&endpoint), sizeof(endpoint)))
        throw std::runtime_error("cannot read target endpoint");

    ascend::LinkOptions options{};
    options.cpu_device = argv[5];
    options.physical_device = std::stoul(argv[6]);
    options.source_eid = argv[7];
    options.first_block = first;
    options.block_count = count;
    ascend::IoLink link{};
    check(ascend::open_link(options, endpoint, storage, &link), "open link");
    for (unsigned n : counts) {
        for (const auto& mode : modes) {
            std::fprintf(stderr, "checking mode=%s pages=%u\n", mode.name.c_str(), n);
            run_case(link, mode, first, n, iterations, reference, device, stream);
        }
    }
    check(ascend::close_link(&link), "close link");
}
} // namespace

int main(int argc, char** argv)
try {
    if (argc != 13) {
        std::fprintf(stderr, "usage: %s RANK DEVICE BOOTSTRAP_URI ENDPOINT CPU_UDMA PHYSICAL_DEVICE NPU_EID "
                             "FIRST_BLOCK REFERENCE COUNTS MODES ITERATIONS\n", argv[0]);
        return 2;
    }
    const auto first = parse_block(argv[8]);
    std::vector<unsigned> counts;
    for (const auto& item : split(argv[10]))
        counts.push_back(positive(item.c_str(), capacity));
    std::vector<Mode> modes;
    for (const auto& name : split(argv[11]))
        modes.push_back({name, parse_mode(name)});
    const auto iterations = positive(argv[12], 1000000);
    return run_symmetric<ReadStorage>(argv, [&](void* storage, ReadStorage* device, aclrtStream stream) {
        run_reads(argv, modes, first, counts, iterations, storage, device, stream);
    });
} catch (const std::exception& e) {
    std::fprintf(stderr, "%s\n", e.what());
    return 1;
}
