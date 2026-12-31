"""Audit 3 x 200 timed observations per configuration, then compare matched rounds."""
import csv
import sys
from collections import defaultdict
from math import ceil, isfinite
from statistics import mean, median

groups = defaultdict(list)
sizes = [1, 8, 24, 64, 150, 192, 255, 256, 512, 1024]
expected = {(n, p, r) for n in sizes for r in range(3)
            for p in ("fused", "pipelined", "backoff", "refill") if p != "refill" or n > 255}
for row in csv.DictReader(sys.stdin):
    n, p, r = int(row["count"]), row["policy"], int(row["round"])
    group = groups[n, p, r]
    if int(row["sample"]) != len(group):
        raise ValueError("missing or duplicate sample")
    d = {k: float(v) for k, v in row.items() if k != "policy"}
    if not all(isfinite(x) and x >= 0 for x in d.values()) or d["total_us"] <= 0:
        raise ValueError("invalid time or counter")
    if (d["empty_rounds"] >= d["cq_rounds"] or d["pages"] < n or
            (p != "fused" and d["pages"] != n) or
            (p != "refill" and (d["sq_db"] != ceil(n/255) or d["cq_db"] != ceil(n/255))) or
            (p == "refill" and (d["sq_db"] < ceil(n/255) or d["cq_db"] < ceil(n/32)))):
        raise ValueError(row)
    group.append(d)
if groups.keys() != expected or any(len(g) != 200 for g in groups.values()):
    raise ValueError("incomplete results")


def percentile(group, key="total_us", pct=50):
    return sorted(x[key] for x in group)[ceil(len(group)*pct/100)-1]


out = csv.writer(sys.stdout, lineterminator="\n")
out.writerow("count policy submit_p50_us finish_p50_us total_p50_us total_p99_us us_per_block "
             "cq_rounds empty_rounds pages_per_block sq_db cq_db p50_gain_vs_pipeline_pct "
             "p99_gain_vs_pipeline_pct rounds_faster_p50".split())
for n, p in sorted({(n, p) for n, p, r in groups}):
    rounds = [groups[n, p, r] for r in range(3)]
    all_rows = sum(rounds, [])
    stats = [median(percentile(g, k, pct) for g in rounds) for k, pct in
             (("submit_us", 50), ("finish_us", 50), ("total_us", 50), ("total_us", 99))]
    counters = [mean(x[k] for x in all_rows) / (n if k == "pages" else 1)
                for k in ("cq_rounds", "empty_rounds", "pages", "sq_db", "cq_db")]
    gain = [[100*(1-percentile(g, pct=pct)/percentile(groups[n, "pipelined", r], pct=pct))
             for r, g in enumerate(rounds)] for pct in (50, 99)]
    out.writerow([n, p, *[round(v, 4) for v in (*stats, stats[2]/n, *counters, *map(median, gain))],
                  sum(v > 0 for v in gain[0])])
