"""Validate one interleaved experiment before publishing statistics."""

import csv
import math
import statistics as st
import sys
from collections import defaultdict
from pathlib import Path

MODES = [
    "base",
    "chain",
    "deferred",
    "fused",
    "probe",
    "pause",
    "next_cq",
    "tail",
    "merge",
    "joint",
]
OVERLAP = [
    "serial",
    "late",
    "early",
    "late_fused",
    "late_async_fused",
    "late_merge",
    "late_joint",
    "early_joint",
]
SIZES = (1, 8, 24, 64, 192, 150)
WINDOWS = (100, 500)
COMPUTE = (24, 192, 150)
LABELS = dict(
    zip(
        MODES,
        [
            "分步基线",
            "链式提交",
            "延后确认",
            "Fused",
            "小窗口",
            "空读退避",
            "提前查 CQ",
            "合并尾门铃",
            "合并连续页",
            "组合",
        ],
    )
)
METRICS = ("submit", "gap", "finish", "compute", "total", "outside_compute")
COUNTS = [
    "polls",
    "empty",
    "cq_bytes",
    "waits",
    "payload_reads",
    "groups",
    "redundant_pages",
    "out_of_order",
]


def configurations():
    for n in SIZES:
        for name in MODES:
            yield n, 0, name
        if n in COMPUTE:
            for window in WINDOWS:
                for name in OVERLAP:
                    yield n, window, name


def require(value, msg):
    if not value:
        raise ValueError(msg)


def load(path, check):
    nr, ns = (1, 5) if check else (3, 200)
    pending = {
        (n, w, name, r, j)
        for n, w, name in configurations()
        for r in range(nr)
        for j in range(ns)
    }
    data = defaultdict(list)
    devices = set()
    gemms = {}
    with open(path) as file:
        for row in csv.DictReader(file):
            d = {k: int(v) for k, v in row.items() if k not in ("mode", "path", "disk")}
            n, w, name = d["pages"], d["window_us"], row["mode"]
            key = n, w, name, d["round"], d["pair"]
            require(key in pending, ("duplicate or unexpected", key))
            pending.remove(key)
            devices.add((row["disk"], row["path"]))
            require(d["verified"] == n and d["qp"] == (8 if n == 150 else 1), key)
            require(
                0 < d["submit_ns"] <= d["total_ns"]
                and 0 < d["finish_ns"] <= d["total_ns"],
                key,
            )
            require(
                0 <= d["compute_ns"] <= d["total_ns"] and d["gap_ns"] <= d["total_ns"],
                key,
            )
            require(
                (w > 0 and not check) == (d["gemms"] > 0) == (d["compute_ns"] > 0), key
            )
            require(gemms.setdefault(w, d["gemms"]) == d["gemms"], key)
            require(d["polls"] >= d["qp"] and 0 <= d["empty"] <= d["polls"], key)
            require(16 * d["polls"] <= d["cq_bytes"] <= 16 * n * d["polls"], key)
            require(0 <= d["out_of_order"] <= n and 0 <= d["redundant_pages"] <= n, key)
            if "fused" in name:
                require(d["payload_reads"] == n + d["redundant_pages"], key)
            else:
                require(
                    not d["redundant_pages"] and d["qp"] <= d["payload_reads"] <= n, key
                )
            d["outside_compute_ns"] = d["total_ns"] - d["compute_ns"]
            data[key[:-1]].append(d)
    require(not pending, ("missing samples", len(pending)))
    require(len(devices) == 1, devices)
    disk, route = devices.pop()
    require(
        disk in ("51", "cc")
        and route in (("cpu-check",) if check else ("GPUDirect", "host-to-HBM")),
        route,
    )
    return data, nr, disk, route


