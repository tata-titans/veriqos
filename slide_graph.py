#!/usr/bin/env python3
"""Slide version of the household graph: all 4 settings (normal router, CAKE fixed at 95, CAKE fixed at 18, VeriQoS),
bigger text, no title or footnote.

  python3 slide_graph.py results/household_20261031_035911  [out_name]

Writes <folder>/household_slide.png (300 dpi) and household_slide.svg.
Same measured data and same median/band method as make_report.py.
The first 10 s (VM warm-up) are cut; the full report (household.png) shows them and all 4 settings.
"""
import math, os, statistics, sys

import make_report as m
import matplotlib.pyplot as plt
from matplotlib.lines import Line2D

T0 = 10.0                # first 10 s = VM warm-up (idle timers), shown in the full report, cut here
MODES = ["fifo", "cake_static", "cake_low", "veriqos"]
NAME = {"fifo": "Normal router", "cake_static": "CAKE fixed at 95", "cake_low": "CAKE fixed at 18",
        "veriqos": "VeriQoS"}
FS = 13                  # base font size for a slide
N_RUNS = 10


def sq_size(frac):       # square area (points^2) and opacity for the share of TVs that froze at that moment
    return 30 + 120 * frac, 0.35 + 0.65 * frac


def style(ax):
    m.style_axes(ax)
    ax.tick_params(labelsize=FS - 1)


