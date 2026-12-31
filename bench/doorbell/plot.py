"""Plot paired P50/P99 gains over refill, without smoothing."""
import matplotlib as mpl
mpl.use("Agg")
import matplotlib.pyplot as plt


def plot(out, data, drives, sizes, policies):
    colors = {"db32": "#007C83", "db64": "#C15A19", "db128": "#76528B"}
    markers = {"51": "o", "cc": "s"}
    with mpl.rc_context({"font.family":["DejaVu Sans","Noto Sans CJK JP"],
                         "axes.spines.top":False,"axes.spines.right":False,
                         "axes.edgecolor":"#83929F","text.color":"#172E42",
                         "axes.labelcolor":"#172E42"}):
        fig, axes = plt.subplots(1,2,figsize=(11,4.1),layout="constrained")
        for ax, metric, title in zip(axes, ("p50_gain_vs_refill_pct","p99_gain_vs_refill_pct"),
                                     ("P50 延迟变化","P99 延迟变化")):
            ax.axhline(0,color="#687887",lw=1)
            ax.grid(axis="y",color="#DCE4E9",lw=.7)
            ax.set_axisbelow(True)
            ax.set_xticks(range(len(sizes)),sizes)
            ax.set_xlabel("每批请求数")
            ax.set_ylabel("相对 Refill 的降低比例（正值为改善）")
            ax.set_title(title,loc="left",weight="bold")
            ax.yaxis.set_major_formatter(lambda value, _:f"{value:g}%")
            for bus,name in drives.items():
                for policy in policies:
                    ax.plot(range(len(sizes)),
                            [data[bus,n,policy][metric] for n in sizes],
                            color=colors[policy],marker=markers[bus],
                            linestyle="-" if bus=="51" else "--",
                            label=f"{policy[2:]} · {name}")
        handles, labels=axes[0].get_legend_handles_labels()
        fig.legend(handles,labels,loc="outside lower center",ncol=3,frameon=False)
        fig.savefig(out/"comparison.png",dpi=150,facecolor="white",
                    metadata={"Source":"comparison.csv","Software":mpl.__version__})
        plt.close(fig)
