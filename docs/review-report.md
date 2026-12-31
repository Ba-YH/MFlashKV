# A5 批量读静态审查记录

阶段为 interim，日期为 2026-12-31。审查范围包括 [AIV 队列](../src/ascend/)、[应用接口](../include/mflashkv/ascend.hpp) 和[双 rank 示例](../examples/ascend/)。目标为 Ascend 950，两个 ACLSHMEM PE，其中一个 PE 持有一条 URMA 链路。未在本机编译或执行 I/O。

## 1. 设计一致性

| 检查项 | 静态审查结果 |
|---|---|
| 传输路径 | 延用专用 HCCP jetty、CPU URMA 段和现有 [target](../target/README.md#ascend--urma)。每个 IoBatch 分配一个 AIV |
| 对称内存 | 两个 rank 按相同顺序分配链接存储和请求存储。正常退出先关链路再同步释放，工作中断走全局退出 |
| 队列边界 | 深度 256，单批最多 255 条。SQ 跨尾拆写，CQ 快照按环尾截断，越界块不发布 |
| 回填 | 保存槽号对应的请求和当前 CID。验证 QID、SQ head、phase、CID 和重复完成。搬页与 CQ 确认完成后才复用槽 |
| 诊断 | 页状态和链路故障分开检查，单个 CQ 门铃失败也会使链路失效 |
| 计时 | 每组预热 10 次。主机计时包含提交、收取和流同步，逐字节验证及主机传输在计时区外 |

cannbot 的 `sync_audit.py` 和 `ascendc_flow_analyzer.py` 静态扫描了设备代码及关联头文件，共 10 个文件。两者没有报告候选问题，也没有识别到可验证的同步边。正则分析未覆盖 CANN 内部实现、手写 WQE、缓存维护和 PCIe 门铃顺序，以下依赖仍需实机核对。

| 生产者 | 消费者 | 预期顺序与待核对点 |
|---|---|---|
| AIV 写入 staging | UDMA 读取后写 SQ | 发布前清理 staging 与 WQE 缓存行。跨尾两段写均须先于读回 |
| SQ 读回 | NVMe SQ 门铃 | 同 QP 的 SO 与 fence。组末校验读回字及 CQE 的 entry_idx |
| SSD 写 DRAM 与 CQ | UDMA 读取成功槽 | 只取匹配当前 phase 和 CID 的成功项，组尾完成后才使用本地页 |
| 搬页及 CQ 确认 | 下一次提交复用槽 | 检查补发时没有旧页在途，核对混合组的完成与错误语义 |

## 2. A5 正确性验证计划

[运行指南](ascend-read.md)列出两组命令。共 89 组页数与模式组合，执行 0 组，结果待实机记录。每组需所有页为 Success、数据与参照逐字节相同、链路故障位为零。

| 组别 | 页数 | 模式 | 状态 |
|---|---|---|---|
| 诊断 | 1、24、255、256 | base、probe=4、refill=1，全部加 stats | 12 组未执行 |
| 对照 | 1、24、192、255、256、512、1024 | base、probe=4、probe=4+pause=100、next、merge、refill=1、refill=64、chain、tail、joint、joint+refill=64 | 77 组未执行 |

另外需检查 CID 回绕、强制乱序完成、重复 CQE、地址分散、设备错误和中间 WQE 失败。示例能反复跨环并校验数据，但不能主动注入上述各类故障。

## 3. 性能

等待 A5 采集。使用相同页数的 base 对比主机 P50、P95、P99。单独用 stats 比较等待次数、CQ 空读率、读取字节数与提前补发页数。

## 4. 主要风险

`chain` 和 `tail` 需要平台保证混合 WQE 的顺序、错误传播和 MMIO 可见性。公开 ACLSHMEM 同类操作聚合约定不能证明这些性质。`merge` 需要调用者确认连续目标页属于同一注册。所有优化默认关闭。

## 5. 结论

源代码具备分项对照入口。编译兼容性、数据正确性、故障恢复和性能均待 A5 验证。

## 6. 交付物

[设计](../DESIGN.md#ascend-read-scheduling) · [开关与统计](../include/mflashkv/ascend_read.hpp) · [队列协议](../src/ascend/queue_protocol.hpp) · [UDMA 操作](../src/ascend/queue_udma.cpp) · [验证程序](../examples/ascend/read_batch.cc) · [启动脚本](../examples/ascend/run_read_batch.sh)
