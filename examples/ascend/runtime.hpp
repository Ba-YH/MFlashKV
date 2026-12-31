#pragma once
#include "mflashkv/ascend.hpp"
#include "shmem.h"
#include <acl/acl.h>
#include <charconv>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <fstream>
#include <stdexcept>
#include <string>

namespace {

void check(int rc, const char* action)
{
    if (rc) throw std::runtime_error(std::string(action) + ": " + std::to_string(rc));
}

uint64_t parse_block(const char* text)
{
    uint64_t block;
    const char* end = text + std::strlen(text);
    const auto parsed = std::from_chars(text, end, block);
    if (parsed.ec != std::errc{} || parsed.ptr != end)
        throw std::runtime_error("expected an unsigned decimal integer");
    return block;
}

template <class Storage, class Work>
int run_symmetric(char** argv, Work work)
{
    int rank = std::stoi(argv[1]);
    if (rank != 0 && rank != 1) throw std::runtime_error("rank must be 0 or 1");
    check(aclInit(nullptr), "initialize ACL");
    check(aclrtSetDevice(std::stoi(argv[2])), "set device");
    aclrtStream stream;
    check(aclrtCreateStream(&stream), "create stream");

    aclshmemx_uniqueid_t id{};
    aclshmemx_init_attr_t attr{};
    attr.my_pe = rank;
    attr.n_pes = 2;
    attr.local_mem_size = 16u << 20;
    attr.comm_args = &id;
    if (std::strlen(argv[3]) >= sizeof(attr.ip_port)) throw std::runtime_error("bootstrap URI too long");
    std::strcpy(attr.ip_port, argv[3]);
    attr.option_attr.data_op_engine_type = ACLSHMEM_DATA_OP_UDMA;
    check(aclshmemx_init_attr(ACLSHMEMX_INIT_WITH_DEFAULT, &attr), "initialize ACLSHMEM");

    void* storage = aclshmem_malloc(mflashkv::ascend::link_storage_bytes());
    auto* device = static_cast<Storage*>(aclshmem_malloc(sizeof(Storage)));
    if (!storage || !device) {
        std::fprintf(stderr, "cannot allocate symmetric HBM\n");
        aclshmem_global_exit(1);
        std::_Exit(1);
    }
    aclshmem_barrier_all();
    if (rank == 0) {
        try {
            work(storage, device, stream);
        } catch (const std::exception& e) {
            std::fprintf(stderr, "%s\n", e.what());
            // An interrupted transfer may still own the pages. Terminate both
            // ranks without freeing symmetric memory underneath that queue.
            aclshmem_global_exit(1);
            std::_Exit(1);
        }
    }
    aclshmem_barrier_all();
    aclshmem_free(device);
    aclshmem_free(storage);
    check(aclshmem_finalize(), "finalize ACLSHMEM");
    check(aclrtDestroyStream(stream), "destroy stream");
    check(aclFinalize(), "finalize ACL");
    return 0;
}

} // namespace
