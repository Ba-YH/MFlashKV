#pragma once
#include "runtime.hpp"

namespace {

struct BatchStorage {
    mflashkv::IoBatch batch;
    mflashkv::IoRequest request;
    mflashkv::IoStatus result;
    uint32_t count;
    alignas(64) uint8_t page[mflashkv::kBlockBytes];
};

void transfer(mflashkv::Operation operation, char** args, uint64_t block, void* storage,
              BatchStorage* device, aclrtStream stream)
{
    using namespace mflashkv;
    mflashkv_urma_endpoint endpoint{};
    if (!std::ifstream(args[0], std::ios::binary).read(reinterpret_cast<char*>(&endpoint), sizeof(endpoint)))
        throw std::runtime_error("cannot read target endpoint");

    ascend::LinkOptions options{};
    options.cpu_device = args[1];
    options.physical_device = std::stoul(args[2]);
    options.source_eid = args[3];
    const char* file = args[5];

    BatchStorage host{};
    if (operation == Operation::Write) {
        std::ifstream input(file, std::ios::binary);
        if (!input.read(reinterpret_cast<char*>(host.page), sizeof(host.page)) || input.peek() != EOF)
            throw std::runtime_error("input must contain exactly one 4 KiB block");
    }

    ascend::IoLink link{};
    check(ascend::open_link(options, endpoint, storage, &link), "open link");
    host.batch = {link.device, {&device->request, &device->count, 1}, &device->result};
    host.count = 1;
    host.request = {block, device->page, 0};
    check(aclrtMemcpy(device, sizeof(host), &host, sizeof(host), ACL_MEMCPY_HOST_TO_DEVICE), "upload batch");
    check(ascend::submit_batches(&device->batch, 1, stream, operation), "submit");
    check(ascend::finish_batches(&device->batch, 1, stream), "finish");
    check(aclrtSynchronizeStream(stream), "wait for I/O");
    ascend::LinkStatus info{};
    check(aclrtMemcpy(&info, sizeof(info), link.status, sizeof(info), ACL_MEMCPY_DEVICE_TO_HOST),
          "download link status");
    check(ascend::close_link(&link), "close link");
    check(aclrtMemcpy(&host, sizeof(host), device, sizeof(host), ACL_MEMCPY_DEVICE_TO_HOST), "download result");
    if (host.result.code != IoCode::Success)
        throw std::runtime_error("I/O failed: code=" + std::to_string(unsigned(host.result.code)) +
                                 " sct=" + std::to_string(host.result.nvme_sct) +
                                 " sc=" + std::to_string(host.result.nvme_sc));
    if (info.fault)
        throw std::runtime_error("link fault after I/O");
    if (operation == Operation::Read) {
        std::ofstream output(file, std::ios::binary);
        output.write(reinterpret_cast<const char*>(host.page), sizeof(host.page));
        output.close();
        if (!output) throw std::runtime_error("cannot write output block");
    }
}

int run_block_io(mflashkv::Operation operation, int argc, char** argv)
try {
    if (argc != 10) {
        std::fprintf(stderr, "usage: %s RANK DEVICE BOOTSTRAP_URI ENDPOINT CPU_UDMA PHYSICAL_DEVICE NPU_EID BLOCK FILE\n", argv[0]);
        return 2;
    }
    const uint64_t block = parse_block(argv[8]);
    return run_symmetric<BatchStorage>(argv, [&](void* storage, BatchStorage* device, aclrtStream stream) {
        transfer(operation, argv + 4, block, storage, device, stream);
    });
} catch (const std::exception& e) {
    std::fprintf(stderr, "%s\n", e.what());
    return 1;
}

} // namespace
