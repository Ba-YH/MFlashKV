CUDA ?= /usr/local/cuda-12.8
OUT ?= ../../build/rdma
INCLUDE ?= $(if $(wildcard include/mflashkv/nvme.hpp),include,../../include)
FLAGS := -std=c++17 -O3 -I$(INCLUDE) -libverbs -lmlx5 -laio
SRC := experiment.cu link.cuh protocol.cuh target.hpp $(INCLUDE)/mflashkv/nvme.hpp

all: $(OUT)/check/cpu $(OUT)/gpu

$(OUT)/check/cpu: $(SRC)
	mkdir -p $(OUT)/check
	g++ -x c++ experiment.cu -o $@ $(FLAGS) -pthread -Wall -Wextra
$(OUT)/gpu: $(SRC)
	mkdir -p $(OUT)
	$(CUDA)/bin/nvcc -arch=sm_90 experiment.cu -o $@ $(FLAGS) -lcuda -lcublas -Xcompiler=-pthread
