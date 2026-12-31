#!/usr/bin/env python3
"""Create a self-contained 4.1 report from immutable raw CSVs."""
import csv
from pathlib import Path
import subprocess
import sys
from statistics import mean

DRIVES = {"51": "同 PCIe Switch", "cc": "跨 NUMA"}
SIZES = (256, 512, 1024)
POLICIES = ("db32", "db64", "db128")


def load(out):
    data = {}
    for bus in DRIVES:
        with (out / f"{bus}.csv").open() as raw:
            text = subprocess.check_output([sys.executable, Path(__file__).with_name("summarize.py")],
                                           stdin=raw).decode()
        saved = (out / f"{bus}-summary.csv").read_text()
        if text != saved:
            raise ValueError(f"{bus} summary does not match raw samples")
        for row in csv.DictReader(text.splitlines()):
            data[bus, int(row["count"]), row["policy"]] = {
                k: float(v) for k, v in row.items() if k not in ("count", "policy")
            }
    if len(data) != 24:
        raise ValueError("expected two drives x three sizes x four policies")
    return data


def build_comparison(data):
    header = ["bus", "count", "policy", "refill_p50_us", "policy_p50_us",
              "refill_p99_us", "policy_p99_us", "p50_gain_pct", "p99_gain_pct",
              "refill_sq_db_mean", "policy_sq_db_mean", "refill_cq_db_mean",
              "policy_cq_db_mean", "doorbell_reduction_pct", "rounds_faster_p50"]
    rows = [header]
    for bus in DRIVES:
        for count in SIZES:
            base = data[bus, count, "refill"]
            for policy in POLICIES:
                test = data[bus, count, policy]
                base_db = base["sq_db_mean"] + base["cq_db_mean"]
                test_db = test["sq_db_mean"] + test["cq_db_mean"]
                rows.append([bus, count, policy, base["total_p50_us"], test["total_p50_us"],
                             base["total_p99_us"], test["total_p99_us"],
                             test["p50_gain_vs_refill_pct"], test["p99_gain_vs_refill_pct"],
                             base["sq_db_mean"], test["sq_db_mean"], base["cq_db_mean"],
                             test["cq_db_mean"], 100*(1-test_db/base_db),
                             test["rounds_faster_p50"]])
    return rows


