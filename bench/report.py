"""Build a run-local index from verified read benchmark CSVs. No GPU needed."""
import csv
from pathlib import Path
import subprocess
import sys

DRIVES = {"51": "同交换机", "cc": "跨 NUMA"}
PAPER = (("提交", 55.26, 16.22), ("整批", 151.39, 110.11))


def load(out):
    data = {}
    for bus in DRIVES:
        with (out / f"{bus}.csv").open() as raw:
            summary = subprocess.check_output(
                [sys.executable, Path(__file__).with_name("summarize.py")], stdin=raw)
        if summary != (out / f"{bus}-summary.csv").read_bytes():
            raise ValueError(f"{bus} summary disagrees with raw measurements")
        for row in csv.DictReader(summary.decode().splitlines()):
            key = bus, int(row["count"]), row.pop("policy")
            data[key] = {k: float(v) for k, v in row.items()}
    return data


def chain_results(root):
    folder = root / "02-chain"
    if not (folder / "summary.csv").exists():
        return {}
    from statistics import median
    samples = {(r, m): {} for r in range(3) for m in ("wait", "chain")}
    with (folder / "samples.csv").open() as f:
        for row in csv.DictReader(f):
            group = samples[int(row["round"]), row["mode"]]
            pair = int(row["pair"])
            if pair in group or not 0 < int(row["issue_ns"]) <= int(row["ack_ns"]):
                raise ValueError("invalid chain sample")
            group[pair] = row
    if any(g.keys() != set(range(500)) for g in samples.values()):
        raise ValueError("incomplete chain data")
    results = {}
    for metric in ("issue", "ack"):
        for p in (50, 99):
            results[metric, p] = tuple(median(
                sorted(int(x[metric + "_ns"]) for x in samples[r, m].values())[p * 5 - 1]
                for r in range(3)) / 1000 for m in ("wait", "chain"))
    with (folder / "summary.csv").open() as f:
        saved = list(csv.DictReader(f))
    if len(saved) != 4 or any(
        (row["metric"], int(row["percentile"]), float(row["wait_us"]), float(row["chain_us"]),
         float(row["speedup"])) != (metric, p, x, y, round(x/y, 3))
        for row, ((metric, p), (x, y)) in zip(saved, results.items())
    ):
        raise ValueError("chain summary disagrees with raw data")
    return results


def doorbell_results(root):
    path = root / "04.1-doorbell/comparison.csv"
    if not path.exists():
        return []
    with path.open() as f:
        rows = list(csv.DictReader(f))
    if len(rows) != 18 or {r["policy"] for r in rows} != {"db32", "db64", "db128"}:
        raise ValueError("incomplete 4.1 doorbell comparison")
    return rows


def compare(data, chain):
    # One row per metric. Keep remote paper values distinct from local observations.
    yield ("experiment", "source", "bus", "blocks", "baseline", "variant", "metric",
           "baseline_value", "variant_value", "reduction_pct", "method")
    for (bus, n, policy), v in sorted(data.items()):
        base = data[bus, n, "pipelined"]
        if policy == "fused":
            continue
        if policy == "pipelined":
            if n == 1:
                continue
            exp, label = "1_batch", "single"
            base = data[bus, 1, "pipelined"]
            metrics = ["us_per_block", "total_p50_us", "submit_p50_us", "sq_db"]
        else:
            label = "pipelined"
            exp = "3_cq" if policy == "backoff" else "4_refill"
            metrics = ["total_p50_us", "total_p99_us", "empty_rounds", "sq_db", "cq_db"]
        for metric in metrics:
            x, y = base[metric], v[metric]
            if metric.startswith("total_") and policy != "pipelined":
                gain = v[metric.split("_")[1] + "_gain_vs_pipeline_pct"]
                method = "median_of_paired_round_reductions"
            else:
                gain = round(100 * (1 - y / x), 4) if x else ""
                method = "ratio_of_summary_values"
            yield (exp, "local", bus, n, label, policy, metric, x, y, gain, method)
    for (metric, p), (x, y) in chain.items():
        name = "submit" if metric == "issue" else "nic_ack"
        yield ("2_chain", "local_ib_memory", "", 150, "wait", "chain", f"{name}_p{p}_us",
               x, y, round(100 * (1 - y / x), 4), "ratio_of_summary_values")
    for metric, (_, x, y) in zip(("submit_p50_us", "total_p50_us"), PAPER):
        yield ("2_chain", "paper_8.5", "", 150, "wait", "chain", metric,
               x, y, round(100 * (1 - y / x), 4), "ratio_of_summary_values")


