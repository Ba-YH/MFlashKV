# 在 A5 上验证 MFlashKV 批量读

**Agent 请从 [A5 读优化验证任务书](ascend-agent.md) 开始。** 本文用于准备环境、查阅开关和恢复设备。执行任务书中的对照实验时，跳过本文第 4 节的示例命令。

这个分支在 Ascend 950 AIV 上实现了可选的 UDMA 读优化。SSD 先把数据写入同机 CPU 通过 URMA 注册的 DRAM 槽，AIV 检查 NVMe 完成项后，再通过 UDMA 拉到对称 HBM。每页 4 KiB，队列深度 256，最多同时保留 255 个请求。现有 URMA target 和端点格式不变。

**当前状态**　默认关闭全部优化，等待 A5 编译和实机验证。[H100 数据](../bench/README.md)只供参考。下面的工具只提交 NVMe 读命令，仍需独占一块专用测试盘。它不会自动接管、重置或恢复 SSD。

## 1. 在 A5 主机上构建

使用同机的两张可见 NPU 和一个可用的 CPU URMA 设备。需要 AArch64 Linux、Bisheng、libRA、liburma、运行中内核对应的构建树和 UBCORE。按实际路径修改环境变量。上游构建使用 CANN 9.2.0 和 hcomm 9.2.2 的 HCCP 头文件。ACLSHMEM 的源码要匹配已安装的库版本。

```bash
git clone https://github.com/Ba-YH/MFlashKV.git
cd MFlashKV
git rev-parse HEAD
source /path/to/cann/set_env.sh
export SHMEM_SRC=/path/to/shmem
export SHMEM_PREFIX="$SHMEM_SRC/install/shmem"
export HCCP_INCLUDE=/path/to/hcomm/src/base_comm/resources/hccp/inc/network
export LD_LIBRARY_PATH="$SHMEM_PREFIX/lib:${LD_LIBRARY_PATH:-}"
make -C src/ascend check-deps && make -j ascend
make target TRANSPORT=urma
```

`check-deps` 只检查文件路径。构建会生成 `build/ascend/read_batch` 和 `target/target_ctl` 等文件。已有应用请同步重编库和调用方，通过 `link_storage_bytes()` 获取设备侧空间大小。

## 2. 在原生驱动仍绑定时保存参照数据

