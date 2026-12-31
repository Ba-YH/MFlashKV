#include "protocol.cuh"

struct Variant {
    const char* name;
    unsigned flags;
    enum Schedule { Direct, Serial, Late, Early } schedule = Direct;
};

const std::vector<Variant> small = {{"base", 0},
                                    {"chain", Chain},
                                    {"deferred", Chain | Deferred},
                                    {"fused", Fused},
                                    {"probe", Probe},
                                    {"pause", Pause},
                                    {"next_cq", Piggyback},
                                    {"tail", Tail},
                                    {"merge", Merge},
                                    {"joint", Chain | Piggyback | Tail | Merge}};
const std::vector<Variant> overlap = {{"serial", 0, Variant::Serial},
                                      {"late", 0, Variant::Late},
                                      {"early", 0, Variant::Early},
                                      {"late_fused", Fused, Variant::Late},
                                      {"late_async_fused", Chain | Deferred | Fused, Variant::Late},
                                      {"late_merge", Merge, Variant::Late},
                                      {"late_joint", Chain | Piggyback | Tail | Merge, Variant::Late},
                                      {"early_joint", Chain | Piggyback | Tail | Merge, Variant::Early}};

#ifdef __CUDACC__
__global__ void stamp(uint64_t* time) {
    *time = now();
}
__global__ void copy_back(Queue* qs, Time* ts, Batch b, unsigned char* hbm) {
    unsigned i = blockIdx.x;
    auto src = (const uint4*)qs[i].dest;
    auto dst = (uint4*)(hbm + b.start(i) * Bytes);
    for (unsigned j = threadIdx.x; j < b.size(i) * Bytes / sizeof(uint4); j += blockDim.x)
        dst[j] = src[j];
    __syncthreads();
    if (!threadIdx.x)
        ts[i].done = now();
}
struct Compute {
    cudaStream_t main, worker;
    cudaEvent_t submitted;
    cublasHandle_t blas;
    uint64_t* markers;
    static constexpr int dim = 2048;
    __half *a, *b, *c;
    float step_us;
    void work(int count) {
        const float alpha = 1.0f, beta = 0.0f;
        for (int i = 0; i < count; i++)
            REQUIRE(cublasGemmEx(blas, CUBLAS_OP_N, CUBLAS_OP_N, dim, dim, dim, &alpha, a, CUDA_R_16F, dim, b,
                                 CUDA_R_16F, dim, &beta, c, CUDA_R_16F, dim, CUBLAS_COMPUTE_32F,
                                 CUBLAS_GEMM_DEFAULT_TENSOR_OP) == CUBLAS_STATUS_SUCCESS);
    }
    void init() {
        CUDA(cudaStreamCreateWithFlags(&main, cudaStreamNonBlocking));
        CUDA(cudaStreamCreateWithFlags(&worker, cudaStreamNonBlocking));
        CUDA(cudaEventCreateWithFlags(&submitted, cudaEventDisableTiming));
        CUDA(cudaMalloc(&markers, 2 * sizeof(uint64_t)));
        REQUIRE(cublasCreate(&blas) == CUBLAS_STATUS_SUCCESS);
        for (auto p : {&a, &b, &c}) {
            CUDA(cudaMalloc(p, dim * dim * sizeof(__half)));
            CUDA(cudaMemset(*p, 0x22, dim * dim * sizeof(__half)));
        }
        REQUIRE(cublasSetStream(blas, main) == CUBLAS_STATUS_SUCCESS);
        work(30);
        cudaEvent_t x, y;
        CUDA(cudaEventCreate(&x));
        CUDA(cudaEventCreate(&y));
        CUDA(cudaEventRecord(x, main));
        work(100);
        CUDA(cudaEventRecord(y, main));
        CUDA(cudaEventSynchronize(y));
        float ms;
        CUDA(cudaEventElapsedTime(&ms, x, y));
        step_us = ms * 10;
        REQUIRE(step_us > 0);
        fprintf(stderr, "calibrated FP16 GEMM %.3f us\n", step_us);
    }
    void invoke(int count, bool parallel) {
        auto stream = parallel ? worker : main;
        if (parallel) {
            CUDA(cudaEventRecord(submitted, main));
            CUDA(cudaStreamWaitEvent(worker, submitted));
        }
        REQUIRE(cublasSetStream(blas, stream) == CUBLAS_STATUS_SUCCESS);
        stamp<<<1, 1, 0, stream>>>(markers);
        work(count);
        stamp<<<1, 1, 0, stream>>>(markers + 1);
    }
};
#endif