def make_readme(out, rows):
    records = [dict(zip(rows[0], row)) for row in rows[1:]]
    lines = ["# 4.1 提前复用与批量 Doorbell",
             "[四项优化总报告](../README.md) · [成功运行日志](run-retry.log) · "
             "[对照 CSV](comparison.csv) · [同 Switch 原始数据](51.csv) · [跨 NUMA 原始数据](cc.csv)",
             "### 优化含义",
             "Refill 在每次回收一组完成槽位后，立即分别敲 CQ Doorbell 归还完成项、敲 SQ Doorbell 发布补充命令。"
             "这样可及时利用空闲槽位，但门铃会随小批次频繁更新。",
             "本实验保留 Refill 的逐组槽位回收和请求补发，只把 CQ、SQ Doorbell 更新分别攒到阈值后再敲。"
             "CQ 阈值控制向设备归还多少完成队列空间，SQ 阈值控制一次发布多少新命令。阈值到达后，"
             "以及总请求完成或全部请求已暂存时，都会冲刷剩余更新。比较基线为相同负载下的原始 Refill。",
             "每个空闲槽位仍在对应数据搬运完成后立刻回收。CQ 和 SQ 计数分别独立累计，"
             "阈值 32、64、128 均小于深度 256，设计上留有队列余量。"]
    if (out / "comparison.png").exists():
        lines.append("![三种 Doorbell 批量阈值相对 Refill 的 P50 变化](comparison.png)")
    lines.append("### 测试结果")
    lines.append("P50/P99 降幅以 Refill 为基线，正数表示优化后延迟更低。Doorbell 下降比例统计 SQ 与 CQ 更新总数，"
                 "单独的 SQ/CQ 均值也列出。门铃合并可能增加等待发布的时间，因此应综合延迟和门铃数判断。")
    lines.append("| PCIe 位置 | 请求数 | 阈值 | P50 Refill → 新策略 | P50 降幅 | P99 降幅 | SQ Doorbell | CQ Doorbell | 合计 Doorbell 降幅 | P50 胜出 |")
    lines.append("|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|")
    for row in rows[1:]:
        bus, n, policy, bp, vp, b99, v99, g50, g99, bsq, vsq, bcq, vcq, dg, wins = row
        lines.append(f"| {DRIVES[bus]} | {n} | {policy[2:]} | {bp:.2f} → {vp:.2f} µs |"
                     f" {g50:+.2f}% | {g99:+.2f}% | {bsq:.2f} → {vsq:.2f} | {bcq:.2f} → {vcq:.2f} |"
                     f" {dg:.1f}% | {int(wins)}/3 |")
    p50 = [float(r["p50_gain_pct"]) for r in records]
    best = max(records, key=lambda r:float(r["p50_gain_pct"]))
    worst = min(records, key=lambda r:float(r["p50_gain_pct"]))
    best64 = [r for r in records if r["policy"] == "db64" and r["count"] == 1024]
    lines.append("### 结果解读")
    lines.append(f"最稳定的候选是 **1024 请求、阈值 64**。两块盘的 P50 均降低，三轮中均为 3/3 胜出；"
                 f"P50 降幅为 {min(float(r['p50_gain_pct']) for r in best64):.2f}% 至 "
                 f"{max(float(r['p50_gain_pct']) for r in best64):.2f}%，P99 降幅为 "
                 f"{min(float(r['p99_gain_pct']) for r in best64):.2f}% 至 "
                 f"{max(float(r['p99_gain_pct']) for r in best64):.2f}%。SQ+CQ Doorbell 减少 "
                 f"{min(float(r['doorbell_reduction_pct']) for r in best64):.1f}% 至 "
                 f"{max(float(r['doorbell_reduction_pct']) for r in best64):.1f}%。")
    lines.append("阈值 32 的影响接近零，虽然门铃减少约 10% 至 25%，大多数组合的延迟变化小于 1%。"
                 "阈值 128 将门铃减少约 76% 至 79%，但在 512 和 1024 请求时，两块盘的 P50 均恶化约 "
                 "9% 至 14%，且每个配置 0/3 轮胜出。大批量下延迟收益只出现在阈值 64。"
                 "阈值 64 在 256、512 个请求时收益很小或略有回退。")
    lines.append(f"因此这组数据支持继续评估 **大批量时采用约 64 的 Doorbell 合并阈值**，"
                 f"但不支持所有负载统一增大阈值。当前最佳组合为 {DRIVES[best['bus']]}、{best['count']} 个请求、"
                 f"阈值 {best['policy'][2:]}，P50 降低 {float(best['p50_gain_pct']):.2f}%；最弱为 "
                 f"{DRIVES[worst['bus']]}、{worst['count']} 个请求、阈值 {worst['policy'][2:]}，"
                 f"延迟增加 {abs(float(worst['p50_gain_pct'])):.2f}%。")
    lines.append("### 测量方法")
    lines.append("- 同一 SSD、GPU、单 NVMe 队列深度 256，DRAM staging，4 KiB 随机读。批量为 256、512、1024。"
                 "基线 Refill 对照批量阈值 32、64、128。\n"
                 "- 每盘每配置三轮，每轮预热 10 批，采集 200 批。每轮打乱配置顺序。"
                 "报告中的分位数先逐轮计算，再取三轮中位数。\n"
                 "- 原始数据包含单批 CUDA Event 延迟、CQ 空轮询、搬页量以及 SQ/CQ Doorbell 计数。"
                 "逐页数据正确性在计时外校验。汇总脚本会拒绝缺样、重复样本或不匹配的汇总。\n"
                 "- {51,cc}.csv 含全部原始样本，{51,cc}-summary.csv 为每盘汇总。"
                 "原始值未做平滑、筛选或归一化。")
    lines.append("首次提交因脚本路径错误未运行，详见 [run.log](run.log)。随后成功任务完成两块盘测试并恢复原生 NVMe 驱动，详见 [run-retry.log](run-retry.log)。"
                 "实验源码快照在 [source](source/)，编译二进制在 [build](build/)。"
                 "阈值实验只用于比较，不改正式库默认行为。")
    import re
    text = "\n\n".join(lines)
    text = re.sub(r"(?m)(\|[^\n]*\n)\n(?=\|)", r"\1", text)
    text = text.replace("- {51,cc}.csv", "- `51.csv` 与 `cc.csv`")
    return text+"\n"


if __name__ == "__main__":
    out = Path(sys.argv[1]).resolve()
    data = load(out)
    rows = build_comparison(data)
    with (out / "comparison.csv").open("w", newline="") as f:
        csv.writer(f, lineterminator="\n").writerows(rows)
    if "--plot" in sys.argv:
        from plot import plot
        plot(out, data, DRIVES, SIZES, POLICIES)
    (out / "README.md").write_text(make_readme(out, rows), encoding="utf-8")
