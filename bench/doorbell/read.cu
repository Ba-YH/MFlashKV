#include "mflashkv/io.hpp"
#include "refill.cuh"
#include <algorithm>
#include <cstdio>
#include <cstdlib>
#include <random>
#include <vector>

using namespace mflashkv;
namespace mc = mflashkv;
namespace md = mflashkv::detail;
constexpr unsigned capacity = md::max_requests;
constexpr int scratch_bytes = sizeof(md::LocalReadScratch) + sizeof(IoRequest) * mc::kQueueDepth;

#define CHECK(expr) do { auto err = (expr); if (err) { \
    fprintf(stderr, "%s failed (%d) at line %d\n", #expr, int(err), __LINE__); exit(1); \
} } while (0)

template<class T> T* alloc(size_t n = 1) {
    T* p;
    CHECK(cudaMalloc(&p, n * sizeof(T)));
    return p;
}

__global__ void verify(const IoStatus* status, const uint4* data, const uint4* reference, unsigned* error) {
    const unsigned i = blockIdx.x * blockDim.x + threadIdx.x;
    const auto a = data[i], b = reference[i];
    if (status[blockIdx.x].code != IoCode::Success || a.x != b.x || a.y != b.y || a.z != b.z || a.w != b.w)
        atomicMin(error, blockIdx.x);
}

struct Case {
    unsigned count;
    unsigned batch;
};