先读[独占控制器注意事项](../target/README.md#exclusive-controller-parameters)。核对 BDF、序列号、所有命名空间和驱动绑定，确认没有挂载、交换分区、文件系统或其他使用者，且 `getconf PAGESIZE` 输出 4096。只使用允许独占和读取的测试盘。

将 `NAMESPACE` 设为该盘 NSID 1 的整段块设备路径，`FIRST_BLOCK` 设为十进制的起始 4 KiB 块号，`PRIVATE_PARENT` 指向另一块盘上仓库之外的私有目录。所选范围需有至少 1024 个块，优先选每页内容各异的已知测试数据，便于发现错页。全零数据无法揭示页间互换。

```bash
umask 077
RUN_DIRECTORY=$(mktemp -d "${PRIVATE_PARENT:?}/mflashkv.XXXXXXXX") || exit 1
REFERENCE="$RUN_DIRECTORY/reference.bin"
export ENDPOINT="$RUN_DIRECTORY/endpoint.bin"
sudo dd if="${NAMESPACE:?}" bs=4096 skip="${FIRST_BLOCK:?}" count=1024 \
    iflag=fullblock status=none > "$REFERENCE" || exit 1
test "$(stat -c %s "$REFERENCE")" -eq 4194304 || exit 1
```

参照文件包含原始盘数据，端点文件包含访问凭据。两者都只保存在这台机器的私有目录中。

## 3. 准备新的 QID

按[上游 Ascend 步骤](../README.md#ascend)核对并设置变量。确认测试盘离线后，按所在平台的操作流程解绑原生驱动并阻止自动重绑。确认 `SSD_BDF` 和 `SSD_SERIAL` 与上一步完全相符。下列命令中的 `target_ctl` 需要 `CAP_SYS_RAWIO` 和设备文件访问权限，生成的端点须可由执行示例的用户读取。

```bash
sudo insmod target/mflashkv_target.ko bdfs="${SSD_BDF:?}" serials="${SSD_SERIAL:?}" \
    hca="${CPU_UDMA:?}" urma_eid="${CPU_EID:?}" queue_count=1 queue_depth=256
target/target_ctl prepare-urma 0 1 "$ENDPOINT"
```

| 环境变量 | 含义 |
|---|---|
| `DEVICE`、`PEER_DEVICE` | 两个不同的 ACL 逻辑设备号。rank 0 执行 I/O，rank 1 参与 ACLSHMEM 初始化、对称分配和退出 |
| `PHYSICAL_DEVICE`、`NPU_EID` | rank 0 的 HCCP 物理设备 ID 和源 EID，EID 用 IPv6 文本 |
| `CPU_UDMA`、`CPU_EID` | 注册 DRAM 和门铃的 CPU URMA 设备和本地 EID |
| `SHMEM_UID_SESSION_ID` | 两个 rank 共用的空闲本地地址和端口，每次重启选择可用端口 |
| `ENDPOINT` | 本次 prepare-urma 生成的全新端点路径 |

```bash
export DEVICE PEER_DEVICE PHYSICAL_DEVICE NPU_EID CPU_UDMA ENDPOINT
export SHMEM_UID_SESSION_ID=127.0.0.1:49001
```

## 4. 在同一条链路上比较

**每次准备好全新 QID 后只执行下列一组命令。** 脚本启动两个 rank，按页数和模式依次执行，前一组完成并同步后再切换。进程退出后重新运行脚本前，需要先按第 5 节停止并重新初始化 target，重新生成端点，换一个空闲端口。

首次建议使用较小的诊断组。它覆盖单页、普通批量、队列上限和首次补发。

```bash
examples/ascend/run_read_batch.sh "$FIRST_BLOCK" "$REFERENCE" \
    1,24,255,256 base+stats,probe=4+stats,refill=1+stats 10
```

在专用测试平台确认可以试验混合读写 WQE 和 MMIO 顺序后，比较各项优化。可将不同模式放在同一次调用里，避免反复重建链路。

```bash
examples/ascend/run_read_batch.sh "$FIRST_BLOCK" "$REFERENCE" \
    1,24,192,255,256,512,1024 \
    base,probe=4,probe=4+pause=100,next,merge,refill=1,refill=64,chain,tail,joint,joint+refill=64 200
```

参数依次为起始块、参照文件、页数列表（1–1024）、模式列表和每组测量次数（1–1000000）。每组额外预热 10 次。列表内不加空格，模式内用 `+` 组合。页数不超过 255 时，`refill` 保持一批完成。

| 模式 | `ReadOptions` 字段 | 行为 |
|---|---|---|
| `base` | 全部关闭 | 按批完成，逐步等待 SQ 写入、读回和门铃 |
| `chain` | `chain_submit` | 把 SQ 写入、最后一条命令首字读回和 SQ 门铃组成一组，跨环尾时分两段写 SQ |
| `probe=N` | `probe_entries` | 开始或查空后先读至多 N 项，有进展后恢复大窗口，N 为 1–255 |
| `pause=N` | `backoff_cycles` | 查空后等待 N 个 AIV 系统计数器刻度，单位由芯片决定 |
| `next` | `prefetch_cq` | 在搬页组末尾提前读取下一段 CQ，遇到 CQ 确认点或环尾会调整范围 |
| `tail` | `tail_ack` | 用有序的 CQ 门铃结束搬页组，共享一次 UDMA 完成等待 |
| `merge` | `merge_pages` | 仅合并已完成、DRAM 槽与 HBM 目的地址同时连续的页 |
| `refill=N` | `refill_threshold` | 回收 N 个可用槽后补发，剩余请求全部完成时也会补发，N 为 1–255 |
| `joint` | 前述四个布尔优化开关 | 等价于 `chain+next+tail+merge` |
| `stats` | `collect_stats` | 额外采集各批次计数，可组合为 `base+stats`、`joint+refill=1+stats` 等 |

每轮在选定范围内轮换起始 LBA，传入连续 HBM 页，读之前把每个目标字节设为参照值的反码。预热和测量均逐项检查 `IoStatus`、全部 4096 字节和链路故障位。首个失败会输出当前模式、页数及可用的错误信息并退出。遇到故障时保留现场信息，停止使用该 QID。

- `verified_pages` 含预热。主机侧 P50、P95、P99 从提交前计到 finish 后流同步返回，单位为微秒，排除数据准备、上传、下载和比较。它们包括内核启动与主机等待时间。
- `stats` 输出每个测量批次的平均 WQE 数、UDMA 完成等待次数、CQ 快照次数、快照字节数和仍有旧请求在途时补发的页数。`empty_pct` 为全部测量快照中首项未就绪的比例。计数器会影响时间，对比延迟时统一关闭。
- 若 `avg_early_pages` 为零，当前负载没有发生提前补发。若 `avg_cq_bytes` 下降同时 `avg_cq_polls` 增加，应结合延迟判断探测窗口的收益。建议保存提交号、软件版本、SSD 型号和模式顺序，换序复测以识别缓存与预热影响。

## 5. 退出和恢复

确认两个 rank 已退出，再执行 `target/target_ctl stop 0`。只有 STOP 成功才能卸载 `mflashkv_target`。如需重新连接，重新装载模块，使用新的端点文件。结束实验后恢复原生驱动绑定并核对设备身份。若 STOP 失败，保留模块和活动内存，处理错误后重试。见[恢复步骤](../README.md#restore-an-exclusive-ssd)。

## 应用接入和顺序约束

在已有建链参数上选用开关。以下片段假设 `options` 已设置设备、EID 和范围，`storage` 指向按当前库大小分配的对称 HBM。

```cpp
mflashkv::ascend::IoLink link{};
options.read.probe_entries = 4;
options.read.refill_threshold = 64;
options.read.collect_stats = true;
int rc = mflashkv::ascend::open_link(options, endpoint, storage, &link);
```

按[接口说明](../API_IOLINK.md#ascend)检查返回值和资源生命周期。只有在所有持有者完成同步后，才可对空闲链路调用 `set_read_options(&link, {})` 来恢复默认值。每个 QID 只允许一个所有者。启用 `merge_pages` 时，调用方须保证地址连续的目标页在同一个 HBM 注册范围内。示例将所有页放在一次对称分配中。

实现沿用专用 HCCP jetty，直接写原始 WQE。[ACLSHMEM v1.9.1 的顺序约定](https://github.com/hicann/shmem/blob/v1.9.1/include/device/gm2gm/engine/shmem_device_udma.h#L20-L74)描述了同一 QP 上 SO 对先前 RO 和 SO 的约束，NO 不在该保证范围内。链式提交使用 RO 写 SQ，再用 SO 和 fence 读回、写门铃。尾部确认使用 RO 拉页和 SO 加 fence 写 CQ 门铃。还需核对目标版本的 [WQE 编码](https://github.com/hicann/shmem/blob/v1.9.1/src/device/gm2gm/engine/shmem_device_udma.hpp#L41-L110)、[CQE 布局](https://github.com/hicann/shmem/blob/v1.9.1/src/device/gm2gm/engine/shmemi_device_udma.h#L166)及 [entry_idx 的回绕语义](https://github.com/hicann/shmem/blob/v1.9.1/src/device/gm2gm/engine/shmem_device_udma.hpp#L175-L236)。

公开聚合接口要求同类操作。这里混合 DRAM 读写和 PCIe MMIO 的组需要单独验证可见顺序、中间 WQE 错误传播和末尾完成语义。读回值在整组完成后检查，无法撤回已经发出的门铃。出现链路故障时禁止自动重试。详见[静态审查与待验证项目](review-report.md)。
