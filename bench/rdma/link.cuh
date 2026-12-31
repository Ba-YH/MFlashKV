#pragma once
#include "mflashkv/nvme.hpp"
#include <infiniband/mlx5dv.h>
#include <chrono>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <string>
#include <set>
#include <unistd.h>
#ifdef __CUDACC__
#include <cuda_runtime.h>
#define HD __host__ __device__
#define CUDA(x)                                                                                              \
    do {                                                                                                     \
        auto e = (x);                                                                                        \
        if (e) {                                                                                             \
            fprintf(stderr, "%s: %s\n", #x, cudaGetErrorString(e));                                          \
            exit(2);                                                                                         \
        }                                                                                                    \
    } while (0)
#else
#define HD
#endif
#define REQUIRE(x)                                                                                           \
    do {                                                                                                     \
        if (!(x)) {                                                                                          \
            perror(#x);                                                                                      \
            exit(1);                                                                                         \
        }                                                                                                    \
    } while (0)
using namespace mflashkv;

#include <atomic>
#include <algorithm>
#include <thread>
#include <vector>
#include <libaio.h>
#include <fcntl.h>
#ifdef __CUDACC__
#include <cuda.h>
#include <cuda_fp16.h>
#include <cublas_v2.h>
#endif

// Based on the two-port RC path in mflashkv-read-1213a/02-chain.
// A batch occupies one linear region on each QP. seq identifies the
// generation. The SSD service publishes each completion in one aligned store.
constexpr int N = 8, Max = 192, Bytes = 4096, Pool = 1024;
struct alignas(16) Cqe {
    uint64_t reserved;
    uint64_t tag; // generation:32 | status:16 | command id:16
};
struct alignas(4096) Page {
    nvme::Command sq[Max];
    Cqe entries[Max];
    unsigned tail, head;
    uint64_t readback;
    alignas(4096) unsigned char data[Max][Bytes];
};
struct Port {
    ibv_context* ctx = nullptr;
    ibv_pd* pd;
    ibv_port_attr attr{};
    ibv_mr* mr;
    Page* page;
    explicit Port(const char* name) {
        int count;
        auto** list = ibv_get_device_list(&count);
        REQUIRE(list);
        for (int i = 0; i < count; i++)
            if (!strcmp(ibv_get_device_name(list[i]), name))
                ctx = ibv_open_device(list[i]);
        ibv_free_device_list(list);
        REQUIRE(ctx && !ibv_query_port(ctx, 1, &attr) && attr.state == IBV_PORT_ACTIVE && attr.lid);
        pd = ibv_alloc_pd(ctx);
        REQUIRE(pd);
        page = new Page[N]{};
        mr = ibv_reg_mr(pd, page, sizeof(Page) * N,
                        IBV_ACCESS_LOCAL_WRITE | IBV_ACCESS_REMOTE_READ | IBV_ACCESS_REMOTE_WRITE);
        REQUIRE(mr);
        fprintf(stderr, "%s lid=%u\n", name, attr.lid);
    }
    ibv_qp* create() {
        auto cq = ibv_create_cq(ctx, 64, nullptr, nullptr, 0);
        REQUIRE(cq);
        ibv_qp_init_attr_ex init{};
        init.qp_type = IBV_QPT_RC;
        init.pd = pd;
        init.comp_mask = IBV_QP_INIT_ATTR_PD;
        init.send_cq = init.recv_cq = cq;
        init.cap = {256, 1, 1, 1, 0};
        mlx5dv_qp_init_attr dv{};
        dv.comp_mask = MLX5DV_QP_INIT_ATTR_MASK_QP_CREATE_FLAGS;
        dv.create_flags = MLX5DV_QP_CREATE_DISABLE_SCATTER_TO_CQE;
        auto qp = mlx5dv_create_qp(ctx, &init, &dv);
        REQUIRE(qp);
        ibv_qp_attr a{};
        a.qp_state = IBV_QPS_INIT;
        a.port_num = 1;
        a.qp_access_flags = IBV_ACCESS_REMOTE_READ | IBV_ACCESS_REMOTE_WRITE;
        REQUIRE(!ibv_modify_qp(qp, &a, IBV_QP_STATE | IBV_QP_PORT | IBV_QP_PKEY_INDEX | IBV_QP_ACCESS_FLAGS));
        return qp;
    }
};
void connect_qp(ibv_qp* q, ibv_qp* peer, int lid) {
    ibv_qp_attr a{};
    a.qp_state = IBV_QPS_RTR;
    a.dest_qp_num = peer->qp_num;
    a.path_mtu = IBV_MTU_1024;
    a.ah_attr.port_num = 1;
    a.ah_attr.dlid = lid;
    a.max_dest_rd_atomic = 16;
    a.min_rnr_timer = 12;
    REQUIRE(!ibv_modify_qp(q, &a,
                           IBV_QP_STATE | IBV_QP_AV | IBV_QP_PATH_MTU | IBV_QP_DEST_QPN | IBV_QP_RQ_PSN |
                               IBV_QP_MAX_DEST_RD_ATOMIC | IBV_QP_MIN_RNR_TIMER));
    a = {};
    a.qp_state = IBV_QPS_RTS;
    a.timeout = 14;
    a.retry_cnt = a.rnr_retry = 3;
    a.max_rd_atomic = 16;
    REQUIRE(!ibv_modify_qp(q, &a,
                           IBV_QP_STATE | IBV_QP_TIMEOUT | IBV_QP_RETRY_CNT | IBV_QP_RNR_RETRY |
                               IBV_QP_SQ_PSN | IBV_QP_MAX_QP_RD_ATOMIC));
}

struct Queue {
    volatile uint32_t *sqdb, *cqdb;
    volatile uint8_t* cq;
    volatile uint64_t* uar;
    unsigned size, stride, flip;

    Page *local, *peer;
    volatile uint64_t* wq;
    unsigned capacity, qpn, lkey, rkey, pi, ci;
    unsigned char* dest;
    unsigned data_key, db;
};
struct Time {
    uint64_t begin, submitted, finish, done;
    unsigned polls, empty, cq_bytes, waits, reads, groups, redundant;
    int error;
};
HD uint64_t now() {
#ifdef __CUDA_ARCH__
    uint64_t t;
    asm volatile("mov.u64 %0, %%globaltimer;" : "=l"(t));
    return t;
#else
    using namespace std::chrono;
    return duration_cast<nanoseconds>(steady_clock::now().time_since_epoch()).count();
#endif
}
HD void fence() {
#ifdef __CUDA_ARCH__
    __threadfence_system();
#else
    __sync_synchronize();
#endif
}
HD unsigned be(unsigned v) {
#ifdef __CUDA_ARCH__
    return __byte_perm(v, 0, 0x0123);
#else
    return __builtin_bswap32(v);
#endif
}
HD void post(Queue q, unsigned pi, unsigned db, uint64_t header) {
    fence();
    *q.sqdb = be(pi & 65535);
    fence();
    auto p = q.uar + (db & 1) * q.flip;
#ifdef __CUDA_ARCH__
    asm volatile("st.global.mmio.relaxed.sys.u64 [%0], %1;" ::"l"(p), "l"(header) : "memory");
#else
    *p = header;
#endif
    fence();
}
HD int wait_cq(Queue q, unsigned ci, unsigned expected) {
    auto c = q.cq + (ci % q.size + 1) * q.stride - 64;
    auto start = now();
    for (;;) {
        auto op = c[63];
        if ((op & 1) == ((ci / q.size) & 1) && (op >> 4) != 15) {
            fence();
            if (op >> 4 || (op & 12))
                return 100 + op;
            if (unsigned((c[60] << 8) | c[61]) != (expected & 65535))
                return 2;
            *q.cqdb = be((ci + 1) & 0xffffff);
            fence();
            return 0;
        }
        if (now() - start > 500000000ULL)
            return 3;
    }
}
#ifdef __CUDACC__
template <class T> T* mapped(T* ptr, unsigned len, bool mmio = false) {
    auto start = uintptr_t(ptr) & ~uintptr_t(4095);
    auto size = (uintptr_t(ptr) + len - start + 4095) & ~uintptr_t(4095);
    for (uintptr_t p = start; p < start + size; p += 4096) {
        auto status =
            cudaHostRegister((void*)p, 4096, cudaHostRegisterMapped | (mmio ? cudaHostRegisterIoMemory : 0));
        if (status == cudaErrorHostMemoryAlreadyRegistered)
            cudaGetLastError();
        else
            CUDA(status);
    }
    void* device;
    CUDA(cudaHostGetDevicePointer(&device, (void*)start, 0));
    REQUIRE(device == (void*)start || size == 4096);
    return (T*)(uintptr_t(device) + uintptr_t(ptr) - start);
}
#endif
struct Link {
    mlx5dv_qp sq{};
    mlx5dv_cq cq{};
    ibv_qp* tx;
    void init(Port& a, Port& b, Queue& q, int i) {
        tx = a.create();
        auto rx = b.create();
        connect_qp(tx, rx, b.attr.lid);
        connect_qp(rx, tx, a.attr.lid);
        mlx5dv_obj obj{};
        obj.qp.in = tx;
        obj.qp.out = &sq;
        obj.cq.in = tx->send_cq;
        obj.cq.out = &cq;
        REQUIRE(!mlx5dv_init_obj(&obj, MLX5DV_OBJ_QP | MLX5DV_OBJ_CQ));
        REQUIRE(sq.sq.stride == 64 && sq.sq.wqe_cnt >= 256 && sq.bf.reg && cq.cqe_size >= 64);
        q = {(uint32_t*)sq.dbrec + 1,
             (uint32_t*)cq.dbrec,
             (uint8_t*)cq.buf,
             (uint64_t*)sq.bf.reg,
             cq.cqe_cnt,
             cq.cqe_size,
             unsigned(sq.bf.size / 8),
             a.page + i,
             b.page + i,
             (uint64_t*)sq.sq.buf,
             sq.sq.wqe_cnt,
             tx->qp_num,
             a.mr->lkey,
             b.mr->rkey,
             0,
             0,
             &a.page[i].data[0][0],
             a.mr->lkey,
             0};
#ifdef __CUDACC__
        q.sqdb = mapped(q.sqdb, 4);
        q.cqdb = mapped(q.cqdb, 4);
        q.cq = mapped(q.cq, q.size * q.stride);
        q.uar = mapped(q.uar, 8 + sq.bf.size, true);
        q.wq = mapped(q.wq, q.capacity * 64);
        // The NIC and GPU must use the same virtual address for control buffers.
        REQUIRE(mapped(q.local, offsetof(Page, data)) == q.local);
#endif
    }
};
HD uint64_t be64(uint64_t x) {
    return (uint64_t(be(x)) << 32) | be(x >> 32);
}

// Each transfer fits in a single 64 B mlx5 WQE. One CQE per posted group.
HD uint64_t prepare(const Queue& q, unsigned index, bool write, unsigned flags, const void* local,
                    const void* remote, unsigned len, unsigned key) {
    auto w = q.wq + (index % q.capacity) * 8;
    unsigned op = write ? MLX5_OPCODE_RDMA_WRITE : MLX5_OPCODE_RDMA_READ;
    uint64_t header = be(((index & 65535) << 8) | op) | (uint64_t(be((q.qpn << 8) | 3)) << 32);
    w[0] = header;
    w[1] = uint64_t(flags) << 24;
    w[2] = be64(uintptr_t(remote));
    w[3] = be(q.rkey);
    w[4] = be(len) | (uint64_t(be(key)) << 32);
    w[5] = be64(uintptr_t(local));
    return header;
}
constexpr unsigned Signal = MLX5_WQE_CTRL_CQ_UPDATE;
constexpr unsigned Ordered = Signal | MLX5_WQE_CTRL_FENCE;
HD bool send_group(Queue& q, Time& t, unsigned count, uint64_t header) {
    q.pi += count;
    post(q, q.pi, q.db++, header);
    ++t.waits;
    t.error = wait_cq(q, q.ci++, q.pi - 1);
    return !t.error;
}