int main() {
    setvbuf(stdout, nullptr, _IOLBF, 0);
    char pci[32];
    CHECK(cudaSetDevice(0));
    CHECK(cudaDeviceGetPCIBusId(pci, sizeof(pci), 0));
    fprintf(stderr, "GPU %s\n", pci);
    CHECK(cudaFuncSetAttribute(md::refill, cudaFuncAttributeMaxDynamicSharedMemorySize, scratch_bytes));
    CHECK(cudaFuncSetAttribute(md::refill_batched<32>, cudaFuncAttributeMaxDynamicSharedMemorySize, scratch_bytes));
    CHECK(cudaFuncSetAttribute(md::refill_batched<64>, cudaFuncAttributeMaxDynamicSharedMemorySize, scratch_bytes));
    CHECK(cudaFuncSetAttribute(md::refill_batched<128>, cudaFuncAttributeMaxDynamicSharedMemorySize, scratch_bytes));
    mc::IoLink link;
    mc::LocalLinkOptions options;
    options.timeout_ns = 1000000000;
    CHECK(mc::open_local_link(options, &link));
    CHECK(link.remote.nvme.depth != mc::kQueueDepth);
    auto* output = alloc<uint8_t>(capacity * kBlockBytes);
    auto* reference = alloc<uint8_t>(capacity * kBlockBytes);
    auto* status = alloc<IoStatus>(capacity);
    auto* requests = alloc<IoRequest>(capacity);
    auto* n = alloc<unsigned>();
    auto* error = alloc<unsigned>();
    auto* batch = alloc<IoBatch>();
    IoBatch h{link.device, {requests, n, capacity}, status};
    CHECK(cudaMemcpy(batch, &h, sizeof(h), cudaMemcpyHostToDevice));
    std::vector<IoRequest> items(capacity);
    std::vector<uint8_t> bytes(capacity * kBlockBytes);
    for (unsigned i = 0; i < capacity; ++i) {
        CHECK(fread(&items[i].block_id, 8, 1, stdin) != 1);
        CHECK(fread(&bytes[i * kBlockBytes], kBlockBytes, 1, stdin) != 1);
        items[i].address = output + i * kBlockBytes;
    }
    CHECK(cudaMemcpy(requests, items.data(), capacity * sizeof(IoRequest), cudaMemcpyHostToDevice));
    CHECK(cudaMemcpy(reference, bytes.data(), bytes.size(), cudaMemcpyHostToDevice));
    cudaEvent_t start, issue, end;
    CHECK(cudaEventCreate(&start));
    CHECK(cudaEventCreate(&issue));
    CHECK(cudaEventCreate(&end));
    std::vector<Case> cases;
    for (unsigned size : {256, 512, 1024})
        for (unsigned batch : {1, 32, 64, 128})
            cases.push_back({size, batch});
    puts("round,policy,count,sample,submit_us,finish_us,total_us,cq_rounds,empty_rounds,pages,sq_db,cq_db");
    mc::DeviceLink prev{}, curr{};
    std::mt19937 rng(2026);
    for (int round = 0; round < 3; ++round) {
        std::shuffle(cases.begin(), cases.end(), rng);
        for (auto c : cases) {
            char name[16];
            snprintf(name,sizeof(name),c.batch==1?"refill":"db%u",c.batch);
            fprintf(stderr, "round=%d policy=%s count=%u\n", round, name, c.count);
            CHECK(cudaMemcpy(n, &c.count, sizeof(c.count), cudaMemcpyHostToDevice));
            const uint32_t zero=0;
            CHECK(cudaMemcpy(&static_cast<mc::DeviceLink*>(link.device)->backoff_ns, &zero, sizeof(zero), cudaMemcpyHostToDevice));
            for (int sample = -10; sample < 200; ++sample) {
                // Poison destinations outside the timed region to catch stale successes.
                CHECK(cudaMemset(output, sample & 1 ? 0xa5 : 0x5a, c.count * kBlockBytes));
                CHECK(cudaMemset(error, 0xff, sizeof(unsigned)));
                CHECK(cudaEventRecord(start));
                CHECK(mc::submit_batches(batch, 1, nullptr, Operation::Read));
                CHECK(cudaEventRecord(issue));
                if (c.batch==1) {
                    md::refill<<<1, md::kFinishThreads, scratch_bytes>>>(batch);
                    CHECK(cudaGetLastError());
                } else {
                    if(c.batch==32) md::refill_batched<32><<<1,md::kFinishThreads,scratch_bytes>>>(batch);
                    else if(c.batch==64) md::refill_batched<64><<<1,md::kFinishThreads,scratch_bytes>>>(batch);
                    else md::refill_batched<128><<<1,md::kFinishThreads,scratch_bytes>>>(batch);
                    CHECK(cudaGetLastError());
                }
                CHECK(cudaEventRecord(end));
                verify<<<c.count, kBlockBytes / sizeof(uint4)>>>(status, reinterpret_cast<uint4*>(output),
                    reinterpret_cast<uint4*>(reference), error);
                CHECK(cudaGetLastError());
                unsigned bad;
                CHECK(cudaMemcpy(&bad, error, sizeof(bad), cudaMemcpyDeviceToHost));
                CHECK(cudaMemcpy(&curr, link.device, sizeof(curr), cudaMemcpyDeviceToHost));
                const auto& a = curr.statistics;
                const auto& b = prev.statistics;
                if (bad < c.count || curr.state.fault || a.failures || a.nvme_submitted - b.nvme_submitted != c.count) {
                    fprintf(stderr, "FAILED sample=%d first_bad=%u fault=%u\n", sample, bad, curr.state.fault);
                    return 1;
                }
                if (sample >= 0) {
                    float s, f, t;
                    CHECK(cudaEventElapsedTime(&s, start, issue));
                    CHECK(cudaEventElapsedTime(&f, issue, end));
                    CHECK(cudaEventElapsedTime(&t, start, end));
                    printf("%d,%s,%u,%d,%.3f,%.3f,%.3f,%lu,%lu,%lu,%lu,%lu\n",
                           round, name, c.count, sample, s*1000, f*1000, t*1000, a.cq_reads-b.cq_reads,
                           curr.empty_rounds-prev.empty_rounds, a.data_reads-b.data_reads,
                           a.sq_doorbells-b.sq_doorbells, a.cq_doorbells-b.cq_doorbells);
                }
                prev = curr;
            }
        }
    }
    CHECK(mc::close_link(&link));
}