def main():
    root = sys.argv[1].rstrip("/")
    runs = {}
    for mode in MODES:
        dirs = sorted((os.path.join(root, mode, d) for d in os.listdir(os.path.join(root, mode))),
                      key=lambda p: int(p.rsplit("run", 1)[1]))
        rr = [m.load_run(d) for d in dirs if os.path.exists(os.path.join(d, "meta.json"))]
        runs[mode] = [r for r in rr if m.send_gap(r) <= m.PAUSE_S]
    global N_RUNS
    N_RUNS = min(len(v) for v in runs.values())
    any_run = runs["veriqos"][0]
    D = any_run["meta"]["duration"]
    t_drop = m.event_time(any_run, "wan 20") or 30
    t_back = m.event_time(any_run, "wan 100") or 60
    t_dl = m.event_time(any_run, "download") or 10
    x1 = D - 1.5

    plt.rcParams["font.size"] = FS
    fig, (a1, a2, a3) = plt.subplots(3, 1, figsize=(12, 8.3), sharex=True,
                                     gridspec_kw={"height_ratios": [2.6, 1.8, 1.4]})
    fig.patch.set_facecolor(m.SURFACE)
    for ax in (a1, a2, a3):
        style(ax)
        ax.axvspan(t_drop, t_back, color=m.SHADE, zorder=0)
        for t in (t_dl, t_drop, t_back):
            ax.axvline(t, color=m.INK2, lw=0.9, ls=":")
        ax.set_xlim(T0, x1)
    tr = a1.get_xaxis_transform()
    a1.text(t_dl + 0.4, 1.02, "Big download starts", transform=tr, fontsize=FS - 1, color=m.INK2, va="bottom")
    a1.text(t_drop + 0.4, 1.02, "Internet drops 100 → 20 Mbit/s", transform=tr, fontsize=FS - 1, color=m.INK,
            fontweight="bold", va="bottom")
    a1.text(t_back + 0.4, 1.02, "Back to 100", transform=tr, fontsize=FS - 1, color=m.INK2, va="bottom")

    # 1) call delay (game is identical within 1 ms in every setting, so one line stands for both)
    for mode in MODES:
        m.draw_band(a1, m.band(runs[mode], lambda r: r["call"], 0.5), m.STYLE[mode], label=NAME[mode])
    m.plain_log(a1, [20, 50, 100, 200, 500])
    a1.set_ylim(14.5, 2600)
    a1.axhline(m.LINE_RTT_MS, color=m.INK2, lw=0.9, ls=(0, (1, 2)))
    a1.axhline(m.LINE_RTT_MS + m.BAD_MS, color=m.INK2, lw=0.9, ls=(0, (1, 2)))
    a1.text(t_drop - 0.5, (m.LINE_RTT_MS + m.BAD_MS) * 1.04, "+15 ms: lag becomes noticeable", ha="right",
            va="bottom", fontsize=FS - 3, color=m.INK2)
    a1.text(T0 + 0.4, m.LINE_RTT_MS * 0.97, "20 ms = the line's own delay (no lag)", ha="left", va="top",
            fontsize=FS - 3, color=m.INK2)
    p95 = {mode: statistics.median(m.added_p95(r, t_drop, t_back) for r in runs[mode]) for mode in MODES}
    a1.text(46.5, 1350, f"Normal router: +{p95['fifo']:.0f} ms lag", ha="center", va="bottom", fontsize=FS,
            color=m.STYLE["fifo"]["color"], fontweight="bold")
    a1.text(46.5, 850, f"CAKE fixed at 95: +{p95['cake_static']:.0f} ms lag", ha="center", va="bottom", fontsize=FS,
            color=m.STYLE["cake_static"]["color"], fontweight="bold")
    a1.text(46.5, 40, f"VeriQoS: +{p95['veriqos']:.0f} ms lag", ha="center", va="bottom", fontsize=FS,
            color=m.STYLE["veriqos"]["color"], fontweight="bold")
    a1.text(46.5, 68, f"CAKE fixed at 18: +{p95['cake_low']:.0f} ms lag", ha="center", va="bottom", fontsize=FS,
            color=m.STYLE["cake_low"]["color"], fontweight="bold")
    a1.set_ylabel("Call & game delay\n(ms, round trip)", fontsize=FS, color=m.INK2)

    # 2) internet used vs real line speed
    for mode in MODES:
        m.draw_band(a2, m.band(runs[mode], lambda r: r["rate"], 1.0, statistics.mean), m.STYLE[mode], label="_")
    cap = any_run["meta"]["capacity_down_mbit"]
    xs, ys = [], []
    for (ta, ca), (tb, _) in zip(cap, cap[1:] + [(D, None)]):
        xs += [ta, tb]; ys += [ca, ca]
    a2.plot(xs, ys, color=m.INK, lw=1.1, ls=(0, (4, 3)), label="Real line speed")
    a2.set_ylim(0, 112)
    a2.set_yticks([0, 20, 50, 100])
    a2.text(x1 - 0.3, 103, "VeriQoS: back to full speed", fontsize=FS - 1, color=m.STYLE["veriqos"]["color"],
            fontweight="bold", ha="right", va="bottom")
    a2.text(x1 - 0.3, 24, "CAKE 18: stuck at 18", fontsize=FS - 1, color=m.STYLE["cake_low"]["color"],
            fontweight="bold", ha="right", va="bottom")
    a2.set_ylabel("Internet used,\nall devices (Mbit/s)", fontsize=FS, color=m.INK2)

    # 3) TV freezes (bottom strip)
    a3.grid(False)
    for i, mode in enumerate(MODES):
        y = len(MODES) - 1 - i
        late = [c for r in runs[mode] for tv in r.get("tv", []) for c in tv if c["late"] and c["deadline"] >= T0]
        n_tv = sum(len(r.get("tv", [])) for r in runs[mode]) or 1
        per_t = {}
        for c in late:
            k = round(c["deadline"])
            per_t[k] = per_t.get(k, 0) + 1
        a3.axhline(y, color=m.GRID, lw=0.8, zorder=0)
        for t, cnt in per_t.items():
            if t < x1:
                s, a = sq_size(cnt / n_tv)
                a3.scatter([t], [y], s=s, color=m.TV_RED, alpha=a, marker="s", lw=0, zorder=3)
        total = sum(m.tv_late(r, 0, D) or 0 for r in runs[mode])
        med = statistics.median(m.tv_late(r, 0, D) or 0 for r in runs[mode])
        txt = (f"{med:g} per run" if med >= 1 else
               ("none" if total == 0 else f"{total} in {len(runs[mode])} runs"))
        a3.text(1.012, y, txt, transform=a3.get_yaxis_transform(), ha="left", va="center", fontsize=FS - 1,
                color=m.INK, fontweight="bold", clip_on=False)
    a3.set_yticks(range(len(MODES)))
    a3.set_yticklabels([NAME[x] for x in reversed(MODES)], fontsize=FS - 1)
    a3.set_ylim(-0.6, len(MODES) - 0.4)
    a3.set_ylabel("TV freezes", fontsize=FS, color=m.INK2)
    a3.set_xlabel("Time (seconds)", fontsize=FS, color=m.INK2)

    # legends: the lines, then the three kinds of square
    h, l = a1.get_legend_handles_labels()
    hh, ll = a2.get_legend_handles_labels()
    h += [x for x, y in zip(hh, ll) if not y.startswith("_")]
    l += [y for y in ll if not y.startswith("_")]
    leg = fig.legend(h, l, loc="upper left", ncol=5, frameon=False, fontsize=FS - 1, bbox_to_anchor=(0.175, 1.0),
                     columnspacing=1.4, handletextpad=0.6)
    sq = []
    for frac in (1.0, 0.5, 0.05):
        s, a = sq_size(frac)
        sq.append(Line2D([], [], marker="s", ls="none", color=m.TV_RED, alpha=a, markersize=math.sqrt(s),
                         markeredgewidth=0))
    key = fig.legend(sq, [f"Every TV froze (all 3 TVs, in all {N_RUNS} runs)", "About half the TVs froze",
                          "Rare: 1–3 TVs froze, in one run"],
                     title="TV freeze = a 4-second piece of video arrived late, so the picture stops:",
                     loc="upper left", ncol=3, frameon=False, fontsize=FS - 2, title_fontsize=FS - 1,
                     bbox_to_anchor=(0.175, 0.95), columnspacing=2.0, handletextpad=0.5, alignment="left")
    for lg in (leg, key):
        for t in lg.get_texts():
            t.set_color(m.INK)
    key.get_title().set_color(m.INK)
    fig.subplots_adjust(left=0.175, top=0.815, bottom=0.08, right=0.875, hspace=0.13)
    out = sys.argv[2] if len(sys.argv) > 2 else "household_slide"
    for ext, kw in (("png", {"dpi": 300}), ("svg", {})):
        fig.savefig(os.path.join(root, f"{out}.{ext}"), facecolor=m.SURFACE, **kw)
    print("saved", os.path.join(root, out + ".png"))


if __name__ == "__main__":
    main()