struct Experiment {
    Port a{"mlx5_0"}, b{"mlx5_1"};
    Link links[N];
    Queue queues[N];
    Time ts[N];
    uint64_t blocks[Pool];
    using Buffer = unsigned char[Bytes];
    Buffer* ref;
    const char* path = "cpu-check";
#ifdef __CUDACC__
    Queue* qs;
    Time* out;
    uint64_t* ids;
    unsigned char* hbm;
    ibv_mr* direct;
    Compute compute;
    Buffer* result;
#endif
    void init(int fd) {
        REQUIRE((fcntl(fd, F_GETFL) & (O_ACCMODE | O_DIRECT)) == O_DIRECT);
        REQUIRE(posix_memalign((void**)&ref, Bytes, Pool * Bytes) == 0);
        FILE* input = fopen("blocks.txt", "r");
        REQUIRE(input);
        std::set<std::string> distinct;
        for (int i = 0; i < Pool; i++) {
            REQUIRE(fscanf(input, "%lu", blocks + i) == 1);
            REQUIRE(blocks[i] >= 262144 && blocks[i] < 262144 + (1 << 24));
            REQUIRE(pread(fd, ref[i], Bytes, blocks[i] * Bytes) == Bytes);
            distinct.emplace((char*)ref[i], Bytes);
        }
        fclose(input);
        fprintf(stderr, "%zu distinct reference pages\n", distinct.size());
#ifdef __CUDACC__
        REQUIRE(getenv("CUDA_VISIBLE_DEVICES") && *getenv("CUDA_VISIBLE_DEVICES"));
        CUDA(cudaSetDevice(0));
        cudaDeviceProp prop{};
        CUDA(cudaGetDeviceProperties(&prop, 0));
        fprintf(stderr, "GPU %s PCI %02x:%02x.0\n", prop.name, prop.pciBusID, prop.pciDeviceID);
        CUDA(cudaMalloc(&qs, sizeof queues));
        CUDA(cudaMalloc(&out, sizeof ts));
        CUDA(cudaMalloc(&ids, sizeof blocks));
        CUDA(cudaMemcpy(ids, blocks, sizeof blocks, cudaMemcpyHostToDevice));
        CUDA(cudaMalloc(&hbm, Max * Bytes));
        CUDA(cudaMallocHost(&result, Max * Bytes));
        unsigned one = 1;
        direct = nullptr;
        if (cuPointerSetAttribute(&one, CU_POINTER_ATTRIBUTE_SYNC_MEMOPS, (CUdeviceptr)hbm) == CUDA_SUCCESS)
            direct = ibv_reg_mr(a.pd, hbm, Max * Bytes, IBV_ACCESS_LOCAL_WRITE);
        path = direct ? "GPUDirect" : "host-to-HBM";
        fprintf(stderr, "RDMA payload path %s\n", path);
        compute.init();
#endif
        for (int i = 0; i < N; i++)
            links[i].init(a, b, queues[i], i);
    }

    void setup([[maybe_unused]] Batch b) {
#ifdef __CUDACC__
        // Keep the WQ counters on the GPU. Only the destination offsets vary
        // between shapes. Recover counters once before each shape change.
        if (b.seq > 1)
            CUDA(cudaMemcpy(queues, qs, sizeof queues, cudaMemcpyDeviceToHost));
        for (unsigned i = 0; i < b.qp; i++) {
            if (direct) {
                queues[i].dest = hbm + b.start(i) * Bytes;
                queues[i].data_key = direct->lkey;
            } else {
                REQUIRE(mapped(queues[i].dest, b.size(i) * Bytes) == queues[i].dest);
            }
        }
        CUDA(cudaMemcpy(qs, queues, sizeof queues, cudaMemcpyHostToDevice));
#endif
    }

