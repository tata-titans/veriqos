#!/usr/bin/env python3
"""VeriQoS Lab - turns a results folder into graphs + a plain-language table.

  python3 make_report.py results/drop_20261101_101500

Writes into that folder: summary.md (numbers to copy), summary.csv (median,
quartiles, min, max for every number) and a picture for the scenario.
Every number here is MEASURED in the emulated lab - nothing is estimated.
Table cells read "median [middle 50% of runs]": e.g. 12 [11-14] means half
of the runs were between 11 and 14, and the typical run was 12.
"""
import csv, glob, json, os, statistics, sys
from collections import defaultdict

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.ticker import FixedLocator, NullLocator, FuncFormatter

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "veriqos"))

# Colours (checked for colour-blind safety; unmanaged baseline drawn in neutral grey)
SURFACE, INK, INK2, GRID, SHADE = "#fcfcfb", "#0b0b0b", "#52514e", "#e4e3df", "#efeee9"
STYLE = {
    "fifo":           dict(color="#52514e", lw=1.6, ls="-",  label="Normal router (no queue control)"),
    "cake_static":    dict(color="#eb6834", lw=1.6, ls="-",  label="CAKE, fixed at 95 Mbit/s"),
    "cake_low":       dict(color="#1baf7a", lw=1.6, ls="--", label="CAKE, fixed low at 18 Mbit/s"),
    "veriqos":        dict(color="#2a78d6", lw=2.4, ls="-",  label="VeriQoS (adaptive + self-check)"),
    "veriqos_intent": dict(color="#eb6834", lw=2.4, ls="-",  label="VeriQoS + 'prioritise my call'"),
    "veriqos_intent_bad": dict(color="#e34948", lw=2.4, ls="-", label="Priority in the WRONG lane (guard test)"),
    # Round 2 settings
    "cake_autorate":  dict(color="#8b5cf6", lw=1.8, ls="-",  label="cake-autorate (open-source adaptive CAKE)"),
    "veriqos_auto":   dict(color="#1baf7a", lw=2.4, ls="-",  label="VeriQoS finds the call by itself (auto-protect)"),
    "veriqos_icmp":   dict(color="#1baf7a", lw=2.0, ls="--", label="VeriQoS, real-router mode (ICMP + nftables)"),
    "veriqos_nowatchdog": dict(color="#e34948", lw=1.8, ls="-", label="VeriQoS crashes, NO watchdog"),
}
SHORT = {"fifo": "Normal router", "cake_static": "CAKE fixed 95", "cake_low": "CAKE fixed 18", "veriqos": "VeriQoS",
         "cake_autorate": "cake-autorate", "veriqos_auto": "VeriQoS auto", "veriqos_icmp": "VeriQoS real-mode",
         "veriqos_nowatchdog": "No watchdog"}
BAD_MS = 15        # "noticeable" extra delay for a call
LINE_RTT_MS = 20   # the emulated line adds 10 ms each way


# ------------------------------------------------------------------ stats helpers
def pct(v, p):
    v = sorted(v)
    if not v:
        return float("nan")
    k = (len(v) - 1) * p / 100
    lo, hi = int(k), min(int(k) + 1, len(v) - 1)
    return v[lo] + (v[hi] - v[lo]) * (k - lo)


def stats(vals):
    v = [x for x in vals if x is not None and x == x]
    return {"n": len(vals), "ok": len(v), "median": statistics.median(v) if v else float("nan"),
            "p25": pct(v, 25), "p75": pct(v, 75), "min": min(v) if v else float("nan"),
            "max": max(v) if v else float("nan")}


def agg(vals, fmt="{:.0f}", none_word="not recovered"):
    """'median [p25-p75]' over runs; notes how many runs had no value."""
    s = stats(vals)
    if not s["ok"]:
        return none_word if any(x is None for x in vals) else "n/a"
    txt = fmt.format(s["median"])
    if s["ok"] > 1:
        txt += f" [{fmt.format(s['p25'])}-{fmt.format(s['p75'])}]"
    if s["ok"] < s["n"]:
        txt += f" ({s['n'] - s['ok']}/{s['n']} runs {none_word})"
    return txt


def csv_cells(vals):
    s = stats(vals)
    return [f"{s[k]:.3g}" if s[k] == s[k] else "" for k in ("median", "p25", "p75", "min", "max")] + [s["ok"]]


# ------------------------------------------------------------------ loading
def iperf_intervals(path, t_offset):
    """Per-second throughput (Mbit/s) from an iperf3 -J file, on the run's time axis."""
    if not os.path.exists(path):
        return []
    try:
        j = json.load(open(path))
    except ValueError:
        return []
    return [(t_offset + iv["sum"]["start"] + 0.5, iv["sum"]["bits_per_second"] / 1e6) for iv in j.get("intervals", [])]


def load_run(d):
    meta = json.load(open(os.path.join(d, "meta.json")))
    t0 = meta["t0"]
    call = []
    for r in csv.DictReader(open(os.path.join(d, "call.csv"))):
        t = float(r["t_send"]) - t0
        call.append((t, (float(r["t_recv"]) - float(r["t_send"])) * 1000 if r["t_recv"] else None))
    cnt = [(float(r["t"]) - t0, int(r["rx_bytes"])) for r in csv.DictReader(open(os.path.join(d, "download_counter.csv")))]
    rate = []
    for (ta, ba), (tb, bb) in zip(cnt, cnt[1:]):
        if tb > ta:
            rate.append(((ta + tb) / 2, (bb - ba) * 8 / 1e6 / (tb - ta)))
    run = {"dir": d, "meta": meta, "call": call, "cnt": cnt, "rate": rate}
    vf = os.path.join(d, "video.csv")
    if os.path.exists(vf):
        rows = list(csv.DictReader(open(vf)))
        run["video"] = [(float(r["t_send"]) - t0, (float(r["t_recv"]) - float(r["t_send"])) * 1000) for r in rows]
        run["video_expected"] = int(rows[0]["expected_packets"]) if rows else 0
        size = meta.get("params", {}).get("video_size", 1200)
        per_s = defaultdict(int)
        for r in rows:
            per_s[int(float(r["t_recv"]) - t0)] += size
        run["video_rate"] = sorted((k + 0.5, v * 8 / 1e6) for k, v in per_s.items())
    t_dl = None
    for e in meta["events"]:
        if e["what"] in ("download", "bulk_mix"):
            t_dl = e["t"]
    for e in meta["events"]:
        if e["what"] == "upload_bulk":
            t_dl = e["t"]
    if t_dl is not None:
        run["pc"] = iperf_intervals(os.path.join(d, "iperf3.json"), t_dl)
        run["sync"] = iperf_intervals(os.path.join(d, "iperf3_sync.json"), t_dl)
        run["greedy"] = iperf_intervals(os.path.join(d, "iperf3_greedy.json"), t_dl)
    gf = os.path.join(d, "game.csv")
    if os.path.exists(gf):
        run["game"] = [(float(r["t_send"]) - t0, (float(r["t_recv"]) - float(r["t_send"])) * 1000 if r["t_recv"] else None)
                       for r in csv.DictReader(open(gf))]
    tvs = []
    for f in sorted(glob.glob(os.path.join(d, "tv[0-9].csv"))):
        tvs.append([{"k": int(r["chunk"]), "sched": float(r["t_sched"]) - t0, "req": float(r["t_req"]) - t0,
                     "done": float(r["t_done"]) - t0 if r["t_done"] else None,
                     "deadline": float(r["deadline"]) - t0, "bytes": int(r["bytes"]), "late": r["late"] == "1"}
                    for r in csv.DictReader(open(f))])
    if tvs:
        run["tv"] = tvs
    tf = os.path.join(d, "controller_ticks.jsonl")
    if os.path.exists(tf):
        ticks = [j for j in map(json.loads, open(tf)) if j["dir"] == "down"]
        run["shaper"] = [(j["t"] - t0, j["rate_mbit"]) for j in ticks]
        run["train"] = [(j["t"] - t0, j["train_mbit"]) for j in ticks if j.get("train_mbit")]
    cf = os.path.join(d, "controller_cpu.json")
    if os.path.exists(cf):
        run["cpu"] = json.load(open(cf))["cpu_percent_of_one_core"]
    df = os.path.join(d, "decisions.jsonl")
    run["decisions"] = [json.loads(l) for l in open(df)] if os.path.exists(df) else []
    return run


def event_time(run, what):
    for e in run["meta"]["events"]:
        if e["what"].startswith(what):
            return e["t"]
    return None


# ------------------------------------------------------------------ per-run metrics
def idle_ms(run):
    """The line's normal call delay: the lowest 1% of all call delays in the run
    (about the 20 ms round trip the emulated line adds)."""
    v = [r for t, r in run["call"] if r is not None]
    return pct(v, 1) if v else float("nan")


def added_p95(run, a, b):
    v = [r for t, r in run["call"] if a <= t < b and r is not None]
    return pct(v, 95) - idle_ms(run) if v else float("nan")