def report(out, d, chain, doorbell):
    p = lambda bus, n: d[bus, n, "pipelined"]
    sizes = sorted({n for _, n, _ in d})
    lines = [f"# {out.name} · 4 KiB 随机读",
             " | ".join(["[四项对照 CSV](comparison.csv)", "[运行日志](run.log)"]
                        if (out / "run.log").exists() else ["[四项对照 CSV](comparison.csv)"]),
             "每盘 33 个配置，分别采集 19,800 个有效批次。两份原始数据均已重算并与归档汇总逐字节核对。"
             "表中延迟单位为 µs，降幅为正表示变快。"]
    refill = [v["p50_gain_vs_pipeline_pct"] for (_, _, key), v in d.items() if key == "refill"]
    backoff = [v["p50_gain_vs_pipeline_pct"] for (_, _, key), v in d.items() if key == "backoff"]
    lines.append(f"**本地结果**　Refill 在 256、512、1024 块下的 P50 降幅为 {min(refill):.2f}% 至 "
                 f"{max(refill):.2f}%。Backoff 在全部批量下的 P50 降幅为 {min(backoff):+.2f}% 至 "
                 f"{max(backoff):+.2f}%。链式提交只列论文数据。")
    if chain:
        x, y = chain["issue", 50]
        lines[-1] = lines[-1].replace("链式提交只列论文数据。",
            f"[链式提交补测](02-chain/README.md)的提交 P50 从 {x:.3f} 降至 {y:.3f} µs，加速 {x/y:.2f}×。")
    if (out / "comparison.png").exists():
        lines.append("![批量摊销、远端链式提交、CQ 空轮询和提前复用的对比，数值见下表](comparison.png)")

    def table(header, rows):
        lines.append("\n".join(["| " + header + " |", "|" + "---|" * (header.count("|")+1),
                                 *("| " + " | ".join(row) + " |" for row in rows)]))

    lines += ["## 1. 批量提交读请求",
              "固定 Pipelined，比较单块和批量读。每块摊销时间取整批 P50 除以块数。"
              "表中的倍数反映批量并发和控制开销摊销，不能解释为单个请求的响应时间加速。"
              "没有同一组地址逐条串行发起的对照。"]
    table("盘 | 每批块数 | 整批 P50 | 每块摊销 | 相对单块倍数 | 每批 SQ 门铃",
          [(bus, str(n), f"{a['total_p50_us']:.3f}", f"{a['us_per_block']:.4f}",
            f"{p(bus,1)['total_p50_us']*n/a['total_p50_us']:.2f}×", f"{a['sq_db']:.0f}")
           for bus in DRIVES for n in sizes for a in [p(bus, n)]])
    lines.append("## 2. 链式提交，减少等待")
    if chain:
        lines.append("[本机补测](02-chain/README.md)用一张 H100 和两张 InfiniBand 网卡，"
                     "将 150 条命令分给 8 个队列。目标为注册内存。网卡确认时间从提交开始计，未包含 SSD 读。")
        table("本机指标 | 等待回读 | 链式提交 | 降幅 | 倍数",
              [(("提交" if m == "issue" else "网卡确认") + f" P{p}", f"{x:.3f}", f"{y:.3f}",
                f"{100*(1-y/x):.2f}%", f"{x/y:.2f}×") for (m,p),(x,y) in chain.items()])
    lines += ["[MiniMax 论文 §8.5](../../docs/MFlashKV-MiniMax.pdf) 的远端实验中，"
              "150 个请求分布在 8 块远端盘。基线由 GPU 等待 SQ 回读再写门铃，"
              "链式版本让网卡按序处理 SQ 写、回读和带 fence 的门铃写。"
              "本地 CUDA 直接写 MMIO 门铃，未执行 [RoCE 提交路径](../../src/cuda/rdma.cuh#L131)。"
              "本地 Fused 和 Pipelined 的区别在完成阶段，不能用它们推断远端链式提交的收益。"]
    table("论文指标 | 等待回读 | 链式提交 | 降幅 | 倍数",
          [(m+" P50", f"{x:.2f}", f"{y:.2f}", f"{100*(1-y/x):.2f}%", f"{x/y:.2f}×")
           for m, x, y in PAPER])

    lines += ["## 3. 减少完成队列空读",
              "两侧均使用 Pipelined。Backoff 在整轮没有消费新完成项时请求休眠 512 ns。"
              "空轮数按每批平均，指没有新增完成的轮次，不能直接换算为 PCIe 读事务。"
              "Fused 还会预取未完成页，单独保留在各盘汇总的 pages_per_block 列。"]
    table("盘 | 块数 | 空轮数 前 → 后 | 空轮降幅 | P50 前 → 后 | P50 降幅 | P99 降幅",
          [(bus, str(n), f"{a['empty_rounds']:.2f} → {b['empty_rounds']:.2f}",
            f"{100*(1-b['empty_rounds']/a['empty_rounds']):.1f}%" if a["empty_rounds"] else "无空轮",
            f"{a['total_p50_us']:.2f} → {b['total_p50_us']:.2f}",
            f"{b['p50_gain_vs_pipeline_pct']:+.2f}%", f"{b['p99_gain_vs_pipeline_pct']:+.2f}%")
           for bus in DRIVES for n in sizes for a,b in [(p(bus,n), d[bus,n,"backoff"])]])
    lines += ["## 4. 提前复用空闲槽位",
              "比较整轮完成后再发的 Pipelined 和分组补发的 Refill。队列深度 256，保留一个空位。"
              "第 256 个请求在基线中独占第二轮，在 Refill 中可用第一组已搬完的槽位。"
              "两种内核的 CQ 消费、同步和门铃频率也不同，表中给出整个实现的净效果。"]
    table("盘 | 块数 | P50 前 → 后 | P50 降幅 | P99 前 → 后 | P99 降幅 | P50 胜出 | SQ 门铃 前 → 后 | CQ 门铃 前 → 后",
          [(bus, str(n), f"{a['total_p50_us']:.2f} → {b['total_p50_us']:.2f}",
            f"{b['p50_gain_vs_pipeline_pct']:+.2f}%", f"{a['total_p99_us']:.2f} → {b['total_p99_us']:.2f}",
            f"{b['p99_gain_vs_pipeline_pct']:+.2f}%", f"{b['rounds_faster_p50']:.0f}/3",
            f"{a['sq_db']:.0f} → {b['sq_db']:.2f}", f"{a['cq_db']:.0f} → {b['cq_db']:.2f}")
           for bus in DRIVES for n in sizes if n > 255 for a,b in [(p(bus,n), d[bus,n,"refill"])]])
    lines += ["### 4.1 提前复用与批量 Doorbell",
              "Refill 每次回收完成项后都会敲 CQ Doorbell 归还队列空间，并敲 SQ Doorbell 发布新请求。"
              "这能及时补充请求，但小批次可能造成较频繁的 MMIO 更新。4.1 保留 Refill 的即时槽位回收，"
              "把 SQ 与 CQ Doorbell 分别累计到 32、64 或 128 个后统一更新；完成尾批或所有请求已暂存时冲刷余项。"
              "这样可减少门铃更新，同时避免合并过多增加队列等待。"]
    if doorbell:
        lines.append("[4.1 补测详情与原始数据](04.1-doorbell/README.md)。以下降幅均以 Refill 为基线，"
                     "门铃降幅统计 SQ 与 CQ 更新总数，正的延迟降幅表示更快。")
        table("盘 | 请求数 | 门铃阈值 | P50 降幅 | P99 降幅 | SQ+CQ 门铃降幅 | 三轮 P50 胜出",
              [(DRIVES[r["bus"]],r["count"],r["policy"][2:],
                f"{float(r['p50_gain_pct']):+.2f}%",f"{float(r['p99_gain_pct']):+.2f}%",
                f"{float(r['doorbell_reduction_pct']):.1f}%",f"{int(float(r['rounds_faster_p50']))}/3")
               for r in doorbell])
        p50 = [float(r["p50_gain_pct"]) for r in doorbell]
        best = max(doorbell,key=lambda r:float(r["p50_gain_pct"]))
        worst = min(doorbell,key=lambda r:float(r["p50_gain_pct"]))
        lines.append("结果范围为 P50 " + f"{min(p50):+.2f}% 至 {max(p50):+.2f}%。"
                     f"最佳组合是 {DRIVES[best['bus']]}、{best['count']} 个请求、阈值 "
                     f"{best['policy'][2:]}，P50 {float(best['p50_gain_pct']):+.2f}%；"
                     f"最弱组合是 {DRIVES[worst['bus']]}、{worst['count']} 个请求、阈值 "
                     f"{worst['policy'][2:]}，P50 {float(worst['p50_gain_pct']):+.2f}%。"
                     "完整解释见补测报告。")
    else:
        lines.append("GPU 对照尚未归档，结果入口预留在 [4.1 补测目录](04.1-doorbell/README.md)。")
    src = "bench" if (out / "bench/refill.cuh").exists() else "../../bench"
    lines += [f"[基准程序]({src}/read.cu#L98) 调用原 submit_batches 发首轮，实验分支直接启动 "
              f"[refill 内核]({src}/refill.cuh#L54)。每次取至多 32 个连续有效的 CQ 项，用 CID 反查槽位，"
              "等 TMA 搬页和目标写入完成，再确认 CQ、把这些槽位分给后续请求并更新 SQ 门铃。"
              "仅限本次单队列、最多 1,024 个读请求的实验。默认库仍按整轮处理。",
              "## 数据与复核"]
    table("设备 | 样本 | 各配置统计",
          [(f"{bus}:00.0 · {desc}", f"[原始 CSV]({bus}.csv)", f"[汇总 CSV]({bus}-summary.csv)")
           for bus, desc in DRIVES.items()])
    lines += ["- 每块盘分别测试。单 GPU、单队列、DRAM 暂存。固定种子 2026，从偏移 1 GiB 开始的 64 GiB 范围中抽取 1,024 块，各批量重复使用其前缀。结果仅代表该预热工作集。\n"
              "- 每配置 3 轮，每轮预热 10 批后测 200 批，轮内打乱配置顺序。CUDA Event 计时覆盖提交和完成，逐页校验在计时外。首轮以后的提交计入 finish。\n"
              "- P50、P99 各取每轮第 100、198 个有序样本，再取三轮中位数。第 3、4 项的延迟降幅先按轮计算 1 − 实验值 / 基线值，再取中位数，可能与表中两列直接相除略有差别。计数器按 600 批取均值。\n"
              f"- [采样代码]({src}/read.cu) · [原始数据校验]({src}/summarize.py) · [报告生成器](../../bench/report.py)。"
              f"从仓库根目录运行 `python3 bench/report.py runs/{out.name}` 可离线复核。"]
    lines.append(f"重绘图表可运行 `uv run --isolated --no-project --with matplotlib==3.10.8 "
                 f"python -B bench/report.py runs/{out.name} --plot`。")
    return "\n\n".join(lines) + "\n"


if __name__ == "__main__":
    root = Path(sys.argv[1]).resolve()
    data = load(root)
    chain = chain_results(root)
    with (root / "comparison.csv").open("w", newline="") as file:
        csv.writer(file, lineterminator="\n").writerows(compare(data, chain))
    if "--plot" in sys.argv:
        from plot import plot
        plot(root, data, DRIVES, PAPER, chain)
    (root / "README.md").write_text(report(root, data, chain, doorbell_results(root)), encoding="utf-8")