    void execute(Target& target, Batch x, Variant v, unsigned gap, int round, int pair, const char* bus) {
        uint64_t marks[2]{};
        int count = 0;
#ifdef __CUDACC__
        auto stream = compute.main;
        CUDA(cudaMemsetAsync(hbm, 0xa5, x.pages * Bytes, stream));
        if (gap)
            count = std::max(1, int(gap / compute.step_us + 0.5f));
        if (!direct)
            for (unsigned i = 0; i < x.qp; i++)
                memset(a.page[i].data, 0xa5, Bytes * x.size(i));
#endif
#ifndef __CUDACC__
        for (unsigned i = 0; i < x.qp; i++)
            memset(a.page[i].data, 0xa5, Bytes * x.size(i));
#endif
        target.begin(x);
#ifdef __CUDACC__
        if (v.schedule == Variant::Serial)
            compute.invoke(count, false);
        issue_kernel<<<x.qp, 32, 0, stream>>>(qs, out, x, ids);
        if (v.schedule == Variant::Late || v.schedule == Variant::Early)
            compute.invoke(count, v.schedule == Variant::Early);
        finish_kernel<<<x.qp, 32, 0, stream>>>(qs, out, x);
        if (!direct)
            copy_back<<<x.qp, 256, 0, stream>>>(qs, out, x, hbm);
        CUDA(cudaGetLastError());
        CUDA(cudaDeviceSynchronize());
        CUDA(cudaMemcpy(ts, out, sizeof ts, cudaMemcpyDeviceToHost));
        if (gap)
            CUDA(cudaMemcpy(marks, compute.markers, sizeof marks, cudaMemcpyDeviceToHost));
        CUDA(cudaMemcpy(result, hbm, x.pages * Bytes, cudaMemcpyDeviceToHost));
#else
        for (unsigned i = 0; i < x.qp; i++)
            submit(queues[i], ts[i], x, blocks, i);
        for (unsigned i = 0; i < x.qp; i++) {
            Scratch scratch{};
            finish(queues[i], ts[i], scratch, x, i);
        }
#endif
        uint64_t start = UINT64_MAX, submit_end = 0, retire = UINT64_MAX, end = 0;
        Time sum{};
        for (unsigned i = 0; i < x.qp; i++) {
            auto& t = ts[i];
            if (t.error) {
                fprintf(stderr, "seq %u %s qp %u error %d polls %u\n", x.seq, v.name, i, t.error, t.polls);
                exit(2);
            }
            REQUIRE(t.begin <= t.submitted && t.submitted <= t.finish && t.finish <= t.done);
            start = std::min(start, t.begin);
            submit_end = std::max(submit_end, t.submitted);
            retire = std::min(retire, t.finish);
            end = std::max(end, t.done);
            sum.polls += t.polls;
            sum.empty += t.empty;
            sum.cq_bytes += t.cq_bytes;
            sum.waits += t.waits;
            sum.reads += t.reads;
            sum.groups += t.groups;
            sum.redundant += t.redundant;
        }
        target.wait(x.seq);
        for (unsigned i = 0; i < x.qp; i++) {
            auto& src = a.page[i];
            auto& dst = b.page[i];
            REQUIRE(dst.tail == x.seq && dst.head == x.seq);
            unsigned n = x.size(i);
            REQUIRE(!memcmp(&src.readback, dst.sq + n - 1, 8));
            REQUIRE(!memcmp(src.sq, dst.sq, n * 64));
            for (unsigned slot = 0; slot < n; slot++) {
#ifdef __CUDACC__
                auto bytes = result[x.start(i) + slot];
#else
                auto bytes = src.data[slot];
#endif
                if (memcmp(bytes, ref[x.index(i, slot)], Bytes)) {
                    fprintf(stderr, "payload mismatch seq=%u qp=%u slot=%u\n", x.seq, i, slot);
                    exit(3);
                }
            }
        }
        uint64_t duration = std::max(marks[1], end) - (marks[0] ? std::min(start, marks[0]) : start);
        if (pair >= 0)
            printf("%s,%s,%d,%d,%u,%u,%u,%s,%d,%lu,%lu,%lu,%lu,%lu,%u,%u,%u,%u,%u,%u,%u,%u,%u\n", bus, path,
                   round, pair, x.pages, x.qp, gap, v.name, count, submit_end - start, retire - submit_end,
                   end - retire, marks[1] - marks[0], duration, sum.polls, sum.empty, sum.cq_bytes, sum.waits,
                   sum.reads, sum.groups, sum.redundant, target.reordered, x.pages);
    }
};

int main(int argc, char** argv) {
    REQUIRE(argc == 3 && getuid() != 0);
    setvbuf(stdout, nullptr, _IOLBF, 0);
    int fd = atoi(argv[1]);
    Experiment exp;
    exp.init(fd);
    Target target(exp.b.page, fd, exp.blocks);
    puts("disk,path,round,pair,pages,qp,window_us,mode,gemms,submit_ns,gap_ns,finish_ns,compute_ns,total_ns,"
         "polls,empty,cq_bytes,waits,payload_reads,groups,redundant_pages,out_of_order,verified");
#ifdef __CUDACC__
    constexpr int rounds = 3, warmup = 10, samples = 200;
#else
    constexpr int rounds = 1, warmup = 1, samples = 5;
#endif
    unsigned seq = 0;
    for (int r = 0; r < rounds; r++) {
        for (unsigned n : {1, 8, 24, 64, 192, 150}) {
            unsigned qp = n == 150 ? 8 : 1;
            exp.setup({seq + 1, n, qp, 0, 0});
            for (unsigned gap : {0, 100, 500}) {
                if (gap && n != 24 && n != 150 && n != 192)
                    continue;
                auto& list = gap ? overlap : small;
                fprintf(stderr, "round %d pages %u queues %u compute %u us\n", r, n, qp, gap);
                for (int j = -warmup; j < samples; j++) {
                    unsigned offset = ((j + warmup + r * 257) * 197) % Pool;
                    for (unsigned k = 0; k < list.size(); k++) {
                        auto v = list[(j + warmup + k + r) % list.size()];
                        Batch x = {++seq, n, qp, offset, v.flags};
                        exp.execute(target, x, v, gap, r, j, argv[2]);
                    }
                }
            }
        }
    }
    fprintf(stderr, "passed %u batches including warmup\n", seq);
}