def stats(data, nr):
    per_round, summary = {}, {}
    for n, w, name in configurations():
        rows = []
        for r in range(nr):
            group = data[n, w, name, r]
            values = {}
            for metric in METRICS:
                ordered = sorted(d[metric + "_ns"] for d in group)
                for p in (50, 99):
                    values[f"{metric}_p{p}_us"] = (
                        ordered[math.ceil(p * len(ordered) / 100) - 1] / 1000
                    )
            for col in COUNTS:
                values[col] = round(st.mean(d[col] for d in group), 3)
            values["gemms"] = group[0]["gemms"]
            per_round[n, w, name, r] = values
            rows.append(values)
        summary[n, w, name] = {k: st.median(x[k] for x in rows) for k in rows[0]}
    for (n, w, name), entry in summary.items():
        control = (
            "base" if not w else ("serial" if name in ("late", "serial") else "late")
        )
        entry["reference"] = control
        baseline = summary[n, w, control]
        for k in ("total_p50_us", "total_p99_us", "submit_p50_us", "finish_p50_us"):
            entry[k[:-3] + "_gain_pct"] = round(100 * (1 - entry[k] / baseline[k]), 3)
        entry["p50_wins"] = sum(
            per_round[n, w, name, r]["total_p50_us"]
            < per_round[n, w, control, r]["total_p50_us"]
            for r in range(nr)
        )
    return per_round, summary


def table(header, rows):
    def line(items):
        return "| " + " | ".join(map(str, items)) + " |"

    return (
        "\n".join(
            [line(header), line(["---"] * len(header)), *(line(row) for row in rows)]
        )
        + "\n"
    )


def write_csv(path, dataset, repeats=False):
    with open(path, "w") as output:
        writer = csv.writer(output)
        writer.writerow(
            ["pages", "window_us", "mode"]
            + (["round"] if repeats else [])
            + list(next(iter(dataset.values())))
        )
        for key, value in dataset.items():
            writer.writerow([*key, *value.values()])


def heatmap(summary):
    # All numbers are also present in summary.csv.
    lines = [
        '<svg xmlns="http://www.w3.org/2000/svg" width="840" height="410" viewBox="0 0 840 410">',
        '<rect width="840" height="410" fill="#ffffff"/>',
        '<g font-family="sans-serif" font-size="15" fill="#12324a">',
        '<text x="20" y="28" font-size="18" font-weight="bold">整批 P50 相对分步基线的降幅 · 正值更快</text>',
    ]
    for i, n in enumerate(SIZES):
        title = f"{n} 页" + (" / 8 QP" if n == 150 else "")
        lines.append(
            f'<text x="{183 + i * 116}" y="60" text-anchor="middle">{title}</text>'
        )
    for j, name in enumerate(MODES[1:]):
        y = 70 + j * 37
        lines.append(f'<text x="20" y="{y + 22}">{LABELS[name]}</text>')
        for i, n in enumerate(SIZES):
            v = summary[n, 0, name]["total_p50_gain_pct"]
            color = "#159588" if v > 0 else "#e68448"
            opacity = 0.06 + min(abs(v) / 30, 1) * 0.5
            x = 128 + i * 116
            lines.append(
                f'<rect x="{x}" y="{y}" width="110" height="33" rx="4" fill="{color}" opacity="{opacity:.3f}"/>'
            )
            lines.append(
                f'<text x="{x + 55}" y="{y + 22}" text-anchor="middle">{v:+.1f}%</text>'
            )
    return "\n".join(lines + ["</g></svg>"])


