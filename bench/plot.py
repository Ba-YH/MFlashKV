"""Render the same four contrasts as report.py, with optional Matplotlib."""
import matplotlib as mpl
mpl.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.ticker import FuncFormatter


def plot(out, data, drives, paper, chain):
    sizes = sorted({n for _, n, _ in data})
    colors = ["#006F76", "#A7440C"]
    with mpl.rc_context({"font.family": ["DejaVu Sans", "Noto Sans CJK JP"],
                         "axes.spines.top": False, "axes.spines.right": False,
                         "axes.edgecolor": "#83929F", "text.color": "#172E42",
                         "axes.labelcolor": "#172E42", "axes.titleweight": "bold",
                         "axes.titlepad": 11, "legend.frameon": False}):
        fig, ((a, b), (c, d)) = plt.subplots(2, 2, figsize=(12, 7.1), layout="constrained")
        fig.get_layout_engine().set(w_pad=.2, h_pad=.15)
        for ax in (a,b,c,d):
            ax.grid(axis="y", color="#DCE4E9", lw=.7)
            ax.set_axisbelow(True)
            ax.tick_params(length=0, pad=5)
        a.set_title("1   批量提交   /   每块摊销时间", loc="left")
        a.set_yscale("log", base=10)
        a.set_yticks([1, 2, 5, 10, 20, 50, 100], labels=["1","2","5","10","20","50","100"])
        a.set_ylabel("µs / 块（对数轴）")
        b.set_title("2   链式提交   /   提交阶段" if chain else
                    "2   链式提交   /   论文 §8.5，远端 8 盘", loc="left")
        values = [chain["issue", 50], paper[0][1:]] if chain else [r[1:] for r in paper]
        b.set_facecolor("#F7F5EF")
        b.set_ylabel("P50（µs）")
        for i, label in enumerate(["等待回读", "链式提交"]):
            bars = b.bar([i*.36-.18, 1+i*.36-.18], [v[i] for v in values],
                         .34, color=["#586378","#74478D"][i], label=label, hatch=["","//"][i],
                         edgecolor="white")
            b.bar_label(bars, fmt="%.2f", padding=3)
        b.set_xticks([0,1], ["本机 IB · 注册内存", "论文 §8.5 · 远端 8 盘"] if chain else ["提交阶段", "整批"])
        b.set_ylim(0, max(map(max, values))*1.19 if chain else 180)
        b.legend(loc="upper left")
        c.set_title("3   Backoff   /   每批 CQ 空轮数降幅", loc="left")
        d.set_title("4   Refill   /   整批 P50 降幅", loc="left")
        for ax in (a,c):
            ax.set_xticks(range(len(sizes)), sizes)
            ax.set_xlabel("每批块数（等距分类）")
        for ax in (c,d):
            ax.axhline(0, color="#83929F", lw=1)
            ax.yaxis.set_major_formatter(FuncFormatter(lambda y, _: f"{y:g}%"))
        for i,(bus,name) in enumerate(drives.items()):
            label = f"{bus}  {name}"
            baseline = [data[bus,n,"pipelined"] for n in sizes]
            a.plot([r["total_p50_us"]/n for r,n in zip(baseline,sizes)],
                   ["o-","s--"][i], color=colors[i], label=label, ms=5)
            gain = [100*(1-data[bus,n,"backoff"]["empty_rounds"]/r["empty_rounds"])
                    if r["empty_rounds"] else float("nan") for n,r in zip(sizes,baseline)]
            c.plot(gain, ["o-","s--"][i], color=colors[i], label=label, ms=5)
            ns = [n for n in sizes if n > 255]
            bars = d.bar([j+i*.38-.19 for j in range(len(ns))],
                         [data[bus,n,"refill"]["p50_gain_vs_pipeline_pct"] for n in ns],
                         .37, color=colors[i], edgecolor="white", hatch=["","//"][i], label=label)
            d.bar_label(bars, fmt="%.1f%%", padding=4)
            d.set_xticks(range(len(ns)), ns)
        d.set_xlabel("每批块数")
        d.margins(y=.22)
        a.legend()
        c.legend(loc="lower left", ncol=2)
        d.legend(loc="upper left")
        fig.savefig(out / "comparison.png", dpi=140, facecolor="white",
                    metadata={"Source":out.name + "/comparison.csv", "Software":mpl.__version__})
        plt.close(fig)
