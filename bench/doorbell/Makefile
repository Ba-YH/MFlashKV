CUDA ?= /usr/local/cuda
OUT ?= build/doorbell/read-bench
SRC := bench/doorbell/read.cu src/cuda/batch_kernels.cu src/cuda/local_host.cc

$(OUT): $(SRC) bench/refill.cuh bench/doorbell/Makefile $(wildcard src/cuda/*.cuh src/cuda/*.hpp include/mflashkv/*)
	mkdir -p $(dir $@)
	$(CUDA)/bin/nvcc -O2 -std=c++17 -arch=sm_90 -Iinclude -Isrc/cuda -Ibench \
	    -DMFLASHKV_BACKEND_CUDA -DMFLASHKV_CUDA_LOCAL_ONLY -DMFLASHKV_LOCAL_BENCH -DMFLASHKV_IO_DEPTH=256 \
	    $(SRC) -L$(CUDA)/lib64/stubs -lcuda -o $@

.PHONY: all
all: $(OUT)