def report(s, disk, route):
    def latency(n, w, name, k="total"):
        return s[n, w, name][k + "_p50_us"]

    n = 24
    rows = []
    for name in MODES:
        m = s[n, 0, name]
        vals = [
            f"{m[x]:.2f}"
            for x in (
                "submit_p50_us",
                "finish_p50_us",
                "total_p50_us",
                "total_p99_us",
                "empty",
                "redundant_pages",
            )
        ]
        rows.append(
            [
                LABELS[name],
                *vals,
                round(m["cq_bytes"]),
                f"{m['total_p50_gain_pct']:+.2f}%" if name != "base" else "—",
                f"{m['p50_wins']}/3" if name != "base" else "—",
            ]
        )
    first = table(
        [
            "策略",
            "提交",
            "完成",
            "整批 P50",
            "整批 P99",
            "空读",
            "重读页",
            "CQ 字节",
            "P50 降幅",
            "胜出",
        ],
        rows,
    )
    best = min(MODES, key=lambda x: latency(24, 0, x))
    m = s[24, 0, best]
    note = (
        "24 页时，分步基线的整批 P50 最低或并列最低。"
        if best == "base"
        else (
            f"24 页时，{LABELS[best]}的整批 P50 最低，较分步基线下降 {m['total_p50_gain_pct']:.2f}%，"
            f"P99 降幅为 {m['total_p99_gain_pct']:+.2f}%，其中 {m['p50_wins']}/3 轮 P50 低于基线。"
        )
    )
    rows = []
    for n in COMPUTE:
        for w in WINDOWS:
            rows.append([n, w, *[f"{latency(n, w, x):.2f}" for x in OVERLAP]])
    timing = table(
        [
            "页",
            "目标窗口",
            "串行",
            "晚收",
            "早收",
            "晚收 Fused",
            "晚收 异步+Fused",
            "晚收 合并页",
            "晚收 组合",
            "早收 组合",
        ],
        rows,
    )
    notes = []
    for w in WINDOWS:
        late = s[24, w, "late"]
        early = s[24, w, "early"]
        notes.append(
            f"{w} µs 目标窗口下，晚收相对串行的整批 P50 降幅为 {late['total_p50_gain_pct']:+.2f}%，"
            f"早收相对晚收为 {early['total_p50_gain_pct']:+.2f}%。两者实际计算 P50 分别为 "
            f"{late['compute_p50_us']:.2f} 和 {early['compute_p50_us']:.2f} µs。"
        )
    rows = []
    for n in COMPUTE:
        for w in (0, *WINDOWS):
            a, b = ("base", "fused") if not w else ("late", "late_fused")
            orig, alt = s[n, w, a], s[n, w, b]
            rows.append(
                [
                    n,
                    w,
                    f"{orig['finish_p50_us']:.2f}",
                    f"{alt['finish_p50_us']:.2f}",
                    f"{alt['redundant_pages']:.2f}",
                    f"{alt['total_p50_gain_pct']:+.2f}%",
                    f"{alt['total_p99_gain_pct']:+.2f}%",
                ]
            )
    fused = table(
        [
            "页",
            "目标窗口",
            "分步完成 P50",
            "Fused 完成 P50",
            "重读页/批",
            "整批 P50 降幅",
            "整批 P99 降幅",
        ],
        rows,
    )
    immediate = s[24, 0, "fused"]
    delayed = s[24, 500, "late_fused"]
    return f"""# GPU + RDMA 实测结果

[实验与指标说明](README.md) · [全部配置](summary.csv) · [分轮统计](rounds.csv) · [原始样本](samples.csv)

SSD 为 `{disk}:00.0`，数据路径为 `{route}`。共 64,800 批正式样本，全部通过逐页校验。以下时间单位为 µs，降幅为正表示更快。150 页分给 8 个 QP，共用一块 SSD。

## 1. 提交后立即收数据

每项单独改变一个环节，组合项一起开启链式提交、提前查 CQ、合并连续页和尾门铃。图中比较各负载的整批 P50，下表展开每队列 24 页的情况。空读、重读页、CQ 字节按批平均后取三轮中位数。

![整批 P50 降幅](gain.svg)

{first}
{note}

## 2. 计算期间何时收数据

串行先计算再读盘。晚收先提交读请求，算完再收。早收让收数据和矩阵乘法并行。表中给出从第一项工作开始到两项都结束的 P50。

{timing}
24 页时，{"".join(notes)}

## 3. Fused 是否值得多取数据

Fused 先把查 CQ 和读页放在同一条链上，对首次 CQ 快照未确认的页必须重读。每行都用相同计算窗口、相同收取时机的分步方式作对照。

{fused}
24 页时，每批平均重读页数从立即收取的 {immediate["redundant_pages"]:.2f} 变为 500 µs 目标窗口下的 {delayed["redundant_pages"]:.2f}。实际计算量见 [汇总数据](summary.csv)。单次调用变短不能单独证明整批更快。
"""


def main():
    check = sys.argv[1:] == ["--check"]
    data, nr, disk, route = load("check/verify.csv" if check else "samples.csv", check)
    rounds, summary = stats(data, nr)
    if check:
        print("CPU transport and sample matrix verified. No GPU statistics published.")
        return
    write_csv("rounds.csv", rounds, True)
    write_csv("summary.csv", summary)
    Path("gain.svg").write_text(heatmap(summary))
    Path("results.md").write_text(report(summary, disk, route))
    print(
        f"validated {sum(map(len, data.values()))} measured GPU batches on {disk} via {route}"
    )


if __name__ == "__main__":
    main()
