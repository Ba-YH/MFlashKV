#!/usr/bin/env python3
"""Update only section 4.1 in the parent run index after the subtest completes."""
import csv
from pathlib import Path
import re
import sys


def section(folder):
    with (folder / "comparison.csv").open() as f:
        rows = list(csv.DictReader(f))
    if len(rows) != 18:
        raise ValueError("expected complete threshold comparison")
    lines = [
        "### 4.1 提前复用与批量 Doorbell",
        "Refill 每次回收完成槽位后分别更新 CQ Doorbell 归还队列空间、更新 SQ Doorbell 发布补充请求。"
        "即时更新能及时复用槽位，但会产生较多门铃操作。这个补测保持 Refill 的即时槽位回收，"
        "将 SQ 和 CQ 更新各自累计到 32、64 或 128 项再发布。尾批和全部请求暂存完成时会冲刷余项。"
        "对照基线是同一轮中、相同 SSD 和请求数下的 Refill。",
    ]
    lines.extend([
        "下表的 P50/P99 降幅以 Refill 为基线，正数表示延迟降低。SQ+CQ 门铃统计各自平均次数之和。"
        "每个配置三轮，胜出轮数比较各轮 P50。",
        "| PCIe 位置 | 请求数 | 门铃阈值 | P50 降幅 | P99 降幅 | SQ+CQ 门铃降幅 | 三轮 P50 胜出 |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ])
    for r in rows:
        drive = "同 Switch" if r["bus"] == "51" else "跨 NUMA"
        lines.append(f"| {drive} | {r['count']} | {r['policy'][2:]} | {float(r['p50_gain_pct']):+.2f}% |"
                     f" {float(r['p99_gain_pct']):+.2f}% | {float(r['doorbell_reduction_pct']):.1f}% |"
                     f" {int(float(r['rounds_faster_p50']))}/3 |")
    best = max(rows, key=lambda r: float(r["p50_gain_pct"]))
    worst = min(rows, key=lambda r: float(r["p50_gain_pct"]))
    db64 = [r for r in rows if r["policy"] == "db64" and r["count"] == "1024"]
    lines += [
        "### 结果解读",
        f"最稳定的候选是 1,024 请求、阈值 64。两块盘的 P50 均降低，三轮均 3/3 胜出；"
        f"P50 降幅为 {min(float(r['p50_gain_pct']) for r in db64):.2f}% 至 "
        f"{max(float(r['p50_gain_pct']) for r in db64):.2f}%，P99 降幅为 "
        f"{min(float(r['p99_gain_pct']) for r in db64):.2f}% 至 "
        f"{max(float(r['p99_gain_pct']) for r in db64):.2f}%。SQ+CQ Doorbell 减少 "
        f"{min(float(r['doorbell_reduction_pct']) for r in db64):.1f}% 至 "
        f"{max(float(r['doorbell_reduction_pct']) for r in db64):.1f}%。",
        "阈值 32 的延迟影响接近零，门铃减少约 10% 至 25%。阈值 128 将门铃减少约 76% 至 79%，"
        "但 512 和 1,024 请求时两块盘的 P50/P99 恶化约 9% 至 15%，每个配置均 0/3 轮胜出。"
        "阈值 64 的收益集中在 1,024 请求，256 请求时接近零，512 请求时略有回退。",
        f"因此结果支持继续评估大批量下的阈值 64，不支持所有批量统一提高阈值。最佳为 "
        f"{'同 Switch' if best['bus']=='51' else '跨 NUMA'}、{best['count']} 请求、阈值 {best['policy'][2:]}，"
        f"P50 降低 {float(best['p50_gain_pct']):.2f}%；最弱为 "
        f"{'同 Switch' if worst['bus']=='51' else '跨 NUMA'}、{worst['count']} 请求、"
        f"阈值 {worst['policy'][2:]}，延迟增加 {abs(float(worst['p50_gain_pct'])):.2f}%。"
        "详细表格和逐批数据见 [4.1 独立报告](04.1-doorbell/README.md)。",
        "### 测量方法",
        "两块 SSD 分别测试，单 GPU、单 NVMe 队列深度 256、DRAM staging、4 KiB 只读。"
        "每盘每配置三轮，每轮预热 10 批并采样 200 批，轮内打乱顺序。逐页校验在计时外完成。"
        "P50/P99 先逐轮计算，再取三轮中位数。",
        "原始样本位于 04.1-doorbell/51.csv 与 04.1-doorbell/cc.csv，"
        "汇总表和完整报告见 4.1 子目录。"
    ]
    text = "\n\n".join(lines)
    # Markdown tables require header, separator, and data rows to be adjacent.
    text = re.sub(r"(?m)(^\|[^\n]*\n)\n(?=\|)", r"\1", text)
    return text


if __name__ == "__main__":
    folder, index = Path(sys.argv[1]).resolve(), Path(sys.argv[2]).resolve()
    text = index.read_text(encoding="utf-8")
    start, end = "### 4.1 提前复用与批量 Doorbell", "\n## 数据与复核"
    if text.count(start) != 1 or text.count(end) != 1:
        raise ValueError("parent README markers are missing or ambiguous")
    before, tail = text.split(start, 1)
    old, after = tail.split(end, 1)
    updated = before + section(folder) + end + after
    if updated != text:
        index.write_text(updated, encoding="utf-8")