def loss_pct(run, a, b):
    v = [r for t, r in run["call"] if a <= t < b]
    return 100 * sum(r is None for r in v) / len(v) if v else float("nan")


def mbit(run, a, b):
    pts = [(t, by) for t, by in run["cnt"] if a <= t <= b]
    if len(pts) < 2:
        return float("nan")
    return (pts[-1][1] - pts[0][1]) * 8 / 1e6 / (pts[-1][0] - pts[0][0])


def binned(points, width=0.5, fn=statistics.median):
    out, cur, acc = [], None, []
    for t, v in sorted((p for p in points if p[1] is not None), key=lambda p: p[0]):
        k = int(t // width)
        if cur is not None and k != cur and acc:
            out.append(((cur + 0.5) * width, fn(acc))); acc = []
        cur = k; acc.append(v)
    if acc:
        out.append(((cur + 0.5) * width, fn(acc)))
    return out


def full_speed_s(run, t_back, target_mbit):
    """Seconds after the line speed returns until the download reaches target_mbit (0.5 s average)."""
    for t, v in binned(run["rate"], 0.5, statistics.mean):
        if t >= t_back and v >= target_mbit:
            return max(0.0, t - 0.25 - t_back)
    return None


def recovery_s(run, t_drop, t_end, hold_s=3.0):
    """Seconds after the drop until the call's typical (median per 1 s) extra delay is
    under 15 ms and stays under it for at least 3 s."""
    idle = idle_ms(run)
    ok_since = None
    for t, med in binned([(t, r) for t, r in run["call"] if t_drop <= t < t_end], 1.0):
        if med - idle < BAD_MS:
            ok_since = t - 0.5 if ok_since is None else ok_since
            if t + 0.5 - ok_since >= hold_s:
                return max(0.0, ok_since - t_drop)
        else:
            ok_since = None
    return None


def late_pct(run, a, b):
    idle = idle_ms(run)
    v = [r for t, r in run["call"] if a <= t < b]
    return 100 * sum(1 for r in v if r is None or r > idle + BAD_MS) / len(v) if v else float("nan")


def video_p95(run, a=15, b=None):
    v = [d for t, d in run.get("video", []) if t >= a and (b is None or t < b)]
    return pct(v, 95) if v else float("nan")


def video_loss(run):
    exp = run.get("video_expected", 0)
    return max(0.0, 100 * (1 - len(run.get("video", [])) / exp)) if exp else float("nan")


def series_mean(points, a, b):
    v = [x for t, x in points if a <= t < b]
    return statistics.mean(v) if v else float("nan")


def est_err(run, a, b, true_mbit):
    """Median error (%) of the burst line-speed estimate vs the real emulated line speed."""
    v = [x for t, x in run.get("train", []) if a <= t < b]
    return 100 * (statistics.median(v) - true_mbit) / true_mbit if v else None


def series_min(points, a, b):
    v = [x for t, x in points if a <= t < b]
    return min(v) if v else float("nan")


# ------------------------------------------------------------------ drawing helpers
def plain_log(ax, ticks):
    """Log scale with ordinary numbers (20, 50, 100 ...) instead of 10^2."""
    ax.set_yscale("log")
    ax.yaxis.set_major_locator(FixedLocator(ticks))
    ax.yaxis.set_minor_locator(NullLocator())
    ax.yaxis.set_major_formatter(FuncFormatter(lambda v, _: f"{v:g}"))


def style_axes(ax):
    ax.set_facecolor(SURFACE)
    for s in ("top", "right"):
        ax.spines[s].set_visible(False)
    for s in ("left", "bottom"):
        ax.spines[s].set_color(GRID)
    ax.tick_params(colors=INK2, labelsize=9)
    ax.grid(axis="y", color=GRID, lw=0.8)
    ax.set_axisbelow(True)


def vline(ax, t, text, label, color=INK2, ls=":", lw=0.9, ha="center", bold=False):
    """A vertical event line; its label goes above the top panel only."""
    ax.axvline(t, color=color, lw=lw, ls=ls)
    if label:
        ax.text(t, 1.01, text, transform=ax.get_xaxis_transform(), ha=ha, va="bottom", fontsize=9,
                color=INK if bold else INK2, fontweight="bold" if bold else "normal")


def mark_events(ax, run, label=False):
    """Shade reduced-capacity periods and draw + label EVERY event line."""
    meta = run["meta"]
    D, cap = meta["duration"], meta["capacity_down_mbit"]
    for (ta, ca), (tb, _) in zip(cap, cap[1:] + [(D, None)]):
        if ca < meta["plan_mbit"][0]:
            ax.axvspan(ta, tb, color=SHADE, zorder=0)
            vline(ax, ta, f"Internet drops to {ca:g} Mbit/s", label, ha="left")
            if tb < D:
                vline(ax, tb, f"Speed returns to {meta['plan_mbit'][0]:g}", label, ha="left")
    t_dl = event_time(run, "download")
    if t_dl is not None:
        vline(ax, t_dl, "Download starts", label, ha="right")


def band(runs, getter, width, fn=statistics.median):
    """Median line and middle-50% band across runs, on a common time grid."""
    grid = defaultdict(list)
    for r in runs:
        for t, v in binned(getter(r), width, fn):
            grid[round(t, 3)].append(v)
    need = max(1, len(runs) // 2)
    pts = [(t, statistics.median(v), pct(v, 25), pct(v, 75)) for t, v in sorted(grid.items()) if len(v) >= need]
    return pts


def draw_band(ax, pts, st, label=None, alpha=0.16):
    if not pts:
        return
    t, m, lo, hi = zip(*pts)
    ax.fill_between(t, lo, hi, color=st["color"], alpha=alpha, lw=0)
    ax.plot(t, m, color=st["color"], lw=st["lw"], ls=st["ls"], label=label or st["label"])


def footnote(fig, n, extra="", live_text=None):
    where = (f"Measured on the REAL internet, {n} runs per setting: line = median, band = middle 50% of runs. {live_text}. "
             if live_text else f"Measured in VeriQoS Lab, {n} runs per setting: line = median, band = middle 50% of runs. "
             "ISP line EMULATED with Linux netem (10 ms each way, 1000-packet buffer). ")
    fig.text(0.06, 0.005, where + extra, fontsize=7.5, color=INK2, wrap=True)


AWAKE_NOTE = ("Before traffic starts, the idle virtual machine wakes its timers late, adding 10-70 ms in EVERY "
              "setting (it varies run to run, not by setting; see the idle check). Under load all timers are on time.")
AWAKE_ON_NOTE = ("The VM's CPUs were kept awake at the lowest priority in EVERY setting: an idle VM wakes its timers late "
                 "and adds 10-70 ms that a real router would not have (measured: idle 52 ms vs 20.1 ms awake).")


def awake_note(runs_by_mode):
    r = next(iter(runs_by_mode.values()))[0]
    return AWAKE_ON_NOTE if r["meta"].get("keep_awake") else AWAKE_NOTE


def ref_lines(ax, x_right):
    ax.axhline(LINE_RTT_MS, color=INK, lw=0.9, ls=(0, (5, 3)))
    ax.axhline(LINE_RTT_MS + BAD_MS, color=INK2, lw=0.8, ls=(0, (1, 2)))
    ax.text(x_right, LINE_RTT_MS * 0.93, "Line's own delay: 20 ms (baseline)", ha="right", va="top", fontsize=8,
            color=INK)
    ax.text(x_right, (LINE_RTT_MS + BAD_MS) * 1.03, "+15 ms: lag starts to be noticeable", ha="right",
            va="bottom", fontsize=8, color=INK2)


# ------------------------------------------------------------------ scenario: speed drop
def fig_timeline(runs_by_mode, path, title):
    fig, (a1, a2) = plt.subplots(2, 1, figsize=(12, 7.4), sharex=True, gridspec_kw={"height_ratios": [3, 2]})
    fig.patch.set_facecolor(SURFACE)
    any_run = next(iter(runs_by_mode.values()))[0]
    D = any_run["meta"]["duration"]
    for ax in (a1, a2):
        style_axes(ax); mark_events(ax, any_run, label=(ax is a1))
    for m, runs in runs_by_mode.items():
        st = STYLE[m]
        draw_band(a1, band(runs, lambda r: r["call"], 0.5), st)
        draw_band(a2, band(runs, lambda r: r["rate"], 1.0, statistics.mean), st, label="_")
        if m in ("veriqos", "veriqos_icmp") and runs[0].get("shaper"):   # also live runs (VeriQoS's own limit)
            sp = band(runs, lambda r: r["shaper"], 0.5)
            a2.plot([p[0] for p in sp], [p[1] for p in sp], color=st["color"], lw=1.0, ls=":",
                    label=f"{SHORT[m]} speed limit (its own estimate, median)")
    cap = any_run["meta"]["capacity_down_mbit"]
    xs, ys = [], []
    for (ta, ca), (tb, _) in zip(cap, cap[1:] + [(D, None)]):
        xs += [ta, tb]; ys += [ca, ca]
    meta = any_run["meta"]
    line_label = ("Line speed: speed test before the run (real)" if meta.get("scenario") == "live_real"
                  else "Line cap (emulated)" if meta.get("live") else "Real line speed (emulated)")
    a2.plot(xs, ys, color=INK, lw=1.0, ls=(0, (4, 3)), label=line_label)
    for ax in (a1, a2):
        ax.set_xlim(0, D - 1.5)            # last second = traffic shutting down
    plain_log(a1, [20, 30, 50, 100, 200, 500, 1000])
    ref_lines(a1, D - 2)
    a1.set_ylabel("Call delay, round trip (ms)\nmedian per 0.5 s", color=INK2, fontsize=10)
    a2.set_ylabel("Download speed (Mbit/s)", color=INK2, fontsize=10)
    a2.set_xlabel("Time (seconds)", color=INK2, fontsize=10)
    h, l = a1.get_legend_handles_labels()
    h2, l2 = a2.get_legend_handles_labels()
    keep = [(x, y) for x, y in zip(h2, l2) if not y.startswith("_")]
    leg = fig.legend(h + [k[0] for k in keep], l + [k[1] for k in keep], loc="upper left", ncol=3, frameon=False,
                     fontsize=9.5, bbox_to_anchor=(0.06, 0.94))
    for t in leg.get_texts():
        t.set_color(INK)
    fig.suptitle(title, x=0.06, y=0.99, ha="left", fontsize=13, color=INK, fontweight="bold")
    footnote(fig, len(next(iter(runs_by_mode.values()))), "" if meta.get("live") else awake_note(runs_by_mode),
             live_text=meta.get("emulation") if meta.get("live") else None)
    fig.subplots_adjust(left=0.08, right=0.98, top=0.80, bottom=0.11, hspace=0.12)
    fig.savefig(path, dpi=200, facecolor=SURFACE)
    plt.close(fig)


def report_live(root, runs_by_mode):
    """Real-internet tests (run_experiment.py live_drop / live_real). Same table as the lab drop test, with
    the live line speeds; settings labelled for what they are; every run states what was real and what emulated."""
    any_run = next(iter(runs_by_mode.values()))[0]
    meta = any_run["meta"]
    plan = meta["plan_mbit"][0]
    for m, lab_label in (("cake_static", "CAKE, fixed at 95% of the line cap"),):
        STYLE[m] = dict(STYLE[m], label=lab_label)
    STYLE["veriqos"] = dict(STYLE["veriqos"], label="VeriQoS (real-router mode: ICMP + nftables)")
    note = [f"\n**What was real:** {meta['emulation']}. Every run started from a fresh live lab. The real internet "
            "changes from minute to minute, so runs of different settings are interleaved (run 1 of each, then run 2 ...).\n"]
    if meta["scenario"] == "live_real":
        plans = {m: [r["meta"]["plan_mbit"] for r in rs] for m, rs in runs_by_mode.items()}
        note.append("Speed test before each run (down/up Mbit/s): " +
                    "; ".join(f"{SHORT.get(m, m)} " + ", ".join(f"{d:g}/{u:g}" for d, u in v) for m, v in plans.items()) + "\n")
        D = meta["duration"]
        metrics = [
            ("Call extra delay p95, before the download (ms)", lambda r: added_p95(r, 2, 10), "{:.0f}"),
            ("Call extra delay p95, during the download (ms)", lambda r: added_p95(r, 15, D - 2), "{:.0f}"),
            ("Call packets >15 ms late, during the download (%)", lambda r: late_pct(r, 15, D - 2), "{:.1f}"),
            ("Call packets lost (%)", lambda r: loss_pct(r, 10, D), "{:.1f}"),
            ("Download (Mbit/s)", lambda r: mbit(r, 15, D - 2), "{:.1f}"),
            ("Download as % of the speed test", lambda r: 100 * mbit(r, 15, D - 2) / r["meta"]["plan_mbit"][0], "{:.0f}"),
            ("Controller CPU (% of 1 core)", lambda r: r.get("cpu"), "{:.1f}"),
        ]
        return table_report(root, runs_by_mode, metrics, "real internet, real line", any_run, extra_md=note,
                            fig=lambda: fig_timeline(runs_by_mode, os.path.join(root, "timeline.png"),
                                                     "Real internet: a call during a real download (nothing emulated)"))
    drop = meta.get("events") and next((e for e in meta["events"] if e["what"].startswith("line")), None)
    low = float(drop["what"].split()[1]) if drop else plan
    return report_drop(root, runs_by_mode, title="Real internet: a call during a real download when the line cap drops "
                       f"{plan:g} -> {low:g} Mbit/s (cap emulated)", drop_ev=f"line {low:g}", back_ev=f"line {plan:g}",
                       full_mbit=plan, low_mbit=low, extra_md=note)


def report_call_dl(root, runs_by_mode):
    """The brief's first scenario (Evaluator page, Test 1): a big download starts during a video call, steady line."""
    any_run = next(iter(runs_by_mode.values()))[0]
    D = any_run["meta"]["duration"]
    t_dl = event_time(any_run, "download") or 10
    metrics = [
        ("Call extra delay p95, before the download (ms)", lambda r: added_p95(r, 2, t_dl), "{:.0f}"),
        ("Call extra delay p95, during the download (ms)", lambda r: added_p95(r, t_dl + 5, D - 2), "{:.0f}"),
        ("Call packets >15 ms late, during the download (%)", lambda r: late_pct(r, t_dl + 5, D - 2), "{:.1f}"),
        ("Call packets lost (%)", lambda r: loss_pct(r, t_dl, D), "{:.1f}"),
        ("Video-call packets, delay p95 during the download (ms)", lambda r: video_p95(r, t_dl + 5, D - 2), "{:.0f}"),
        ("Video-call packets lost (%)", video_loss, "{:.1f}"),
        ("Download (Mbit/s)", lambda r: mbit(r, t_dl + 5, D - 2), "{:.1f}"),
        ("Controller CPU (% of 1 core)", lambda r: r.get("cpu"), "{:.1f}"),
    ]
    return table_report(root, runs_by_mode, metrics, "a big download starts during a video call", any_run, extra_md=[
        "'Extra delay' = call delay minus the line's normal delay (lowest 1% of call delays in that run, about the "
        "20 ms round trip of the emulated line).\n",
        f"The download starts at {t_dl:.0f} s; 'during the download' counts from {t_dl + 5:.0f} s (TCP has ramped up) "
        "until 2 s before the end.\n"],
        fig=lambda: fig_timeline(runs_by_mode, os.path.join(root, "timeline.png"),
                                 "A work call when a big download starts (steady line)"))


def report_drop(root, runs_by_mode, extra_metrics=(), title=None, drop_ev="wan 20", back_ev="wan 100",
                full_mbit=None, low_mbit=20, extra_md=()):
    any_run = next(iter(runs_by_mode.values()))[0]
    t_drop = event_time(any_run, drop_ev) or 30
    t_back = event_time(any_run, back_ev) or 60
    D = any_run["meta"]["duration"]
    full = full_mbit or any_run["meta"]["plan_mbit"][0]
    live = any_run["meta"].get("live")
    metrics = [
        ("Call extra delay p95, full speed (ms)", lambda r: added_p95(r, 15, t_drop), "{:.0f}"),
        ("Call extra delay p95, after drop (ms)", lambda r: added_p95(r, t_drop, t_back), "{:.0f}"),
        ("Call back to normal after drop (s)", lambda r: recovery_s(r, t_drop, t_back), "{:.1f}"),
        ("Call packets >15 ms late, from 2 s after drop (%)", lambda r: late_pct(r, t_drop + 2, t_back), "{:.1f}"),
        ("Call packets lost (%)", lambda r: loss_pct(r, 10, D), "{:.1f}"),
        ("Download, full speed (Mbit/s)", lambda r: mbit(r, 15, t_drop), "{:.1f}"),
        ("Download, after drop (Mbit/s)", lambda r: mbit(r, t_drop + 5, t_back), "{:.1f}"),
        ("Download, after speed returns (Mbit/s)", lambda r: mbit(r, t_back + 10, D - 2), "{:.1f}"),
        (f"Back to {0.9 * full:g} Mbit/s after speed returns (s)", lambda r: full_speed_s(r, t_back, 0.9 * full), "{:.1f}"),
    ] + ([] if live else [   # real-router mode has no speed bursts: no line-speed estimate to grade
        ("Line-speed estimate error, full speed (%)", lambda r: est_err(r, 15, t_drop, full), "{:+.1f}"),
        ("Line-speed estimate error, during drop (%)", lambda r: est_err(r, t_drop + 3, t_back, low_mbit), "{:+.1f}"),
    ]) + [
        ("Controller CPU (% of 1 core)", lambda r: r.get("cpu"), "{:.1f}"),
    ] + list(extra_metrics)
    return table_report(root, runs_by_mode, metrics, "internet speed drop test", any_run, extra_md=list(extra_md) + [
        "'Extra delay' = call delay minus the line's normal delay (lowest 1% of call delays in that run, "
        + ("i.e. the real round trip to 1.1.1.1 at its quietest).\n" if live else
           "about the 20 ms round trip of the emulated line).\n"),
        "'Call back to normal' = seconds until the call's typical delay (median per second) is less than 15 ms "
        "above normal and stays there for 3 s. The next column counts every single late packet.\n",
        "'Download, after speed returns' = average from 10 s after the speed returns until 2 s before the end. "
        f"The line is {full:g} Mbit/s; a router must stay a little below it to keep the queue (and the lag) away.\n"],
        fig=lambda: fig_timeline(runs_by_mode, os.path.join(root, "timeline.png"),
                                 title or "A work call during a big download, when the internet suddenly slows down"))


def watchdog_s(r):
    """Seconds from the controller being killed until the watchdog put the safe limits on."""
    t_kill = event_time(r, "kill-controller")
    wf = os.path.join(r["dir"], "watchdog.jsonl")
    if t_kill is None or not os.path.exists(wf):
        return None
    ev = [json.loads(l) for l in open(wf)]
    fs = [e for e in ev if e["event"] == "failsafe"]
    return fs[0]["t"] - r["meta"]["t0"] - t_kill if fs else None


def report_crash(root, runs_by_mode):
    hdr, rows, md = report_drop(root, runs_by_mode, extra_metrics=[
        ("Watchdog put safe limits on (s after crash)", watchdog_s, "{:.1f}")],
        title="The VeriQoS controller is killed at 20 s; the internet slows down at 30 s")
    rec = []
    for r in runs_by_mode.get("veriqos", [])[:3]:
        wf = os.path.join(r["dir"], "watchdog.jsonl")
        if os.path.exists(wf):
            rec += [json.loads(l)["receipt"] for l in open(wf) if '"failsafe"' in l]
    if rec:
        md.append("\nWatchdog receipts (first runs):\n" + "\n".join(f"- `{x}`" for x in rec))
    return hdr, rows, md


def table_report(root, runs_by_mode, metrics, name, any_run, extra_md=(), fig=None):
    hdr = ["Setting"] + [m[0] for m in metrics]
    rows, csv_rows = [], []
    for mode, runs in runs_by_mode.items():
        row = [STYLE[mode]["label"]]
        for title, fn, fmt in metrics:
            vals = [fn(r) for r in runs]
            if all(v is None for v in vals) and (title.startswith(("Controller CPU", "Line-speed", "Guard", "Auto-",
                                                                   "Watchdog", "Detector"))):
                row.append("-"); continue
            none_word = "never" if title.startswith(("Back to ", "Auto-", "Watchdog")) else "not recovered"
            row.append(agg(vals, fmt, none_word))
            csv_rows.append([STYLE[mode]["label"], title] + csv_cells(vals))
        rows.append(row)
    n = len(next(iter(runs_by_mode.values())))
    md = [f"# Result: {name} ({n} runs per setting)\n", any_run["meta"]["about"] + ".\n",
          "Each cell: median across runs, then [middle 50% of runs]. Full spread (min, max) is in summary.csv.\n"]
    md += list(extra_md)
    md.append("| " + " | ".join(hdr) + " |\n|" + "---|" * len(hdr))
    md += ["| " + " | ".join(r) + " |" for r in rows]
    if any_run["meta"].get("live"):
        md.append(f"\nAll values MEASURED on the real internet. {any_run['meta']['emulation']}.")
    else:
        md.append("\nAll values MEASURED in an emulated lab (Linux netem ISP line). Not a real ISP link.")
    if fig:
        fig()
    return ["Setting", "Metric", "median", "p25", "p75", "min", "max", "runs_with_value"], csv_rows, md


# ------------------------------------------------------------------ scenario: household (busy evening)
TV_RED = "#e34948"     # marks a LATE TV chunk (always labelled, never colour alone)
GAME_ROWS = ["fifo", "cake_low", "cake_autorate", "veriqos"]    # the graph leaves out CAKE fixed 95 (table has it)


def s_idle(series):
    v = [r for t, r in series if r is not None]
    return pct(v, 1) if v else float("nan")


def s_added_p95(series, a, b):
    v = [r for t, r in series if a <= t < b and r is not None]
    return pct(v, 95) - s_idle(series) if v else float("nan")


def s_late_pct(series, a, b):
    idle = s_idle(series)
    v = [r for t, r in series if a <= t < b]
    return 100 * sum(1 for r in v if r is None or r > idle + BAD_MS) / len(v) if v else float("nan")


def s_loss_pct(series, a, b):
    v = [r for t, r in series if a <= t < b]
    return 100 * sum(r is None for r in v) / len(v) if v else float("nan")


def tv_late(run, a, b):
    """Late TV chunks (all 3 TVs together) among chunks due to start between a and b."""
    return sum(c["late"] for tv in run.get("tv", []) for c in tv if a <= c["sched"] < b) if run.get("tv") else None


def tv_speeds(run, a, b):
    """Each TV's average download speed (Mbit/s) while it was fetching chunks that start between a and b."""
    D = run["meta"]["duration"]
    out = []
    for tv in run.get("tv", []):
        v = [c["bytes"] * 8 / 1e6 / max(0.05, (c["done"] if c["done"] is not None else D) - c["req"])
             for c in tv if a <= c["sched"] < b]
        if v:
            out.append(statistics.mean(v))
    return out


def jain(xs):
    """Jain's fairness index: 1.0 = all equal, 1/n = one gets everything."""
    return sum(xs) ** 2 / (len(xs) * sum(x * x for x in xs)) if xs and any(xs) else None


def fig_household(runs_by_mode, path, title):
    fig, (a1, a2, a3) = plt.subplots(3, 1, figsize=(12, 8.6), sharex=True,
                                     gridspec_kw={"height_ratios": [3, 1.15, 1.9]})
    fig.patch.set_facecolor(SURFACE)
    modes = [m for m in GAME_ROWS if m in runs_by_mode] or list(runs_by_mode)
    any_run = next(iter(runs_by_mode.values()))[0]
    D = any_run["meta"]["duration"]
    t_tv = event_time(any_run, "tvs")
    for ax in (a1, a2, a3):
        style_axes(ax); mark_events(ax, any_run, label=(ax is a1))
        if t_tv is not None:
            ax.axvline(t_tv, color=INK2, lw=0.9, ls=":")
    if t_tv is not None:              # raised a little so it does not touch "Download starts"
        a1.text(t_tv, 1.075, "3 TVs start", transform=a1.get_xaxis_transform(), ha="left", va="bottom",
                fontsize=9, color=INK2)
    # strip 1: call (solid) and game (dotted) delay
    for m in modes:
        st = STYLE[m]
        draw_band(a1, band(runs_by_mode[m], lambda r: r["call"], 0.5), st)
        g = band(runs_by_mode[m], lambda r: r.get("game", []), 0.5)
        if g:
            a1.plot([p[0] for p in g], [p[1] for p in g], color=st["color"], lw=1.4, ls=(0, (1, 1.6)), label="_")
    plain_log(a1, [20, 30, 50, 100, 200, 500, 1000])
    a1.set_ylim(bottom=16)
    ref_lines(a1, D - 2)
    a1.set_ylabel("Delay, round trip (ms)\nsolid = work call\ndotted = game", color=INK2, fontsize=9.5)
    # strip 2: late TV chunks, one row per setting
    a2.grid(False)
    for i, m in enumerate(modes):
        runs = runs_by_mode[m]
        n_tv = sum(len(r.get("tv", [])) for r in runs) or 1
        late_at = defaultdict(int)
        for r in runs:
            for tv in r.get("tv", []):
                for c in tv:
                    if c["late"]:
                        late_at[round(c["deadline"], 0)] += 1
        y = len(modes) - 1 - i
        a2.axhline(y, color=GRID, lw=0.8, zorder=0)
        for t, cnt in late_at.items():
            if t < D - 1:
                a2.scatter([t], [y], s=18 + 70 * cnt / n_tv, color=TV_RED, alpha=0.25 + 0.75 * cnt / n_tv,
                           marker="s", lw=0, zorder=3)
        per_run = statistics.median([tv_late(r, 0, D) or 0 for r in runs])
        a2.text(D - 1.3, y, f"{per_run:g} late / run", va="center", ha="right", fontsize=8.5, color=INK,
                bbox=dict(facecolor=SURFACE, edgecolor="none", pad=1.5))
    a2.set_yticks(range(len(modes)))
    a2.set_yticklabels([SHORT[m] for m in reversed(modes)], fontsize=8.5)
    a2.set_ylim(-0.6, len(modes) - 0.4)
    a2.set_ylabel("TV picture\nfreezes\n(late chunks)", color=INK2, fontsize=9.5)
    a2.scatter([], [], s=40, color=TV_RED, marker="s", label="TV chunk arrived late (bigger = more TVs/runs)")
    # strip 3: total internet use vs the real line speed
    for m in modes:
        draw_band(a3, band(runs_by_mode[m], lambda r: r["rate"], 1.0, statistics.mean), STYLE[m], label="_")
    cap = any_run["meta"]["capacity_down_mbit"]
    xs, ys = [], []
    for (ta, ca), (tb, _) in zip(cap, cap[1:] + [(D, None)]):
        xs += [ta, tb]; ys += [ca, ca]
    a3.plot(xs, ys, color=INK, lw=1.0, ls=(0, (4, 3)), label="Real line speed (emulated)")
    a3.set_ylabel("Internet used,\nall devices (Mbit/s)", color=INK2, fontsize=9.5)
    a3.set_xlabel("Time (seconds)", color=INK2, fontsize=10)
    for ax in (a1, a2, a3):
        ax.set_xlim(0, D - 1.5)
    h, l = a1.get_legend_handles_labels()
    for ax in (a2, a3):
        hh, ll = ax.get_legend_handles_labels()
        h += [x for x, y in zip(hh, ll) if not y.startswith("_")]
        l += [y for y in ll if not y.startswith("_")]
    leg = fig.legend(h, l, loc="upper left", ncol=3, frameon=False, fontsize=9.2, bbox_to_anchor=(0.09, 0.945))
    for t in leg.get_texts():
        t.set_color(INK)
    fig.suptitle(title, x=0.09, y=0.99, ha="left", fontsize=13, color=INK, fontweight="bold")
    footnote(fig, len(next(iter(runs_by_mode.values()))),
             "TVs: 3 Mbit/s video in 4 s chunks (our test choice); a chunk is late if not fully arrived when the next "
             "is due. 'CAKE fixed at 95' is in the table only. " + awake_note(runs_by_mode))
    fig.subplots_adjust(left=0.13, right=0.98, top=0.84, bottom=0.10, hspace=0.14)
    fig.savefig(path, dpi=200, facecolor=SURFACE)
    plt.close(fig)


def report_household(root, runs_by_mode):
    any_run = next(iter(runs_by_mode.values()))[0]
    t_drop = event_time(any_run, "wan 20") or 30
    t_back = event_time(any_run, "wan 100") or 60
    t_dl = event_time(any_run, "download") or 10
    D = any_run["meta"]["duration"]

    def pc_mean(r, a, b):
        return series_mean(r.get("pc", []), a, b)

    def pc_min(r, a, b):
        return series_min(r.get("pc", []), a, b)

    metrics = [
        ("Call extra delay p95, full speed (ms)", lambda r: added_p95(r, 15, t_drop), "{:.0f}"),
        ("Call extra delay p95, after drop (ms)", lambda r: added_p95(r, t_drop, t_back), "{:.0f}"),
        ("Call back to normal after drop (s)", lambda r: recovery_s(r, t_drop, t_back), "{:.1f}"),
        ("Call packets >15 ms late, from 2 s after drop (%)", lambda r: late_pct(r, t_drop + 2, t_back), "{:.1f}"),
        ("Game extra delay p95, full speed (ms)", lambda r: s_added_p95(r.get("game", []), 15, t_drop), "{:.0f}"),
        ("Game extra delay p95, after drop (ms)", lambda r: s_added_p95(r.get("game", []), t_drop, t_back), "{:.0f}"),
        ("Game packets >15 ms late, from 2 s after drop (%)",
         lambda r: s_late_pct(r.get("game", []), t_drop + 2, t_back), "{:.1f}"),
        ("Game packets lost (%)", lambda r: s_loss_pct(r.get("game", []), 10, D - 1), "{:.1f}"),
        ("TV late chunks, full speed (3 TVs)", lambda r: tv_late(r, t_dl, t_drop), "{:.0f}"),
        ("TV late chunks, during drop (3 TVs)", lambda r: tv_late(r, t_drop, t_back), "{:.0f}"),
        ("TV late chunks, whole run (3 TVs)", lambda r: tv_late(r, 0, D), "{:.0f}"),
        ("TV fairness during drop (Jain's index, 1.0 = equal)", lambda r: jain(tv_speeds(r, t_drop, t_back)), "{:.2f}"),
        ("Slowest TV speed during drop (Mbit/s, needs 3)",
         lambda r: min(tv_speeds(r, t_drop, t_back) or [float("nan")]), "{:.1f}"),
        ("PC download, full speed (Mbit/s)", lambda r: pc_mean(r, 15, t_drop), "{:.1f}"),
        ("PC download, during drop (Mbit/s)", lambda r: pc_mean(r, t_drop + 5, t_back), "{:.1f}"),
        ("PC download, slowest second during drop (Mbit/s)", lambda r: pc_min(r, t_drop + 5, t_back), "{:.1f}"),
        ("Internet used after speed returns, all devices (Mbit/s)", lambda r: mbit(r, t_back + 10, D - 2), "{:.1f}"),
        ("Back to 90 Mbit/s after speed returns (s)", lambda r: full_speed_s(r, t_back, 90), "{:.1f}"),
        ("Line-speed estimate error, during drop (%)", lambda r: est_err(r, t_drop + 3, t_back, 20), "{:+.1f}"),
        ("Controller CPU (% of 1 core)", lambda r: r.get("cpu"), "{:.1f}"),
    ]
    return table_report(root, runs_by_mode, metrics, "busy evening at home (all case scenarios in one run)", any_run,
                        extra_md=[
        "Devices: work-call laptop, games console, 3 TVs and a download PC, each with its own address.\n",
        "'Extra delay' = delay minus that stream's normal delay (its lowest 1% in the run, about the 20 ms "
        "round trip of the emulated line).\n",
        "TVs: each fetches a 4-second chunk of 3 Mbit/s video every 4 s over one TCP connection (our test choice, "
        "HD-like). A chunk is LATE if it has not fully arrived when the next one is due: with a small buffer the "
        "picture would freeze. Real players keep a bigger buffer, so this is a strict test.\n",
        "'TV fairness' = Jain's index over the 3 TVs' download speeds during the drop (1.0 = perfectly equal).\n",
        "'PC download, slowest second' shows the bulk download is never starved (it must stay above 0).\n"],
        fig=lambda: fig_household(runs_by_mode, os.path.join(root, "household.png"),
                                  "Busy evening at home: work call, online game, 3 TVs and a big download, "
                                  "then the internet slows down"))


# ------------------------------------------------------------------ scenario: rollback
def report_rollback(root, runs_by_mode):
    runs = runs_by_mode["veriqos"]
    md = ["# Result: self-checker (rollback) test\n", runs[0]["meta"]["about"] + ".\n"]
    hdr, rows, took = ["Run", "Receipt"], [], []
    for i, r in enumerate(runs, 1):
        rec = [d for d in r["decisions"] if "receipt" in d and "demo-operator" in d["receipt"]]
        rows.append([str(i), rec[0]["receipt"] if rec else "no receipt found"])
        t_bad = event_time(r, "bad-change")
        rb = [d["t"] - r["meta"]["t0"] for d in r["decisions"] if d["event"] == "rollback"]
        took.append(rb[0] - t_bad if rb and t_bad is not None else None)
    rolled = sum(1 for x in took if x is not None)
    md.append(f"**Undone automatically in {rolled} of {len(runs)} runs; time to undo: "
              f"{agg(took, '{:.1f}', 'not undone')} s** (median [middle 50%]).\n")
    md += [f"- Run {i}: `{rec}`" for i, rec in rows]
    r = runs[0]
    fig, (a1, a2) = plt.subplots(2, 1, figsize=(12, 6.2), sharex=True, gridspec_kw={"height_ratios": [3, 2]})
    fig.patch.set_facecolor(SURFACE)
    D = r["meta"]["duration"]
    t_bad = event_time(r, "bad-change")
    rb = [d["t"] - r["meta"]["t0"] for d in r["decisions"] if d["event"] == "rollback"]
    for ax in (a1, a2):
        style_axes(ax)
        lab = ax is a1
        vline(ax, event_time(r, "download"), "Download starts", lab)
        if t_bad is not None:
            vline(ax, t_bad, "Bad setting pushed", lab, color="#e34948", ls="-", lw=1.2, ha="right")
        if rb:
            vline(ax, rb[0], f"Undone automatically (+{rb[0] - t_bad:.1f} s)", lab, color=STYLE["veriqos"]["color"],
                  ls="--", lw=1.2, ha="left", bold=True)
        ax.set_xlim(0, D - 4)
    draw_band(a1, band(runs, lambda x: x["call"], 0.5), STYLE["veriqos"], label="Call delay (median of runs)")
    plain_log(a1, [20, 30, 50, 100, 200])
    ref_lines(a1, D - 4.5)
    a1.set_ylabel("Call delay, round trip (ms)", color=INK2)
    if r.get("shaper"):
        a2.plot(*zip(*r["shaper"]), color=STYLE["veriqos"]["color"], lw=2.0, label="VeriQoS speed limit (run 1)")
    a2.axhline(r["meta"]["plan_mbit"][0], color=INK, lw=1, ls=(0, (4, 3)), label="Real line speed (emulated)")
    a2.set_ylabel("Speed limit (Mbit/s)", color=INK2); a2.set_xlabel("Time (seconds)", color=INK2)
    a2.legend(loc="lower right", frameon=False, fontsize=9)
    fig.suptitle("VeriQoS checks every change and undoes the ones that hurt the call", x=0.06, ha="left",
                 fontsize=13, color=INK, fontweight="bold")
    footnote(fig, len(runs), f"Event lines show run 1; undone in {rolled}/{len(runs)} runs. " + awake_note(runs_by_mode))
    fig.tight_layout(rect=(0, 0.03, 1, 0.95))
    fig.savefig(os.path.join(root, "rollback.png"), dpi=200, facecolor=SURFACE)
    plt.close(fig)
    return hdr, rows, md


# ------------------------------------------------------------------ scenario: intent ("prioritise my call")
def intent_metrics():
    return [
        ("Video-call packet delay p95 (ms)", lambda r: video_p95(r), "{:.0f}"),
        ("Video-call packets lost (%)", video_loss, "{:.1f}"),
        ("Voice-like probe extra delay p95 (ms)", lambda r: added_p95(r, 15, r["meta"]["duration"]), "{:.0f}"),
        ("PC bulk download, average (Mbit/s)", lambda r: series_mean(r.get("pc", []), 15, r["meta"]["duration"] - 3), "{:.1f}"),
        ("PC bulk download, worst second (Mbit/s)", lambda r: series_min(r.get("pc", []), 15, r["meta"]["duration"] - 3), "{:.1f}"),
        ("Laptop file sync, average (Mbit/s)", lambda r: series_mean(r.get("sync", []), 15, r["meta"]["duration"] - 3), "{:.1f}"),
        ("Auto-protect: call protected after (s from call start)", auto_protect_s, "{:.1f}"),
        ("Auto-protect: wrong flows protected (count)", auto_wrong, "{:.0f}"),
    ]


def auto_commits(r):
    return [d for d in r["decisions"] if d["event"] == "commit" and d.get("detail", "").startswith("auto-protect")]


def video_home_ports(r):
    """Ground truth for grading only: the video call is the flow to the test server's port 9100."""
    ports = set()
    ff = os.path.join(r["dir"], "flows.jsonl")
    if os.path.exists(ff):
        for line in open(ff):
            for f in json.loads(line)["flows"]:
                if f["proto"] == "udp" and f["flow"].endswith(":9100"):
                    ports.add(f["home_port"])
    return ports


def auto_protect_s(r):
    """Seconds from the start of the video call until the detector's protection of THAT flow was KEPT by the
    self-checker (applied + 5 s check). None if it never happened or the run had no auto-protect."""
    if not r["meta"]["mode"].endswith("_auto"):
        return None
    t_call = r["meta"].get("params", {}).get("video_at") or 0
    for d in auto_commits(r):
        if any(f"10.0.1.10 udp:{p}" in d["detail"] for p in video_home_ports(r)):
            return d["t"] - r["meta"]["t0"] - t_call
    return None


def auto_wrong(r):
    """Flows protected automatically that were NOT the call (e.g. a download). Ground truth: the call laptop's
    UDP is the only real-time flow in this test."""
    if not r["meta"]["mode"].endswith("_auto"):
        return None
    wrong = 0
    for d in auto_commits(r):
        for part in d["detail"][len("auto-protect "):].split(", "):
            if " udp:" not in part or not part.startswith(("10.0.1.10 ", "fd00:1::10 ")):
                wrong += 1
    return wrong


def fig_intent(runs_by_mode, path, title, top_label, top_getter, top_log=True, floor=None,
               labels=None, guard=None, note=None, top_headroom=None):
    fig, (a1, a2) = plt.subplots(2, 1, figsize=(12, 7), sharex=True, gridspec_kw={"height_ratios": [3, 2]})
    fig.patch.set_facecolor(SURFACE)
    any_run = next(iter(runs_by_mode.values()))[0]
    D = any_run["meta"]["duration"]
    for ax in (a1, a2):
        style_axes(ax); mark_events(ax, any_run, label=(ax is a1))
        ax.set_xlim(0, D - 1.5)
    for m, runs in runs_by_mode.items():
        st = STYLE[m]
        draw_band(a1, band(runs, top_getter, 0.5, lambda v: pct(v, 95) if top_log else statistics.mean(v)), st,
                  label=(labels or {}).get(m))
        draw_band(a2, band(runs, lambda r: r.get("pc", []), 1.0, statistics.mean), st, label="_")
    if top_log:
        plain_log(a1, [10, 20, 30, 50, 100, 200, 500, 1000])
    a1.set_ylabel(top_label, color=INK2)
    if guard is not None:
        for ax in (a1, a2):
            vline(ax, guard[0], guard[1], ax is a1, color="#e34948", ls="--", ha="left")
    if note:
        a1.text(0.30, 0.96, note, transform=a1.transAxes, ha="left", va="top", fontsize=10, color=INK,
                bbox=dict(boxstyle="round,pad=0.45", fc="white", ec=GRID))
    if top_headroom and not top_log:
        lo, hi = a1.get_ylim()
        a1.set_ylim(lo, hi + (hi - lo) * top_headroom)
    if floor is not None:
        a2.axhline(floor, color="#e34948", lw=1.1, ls=(0, (4, 2)))
        a2.text(D - 2, floor * 1.04, f"Guaranteed minimum for everyone else: {floor:g} Mbit/s", ha="right",
                va="bottom", fontsize=8.5, color="#e34948")
    a2.set_ylabel("PC bulk download\n(Mbit/s, per second)", color=INK2)
    a2.set_xlabel("Time (seconds)", color=INK2)
    a2.set_ylim(bottom=0)
    a1.legend(frameon=False, fontsize=9, loc="upper right")
    fig.suptitle(title, x=0.06, ha="left", fontsize=13, color=INK, fontweight="bold")
    footnote(fig, len(next(iter(runs_by_mode.values()))), awake_note(runs_by_mode))
    fig.tight_layout(rect=(0, 0.03, 1, 0.95))
    fig.savefig(path, dpi=200, facecolor=SURFACE)
    plt.close(fig)


def guard_times(runs):
    """Run-time (s) at which the intent guard switched the priority off, per run that had one."""
    out = []
    for r in runs:
        rec = [d for d in r["decisions"] if d["event"] == "rollback" and "prioritise" in d.get("receipt", "")]
        if rec:
            out.append(rec[0]["t"] - r["meta"]["t0"])
    return out


def guard_mark(runs, t_ref):
    t = guard_times(runs)
    if not t:
        return None
    m = statistics.median(t)
    return m, f"Guard switches the priority off (median {m - t_ref:.1f} s after start)"


def report_intent(root, runs_by_mode):
    any_run = next(iter(runs_by_mode.values()))[0]
    n = len(next(iter(runs_by_mode.values())))
    def med_loss(m):
        v = [x for x in (video_loss(r) for r in runs_by_mode.get(m, [])) if x is not None]
        return statistics.median(v) if v else float("nan")
    note = (f"Video-call packets lost (median of {n} runs)\n"
            f"   without priority:  {med_loss('veriqos'):.1f}%\n"
            f"   with 'prioritise my call':  {med_loss('veriqos_intent'):.1f}%\n"
            + (f"   found by VeriQoS itself (no button):  {med_loss('veriqos_auto'):.1f}%\n"
               if "veriqos_auto" in runs_by_mode else "")
            + "The user switched the priority on before the call started.")
    return table_report(root, runs_by_mode, intent_metrics(), "'prioritise my call' test", any_run, extra_md=[
        "The bulk download must keep running (no starvation): see the PC columns.\n"],
        fig=lambda: fig_intent(runs_by_mode, os.path.join(root, "intent.png"),
                               "Video call on a laptop that is also syncing files, while another PC downloads (20 Mbit/s line)",
                               "Video-call packet delay (ms)\nworst 5% per 0.5 s", lambda r: r.get("video", []),
                               note=note))


# ------------------------------------------------------------------ scenario: greedy (bulk minimum)
GREEDY_FLOOR_SHARE = 0.25   # design promise: non-priority traffic keeps >= 25% of the line (see summary text)


def report_greedy(root, runs_by_mode):
    any_run = next(iter(runs_by_mode.values()))[0]
    D = any_run["meta"]["duration"]
    floor = GREEDY_FLOOR_SHARE * any_run["meta"]["plan_mbit"][0]

    def guard_off(r):
        rec = [d for d in r["decisions"] if d["event"] == "rollback" and "prioritise" in d.get("receipt", "")]
        t_dl = event_time(r, "download") or 10
        return rec[0]["t"] - r["meta"]["t0"] - t_dl if rec else None
    metrics = [
        ("Greedy 'priority' stream delivered (Mbit/s)", lambda r: series_mean(r.get("video_rate", []), 12, D - 3), "{:.1f}"),
        ("PC bulk download, average (Mbit/s)", lambda r: series_mean(r.get("pc", []), 12, D - 3), "{:.1f}"),
        ("PC bulk download, worst second (Mbit/s)", lambda r: series_min(r.get("pc", []), 12, D - 3), "{:.1f}"),
        ("Guard switched the priority off after (s from traffic start)", guard_off, "{:.1f}"),
    ]
    return table_report(root, runs_by_mode, metrics, "bulk minimum test (misbehaving prioritised device)", any_run,
                        extra_md=["LIMITATION TEST: a non-responsive flood ARRIVING from the internet fills the ISP line "
                                  "before it reaches the home router, so no home router can guarantee the other traffic "
                                  "a share here (only ISP-side shaping can). VeriQoS must at least not make it worse: "
                                  "it detects that its cuts do not help and stops cutting (see receipts).\n"],
                        fig=lambda: fig_intent(runs_by_mode, os.path.join(root, "download_flood_limit.png"),
                                               "Limitation: a flood arriving from the internet cannot be stopped at the home router",
                                               "Greedy 'priority' stream\ndelivered (Mbit/s)", lambda r: r.get("video_rate", []),
                                               top_log=False, floor=None,
                                               labels={"veriqos": "VeriQoS, no priority",
                                                       "veriqos_intent": "VeriQoS + priority given to the greedy stream"},
                                               guard=guard_mark(runs_by_mode.get("veriqos_intent", []),
                                                                event_time(any_run, "download") or 10),
                                               top_headroom=0.45))


def report_greedy_up(root, runs_by_mode):
    any_run = next(iter(runs_by_mode.values()))[0]
    D = any_run["meta"]["duration"]
    floor = GREEDY_UP_FLOOR_SHARE * any_run["meta"]["plan_mbit"][1]

    def guard_off(r):
        rec = [d for d in r["decisions"] if d["event"] == "rollback" and "prioritise" in d.get("receipt", "")]
        t0 = event_time(r, "upload_bulk") or 10
        return rec[0]["t"] - r["meta"]["t0"] - t0 if rec else None
    metrics = [
        ("Greedy 'priority' upload, sent (Mbit/s)", lambda r: series_mean(r.get("greedy", []), 12, D - 3), "{:.1f}"),
        ("PC file upload, average (Mbit/s)", lambda r: series_mean(r.get("pc", []), 12, D - 3), "{:.1f}"),
        ("PC file upload, worst second (Mbit/s)", lambda r: series_min(r.get("pc", []), 12, D - 3), "{:.1f}"),
        ("Guard switched the priority off after (s from traffic start)", guard_off, "{:.1f}"),
    ]
    def fig():
        f, ax = plt.subplots(figsize=(12, 4.6))
        f.patch.set_facecolor(SURFACE); style_axes(ax)
        names = {"veriqos": "VeriQoS, no priority", "veriqos_intent": "VeriQoS + priority given to the greedy laptop"}
        for m, runs in runs_by_mode.items():
            draw_band(ax, band(runs, lambda r: r.get("pc", []), 1.0, statistics.mean), STYLE[m], label=names.get(m))
        t_up = event_time(any_run, "upload_bulk")
        vline(ax, t_up, "PC upload + greedy laptop upload start", True, ha="right")
        g = guard_mark(runs_by_mode.get("veriqos_intent", []), t_up or 10)
        if g:
            vline(ax, g[0], g[1], True, color="#e34948", ls="--", ha="left")
        ax.axhline(floor, color="#e34948", lw=1.1, ls=(0, (4, 2)))
        ax.text(0.5, floor * 1.04, f"PC's fair share = half the upload\n= {floor:g} Mbit/s (2 devices)", ha="left",
                va="bottom", fontsize=8.5, color="#e34948")
        ax.set_xlim(0, D - 1.5); ax.set_ylim(0, 17)
        ax.set_ylabel("PC file upload (Mbit/s, per second)", color=INK2); ax.set_xlabel("Time (seconds)", color=INK2)
        ax.legend(frameon=False, fontsize=9, loc="upper right")
        f.suptitle("Bulk minimum: a prioritised device floods the 20 Mbit/s upload - what does the PC keep?",
                   x=0.06, ha="left", fontsize=13, color=INK, fontweight="bold")
        footnote(f, len(next(iter(runs_by_mode.values()))))
        f.tight_layout(rect=(0, 0.04, 1, 0.93))
        f.savefig(os.path.join(root, "bulk_minimum.png"), dpi=200, facecolor=SURFACE)
        plt.close(f)
    return table_report(root, runs_by_mode, metrics, "bulk minimum test (upload, misbehaving prioritised device)",
                        any_run, extra_md=[f"Reference: the PC's fair share is half the upload = {floor:g} Mbit/s (two devices). "
                                           "The table reports what the PC actually kept: its average and its single worst second. "
                                           "No pass/fail threshold was tuned to the data.\n"], fig=fig)


GREEDY_UP_FLOOR_SHARE = 0.50   # fair share reference line (2 devices), not a tuned pass mark


# ------------------------------------------------------------------ scenario: guard
def report_guard(root, runs_by_mode):
    runs = runs_by_mode["veriqos_intent_bad"]
    md = ["# Result: intent guard test\n", runs[0]["meta"]["about"] + ".\n"]
    hdr, rows, done = ["Run", "Receipt"], [], 0
    for i, r in enumerate(runs, 1):
        t_traffic = r["meta"]["t0"] + (event_time(r, "download") or 10)
        rec = [d for d in r["decisions"] if d["event"] == "rollback" and "prioritise" in d.get("receipt", "")]
        if rec:
            done += 1
            dt = rec[0]["t"] - t_traffic
            when = (f"{dt:.1f} s after the traffic started" if dt >= 0 else
                    f"undone by the 5 s self-check {-dt:.1f} s BEFORE the call traffic started, so it never reached the call")
            txt = f"{rec[0]['receipt']} ({when})"
        else:
            txt = "NOT switched off"
        rows.append([str(i), txt])
    md.append(f"**The wrong priority was removed automatically in {done} of {len(runs)} runs.**\n")
    md += [f"- Run {i}: `{t}`" for i, t in rows]
    return hdr, rows, md


# ------------------------------------------------------------------ scenario: idle
def report_idle(root, runs_by_mode):
    any_run = next(iter(runs_by_mode.values()))[0]
    metrics = [("Idle call delay, median (ms)", lambda r: statistics.median([x for t, x in r["call"] if x and t >= 1]), "{:.1f}"),
               ("Idle call delay, worst 5% (ms)", lambda r: pct([x for t, x in r["call"] if x and t >= 1], 95), "{:.1f}")]
    awake = any_run["meta"].get("keep_awake", True)
    return table_report(root, runs_by_mode, metrics, "idle line check" + (" (VM CPUs kept busy at lowest priority)" if awake else " (normal VM)"),
                        any_run, extra_md=["The emulated line adds 20 ms round trip; anything above that on an idle "
                                           "line is the VM's timers waking up late, not the network.\n"])


# ------------------------------------------------------------------ scenario: classifier accuracy
def report_classify(root, runs_by_mode):
    import classifier as C
    runs = runs_by_mode["veriqos"]
    per_run = []
    for r in runs:
        pf = os.path.join(r["dir"], "packets.csv")
        if not os.path.exists(pf):
            continue
        truth = {int(k): v for k, v in r["meta"]["truth_ports"].items()}
        wins = [w for w in C.flow_windows(pf) if w["remote_port"] in truth]
        for w in wins:
            w["truth"] = truth[w["remote_port"]]
        per_run.append((r, wins))
    labels = C.CLASSES + ["unknown"]

    def conf_matrix(pairs):
        m = {t: {p: 0 for p in labels} for t in C.CLASSES}
        for t, p in pairs:
            m[t][p] += 1
        return m

    def scores(pairs):
        if not pairs:
            return {}
        acc = sum(t == p for t, p in pairs) / len(pairs)
        rec = {c: (sum(1 for t, p in pairs if t == c and p == c) / max(1, sum(1 for t, _ in pairs if t == c)))
               for c in C.CLASSES}
        prec = {c: (sum(1 for t, p in pairs if t == c and p == c) / max(1, sum(1 for _, p in pairs if p == c)))
                for c in C.CLASSES}
        f1 = {c: (2 * prec[c] * rec[c] / (prec[c] + rec[c]) if prec[c] + rec[c] else 0) for c in C.CLASSES}
        unk = sum(1 for _, p in pairs if p == "unknown") / len(pairs)
        return {"acc": acc, "rec": rec, "prec": prec, "macro_f1": statistics.mean(f1.values()), "unknown": unk}
    rules_pairs, knn_pairs, conf_ok, run_acc_rules, run_acc_knn = [], [], [], [], []
    for i, (r, wins) in enumerate(per_run):
        train = [w for j, (_, ws) in enumerate(per_run) if j != i for w in ws]
        knn = C.KNN(5).fit([C.vec(w) for w in train], [w["truth"] for w in train]) if train else None
        rp, kp = [], []
        for w in wins:
            lab, conf, _ = C.rules_classify(w)
            rp.append((w["truth"], lab)); conf_ok.append((conf, w["truth"] == lab))
            if knn:
                kp.append((w["truth"], knn.predict(C.vec(w))[0]))
        rules_pairs += rp; knn_pairs += kp
        if rp:
            run_acc_rules.append(100 * sum(t == p for t, p in rp) / len(rp))
        if kp:
            run_acc_knn.append(100 * sum(t == p for t, p in kp) / len(kp))
    R, K = scores(rules_pairs), scores(knn_pairs)
    hi = [ok for c, ok in conf_ok if c >= 0.75]
    cpu = []
    for r, _ in per_run:
        f = os.path.join(r["dir"], "packets_cpu.txt")
        if os.path.exists(f):
            cpu.append(float(open(f).read()))
    md = ["# Result: traffic classifier accuracy\n", runs[0]["meta"]["about"] + ".\n",
          "Metadata only: packet sizes, timing, direction and protocol. No payload is read; ports are used only to "
          "keep flows apart and to grade the answer, never as a feature. Each 2-second slice of each flow is one test case.\n",
          f"- Test cases: **{len(rules_pairs)}** flow-windows from {len(per_run)} runs with randomised settings.",
          f"- **Rules (deterministic, explainable): accuracy {100 * R.get('acc', 0):.1f}%** "
          f"(per run: {agg(run_acc_rules, '{:.1f}')} %), macro-F1 {R.get('macro_f1', 0):.2f}, "
          f"'unknown' (low confidence) {100 * R.get('unknown', 0):.1f}%.",
          f"- **Learned model (5-nearest-neighbours, trained on the other runs): accuracy {100 * K.get('acc', 0):.1f}%** "
          f"(per run: {agg(run_acc_knn, '{:.1f}')} %), macro-F1 {K.get('macro_f1', 0):.2f}.",
          f"- When the rules are confident (confidence >= 0.75, {len(hi)} cases): correct {100 * sum(hi) / max(1, len(hi)):.1f}%.",
          f"- Capture cost: {agg(cpu, '{:.1f}')} % of one CPU core (Python, header-only capture).\n",
          "Per class (rules): " + ", ".join(f"{c} recall {100 * R['rec'][c]:.0f}% / precision {100 * R['prec'][c]:.0f}%"
                                            for c in C.CLASSES) + ".\n" if R else "",
          "Per class (learned): " + ", ".join(f"{c} recall {100 * K['rec'][c]:.0f}% / precision {100 * K['prec'][c]:.0f}%"
                                              for c in C.CLASSES) + ".\n" if K else "",
          "Honest limits: traffic comes from our own generators (randomised, but simpler than real apps). "
          "Real Zoom/Teams, games and QUIC downloads must be tested before any accuracy claim about real homes."]
    # figure: two confusion matrices
    fig, axes = plt.subplots(1, 2, figsize=(12, 4.6))
    fig.patch.set_facecolor(SURFACE)
    for ax, (name, pairs, sc) in zip(axes, [("Rules (deterministic)", rules_pairs, R), ("Learned model (5-NN)", knn_pairs, K)]):
        m = conf_matrix(pairs)
        data = [[m[t][p] for p in labels] for t in C.CLASSES]
        rowsum = [max(1, sum(r)) for r in data]
        frac = [[v / s for v in r] for r, s in zip(data, rowsum)]
        ax.imshow(frac, cmap="Blues", vmin=0, vmax=1)
        for i, row in enumerate(data):
            for j, v in enumerate(row):
                ax.text(j, i, f"{v}\n{100 * frac[i][j]:.0f}%", ha="center", va="center", fontsize=9,
                        color="white" if frac[i][j] > 0.6 else INK)
        ax.set_xticks(range(len(labels))); ax.set_xticklabels(["interactive", "video call", "bulk", "unknown"], fontsize=9)
        ax.set_yticks(range(len(C.CLASSES))); ax.set_yticklabels(["interactive", "video call", "bulk"], fontsize=9)
        ax.set_xlabel("Classifier said", color=INK2); ax.set_ylabel("Traffic really was", color=INK2)
        ax.set_title(f"{name}: {100 * sc.get('acc', 0):.1f}% correct", fontsize=11, color=INK)
    fig.suptitle("Traffic classifier, metadata only (no payload): what it said vs what the traffic really was",
                 x=0.03, ha="left", fontsize=12.5, color=INK, fontweight="bold")
    fig.text(0.03, 0.01, f"{len(rules_pairs)} two-second flow slices from {len(per_run)} randomised runs "
             "(voice, game-like, video call, TCP bulk, rate-capped TCP bulk, UDP bulk). Generated traffic, not real apps.",
             fontsize=8, color=INK2)
    fig.tight_layout(rect=(0, 0.04, 1, 0.93))
    fig.savefig(os.path.join(root, "classifier.png"), dpi=200, facecolor=SURFACE)
    plt.close(fig)
    hdr = ["Model", "Accuracy %", "Macro-F1", "Unknown %"]
    rows = [["rules", f"{100 * R.get('acc', 0):.1f}", f"{R.get('macro_f1', 0):.3f}", f"{100 * R.get('unknown', 0):.1f}"],
            ["knn5", f"{100 * K.get('acc', 0):.1f}", f"{K.get('macro_f1', 0):.3f}", "0"]]
    return hdr, rows, md


PAUSE_S = 1.0   # the call probe sends every 20-30 ms; a longer gap means the whole VM was paused


def send_gap(run):
    t = [x for x, _ in run["call"]]
    return max((b - a for a, b in zip(t, t[1:])), default=0.0)


def main():
    root = sys.argv[1].rstrip("/")
    runs_by_mode, paused, failed = {}, [], []
    for m in STYLE:
        dirs = sorted(glob.glob(os.path.join(root, m, "run*")), key=lambda p: int(p.rsplit("run", 1)[1]))
        dirs = [d for d in dirs if os.path.exists(os.path.join(d, "meta.json"))]
        for d in list(dirs):                 # live runs that failed (no internet, HTTP errors, line not set): kept, not used
            why = json.load(open(os.path.join(d, "meta.json"))).get("failed")
            if why:
                failed.append((m, os.path.basename(d), why)); dirs.remove(d)
        runs = [load_run(d) for d in dirs]
        ok = [r for r in runs if send_gap(r) <= PAUSE_S]
        paused += [(m, os.path.basename(r["dir"]), send_gap(r)) for r in runs if send_gap(r) > PAUSE_S]
        if ok:
            runs_by_mode[m] = ok
    if not runs_by_mode:
        sys.exit("no finished runs found in " + root)
    sc = next(iter(runs_by_mode.values()))[0]["meta"]["scenario"]
    hdr, rows, md = {"drop": report_drop, "call_dl": report_call_dl, "rollback": report_rollback, "intent": report_intent,
                     "guard": report_guard, "greedy": report_greedy, "idle": report_idle,
                     "classify": report_classify, "greedy_up": report_greedy_up,
                     "household": report_household, "detect": report_intent, "detect_late": report_intent, "crash": report_crash,
                     "drop6": report_drop, "h2h": report_household, "realmode": report_drop,
                     "live_drop": report_live, "live_real": report_live}[sc](root, runs_by_mode)
    if failed:
        md.append("\nFAILED runs, left out (raw data kept in their folders): " +
                  "; ".join(f"{STYLE[m]['label']} {r}: {w}" for m, r, w in failed))
    if paused:   # be open about every run that was left out
        md.append("\nLeft out (the virtual machine itself paused, so nothing in that run was measured): " +
                  ", ".join(f"{STYLE[m]['label']} {r} ({g:.1f} s pause)" for m, r, g in paused) +
                  ". These pauses stop every program in the VM at once (including the test probes), "
                  "so they say nothing about the router setting.")
    with open(os.path.join(root, "summary.csv"), "w", newline="") as f:
        w = csv.writer(f); w.writerow(hdr); w.writerows(rows)
    with open(os.path.join(root, "summary.md"), "w") as f:
        f.write("\n".join(x for x in md if x) + "\n")
    print("\n".join(x for x in md if x))
    owner = os.environ.get("SUDO_UID"), os.environ.get("SUDO_GID")
    if all(owner):                       # give files back to the normal user
        for dp, dn, fn in os.walk(root):
            for x in dn + fn:
                os.chown(os.path.join(dp, x), int(owner[0]), int(owner[1]))


if __name__ == "__main__":
    main()
