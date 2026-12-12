"""Weekly trend report: is the frowning habit improving, and what brings it on?

Reads the per-minute logs in mood/ (all on this PC) and draws one page:
headline numbers vs the week before, frowning by day, by app, by hour of day, and
desk time per day. Saved to mood/report-<end date>.png.

    python report.py              # the last 7 days, ending today
    python report.py 2026-12-13   # the 7 days ending on that date
"""
import csv
import sys
from collections import defaultdict
from datetime import date, datetime, timedelta

import expressions

# dark chart surface + inks (dataviz reference palette, dark column)
SURFACE, PLANE = "#191919", "#0b0b0b"
INK, INK2, GRID, AXIS = "#efefef", "#9c9c9c", "#303030", "#474747"
BLUE, AQUA = "#338ced", "#00a888"          # frowning / desk time (validated pair)
GOOD, BAD = "#53c556", "#eb6263"


def _load_day(day: date):
    """-> (minutes at desk [datetime], rows [(datetime, frown|None, mouth|None, app)], happy share)"""
    d = day.isoformat()
    desk, happy = [], []
    try:
        with open(expressions.MOOD / f"{d}.csv", newline="") as f:
            for r in csv.DictReader(f):
                desk.append(datetime.strptime(f"{d} {r['time']}", "%Y-%m-%d %H:%M"))
                happy.append(float(r["happy"]))
    except FileNotFoundError:
        pass
    rows = []
    try:
        with open(expressions.MOOD / f"{d}-frown.csv", newline="") as f:
            for r in csv.DictReader(f):
                t = datetime.strptime(f"{d} {r['time']}", "%Y-%m-%d %H:%M")
                fr = float(r["frown"]) if r.get("frown") else None
                mo = float(r["mouth"]) if r.get("mouth") else None
                rows.append((t, fr, mo, r.get("app") or ""))
    except FileNotFoundError:
        pass
    if not desk:
        desk = [t for t, *_ in rows]
    return sorted(desk), rows, (sum(happy) / len(happy) if happy else None)


def _longest_stretch(minutes, gap=3):
    """Longest run of desk minutes with no break longer than `gap` minutes."""
    best = cur = 0
    prev = None
    for t in minutes:
        cur = cur + (t - prev).seconds // 60 if prev and (t - prev) <= timedelta(minutes=gap) else 1
        best, prev = max(best, cur), t
    return best


def _mean(xs):
    xs = [x for x in xs if x is not None]
    return sum(xs) / len(xs) if xs else None


def summarise(end: date, days: int = 7):
    """Numbers for the `days` ending at `end`, per day and pooled."""
    out = {"days": [], "by_app": {}, "by_hour": {}}
    app_fr, hour_fr, all_fr, all_mo, happy = defaultdict(list), defaultdict(list), [], [], []
    for i in range(days - 1, -1, -1):
        day = end - timedelta(days=i)
        desk, rows, hp = _load_day(day)
        fr = [r[1] for r in rows if r[1] is not None]
        out["days"].append({"day": day, "desk_min": len(desk), "frown": _mean(fr),
                            "longest": _longest_stretch(desk)})
        all_fr += fr
        all_mo += [r[2] for r in rows if r[2] is not None]
        if hp is not None:
            happy.append(hp)
        for t, f, _m, app in rows:
            if f is None:
                continue
            hour_fr[t.hour].append(f)
            if app:
                app_fr[app].append(f)
    out["frown"], out["mouth"], out["happy"] = _mean(all_fr), _mean(all_mo), _mean(happy)
    out["frown_min"] = len(all_fr)
    active = [d for d in out["days"] if d["desk_min"]]
    out["desk_avg"] = sum(d["desk_min"] for d in active) / len(active) if active else None
    out["longest"] = max((d["longest"] for d in out["days"]), default=0)
    out["by_app"] = {a: (_mean(v), len(v)) for a, v in app_fr.items()}
    out["by_hour"] = {h: (_mean(v), len(v)) for h, v in hour_fr.items()}
    return out


def _hm(minutes):
    minutes = int(round(minutes))
    return f"{minutes // 60}h {minutes % 60:02d}m" if minutes >= 60 else f"{minutes} min"


def _hour_label(h):
    return f"{h % 12 or 12}{'am' if h < 12 else 'pm'}"


def build(end: date = None, days: int = 7):
    """Draw the report; returns the PNG path, or None if there's no data in the period."""
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    end = end or date.today()
    cur = summarise(end, days)
    prev = summarise(end - timedelta(days=days), days)
    if not any(d["desk_min"] for d in cur["days"]):
        return None

    plt.rcParams.update({"font.family": ["Segoe UI", "DejaVu Sans"], "font.size": 10,
                         "text.color": INK, "axes.labelcolor": INK2,
                         "xtick.color": INK2, "ytick.color": INK2})
    fig = plt.figure(figsize=(12, 9), facecolor=PLANE)
    tiles = fig.add_gridspec(1, 4, wspace=0.07, left=0.06, right=0.965, top=0.845, bottom=0.715)
    gs = fig.add_gridspec(2, 4, hspace=0.5, wspace=0.6,
                          left=0.06, right=0.965, top=0.635, bottom=0.07)
    start = end - timedelta(days=days - 1)
    fig.text(0.06, 0.95, "Your week at the desk", fontsize=20, fontweight="bold", color=INK)
    fig.text(0.06, 0.915, f"{start:%a %b %d} - {end:%a %b %d, %Y}   ·   compared with the 7 days before"
             f"   ·   measured only while you're at the desk and your face is in view",
             fontsize=10, color=INK2)

    # ── headline tiles ──
    def tile(col, label, value, delta=None, good=None, note=None):
        ax = fig.add_subplot(tiles[0, col])
        ax.set_facecolor(SURFACE)
        ax.set_xticks([]), ax.set_yticks([])
        for sp in ax.spines.values():
            sp.set_color(GRID)
        ax.text(0.07, 0.80, label, transform=ax.transAxes, color=INK2, fontsize=10, va="center")
        ax.text(0.07, 0.47, value, transform=ax.transAxes, color=INK, fontsize=24,
                fontweight="bold", va="center")
        if delta:
            ax.text(0.07, 0.15, delta, transform=ax.transAxes, fontsize=9.5, va="center",
                    color=INK2 if good is None else (GOOD if good else BAD))
        elif note:
            ax.text(0.07, 0.15, note, transform=ax.transAxes, fontsize=9.5, va="center", color=INK2)

    def pct_delta(now, before, lower_is_better=True):
        if now is None or before is None:
            return "no earlier week to compare", None
        d = (now - before) * 100
        if abs(d) < 0.5:
            return "same as the week before", None
        arrow = "▼" if d < 0 else "▲"
        better = (d < 0) == lower_is_better
        return f"{arrow} {abs(d):.0f} pts vs week before ({'better' if better else 'worse'})", better

    f = cur["frown"]
    d, g = pct_delta(f, prev["frown"])
    tile(0, "Frowning", f"{f * 100:.0f}%" if f is not None else "-", d, g)
    tile(1, "At the desk, per day", _hm(cur["desk_avg"]) if cur["desk_avg"] else "-",
         note=f"week before: {_hm(prev['desk_avg'])}" if prev["desk_avg"] else "no earlier week to compare")
    tile(2, "Longest sit without a break", _hm(cur["longest"]) if cur["longest"] else "-",
         note=f"week before: {_hm(prev['longest'])}" if prev["longest"] else "aim for under 1 hour")
    m = cur["mouth"]
    d, g = pct_delta(m, prev["mouth"])
    tile(3, "Mouth open", f"{m * 100:.0f}%" if m is not None else "-",
         d if m is not None else None, g, note="calibrate mouth to track this")

    def style(ax, title):
        ax.set_facecolor(SURFACE)
        ax.set_title(title, loc="left", fontsize=11.5, fontweight="bold", color=INK, pad=10)
        for sp in ("top", "right", "left"):
            ax.spines[sp].set_visible(False)
        ax.spines["bottom"].set_color(AXIS)
        ax.tick_params(length=0)

    def empty(ax, msg):
        ax.set_xticks([]), ax.set_yticks([])
        ax.text(0.5, 0.5, msg, transform=ax.transAxes, ha="center", va="center", color=INK2)

    # ── frowning by day ──
    ax = fig.add_subplot(gs[0, 0:2])
    style(ax, "Frowning, day by day (share of desk time)")
    xs = list(range(days))
    vals = [d["frown"] for d in cur["days"]]
    if any(v is not None for v in vals):
        ax.bar(xs, [(v or 0) * 100 for v in vals], width=0.5, color=BLUE)
        for x, v in zip(xs, vals):
            if v is not None:
                ax.text(x, v * 100 + 1.5, f"{v * 100:.0f}%", ha="center", va="bottom", color=INK, fontsize=9)
        top = max((v or 0) for v in vals) * 100
        if prev["frown"] is not None:
            ax.axhline(prev["frown"] * 100, color=INK2, lw=1, ls=(0, (4, 3)))
            ax.text(days - 0.55, prev["frown"] * 100 + 1.2, f"week before: {prev['frown'] * 100:.0f}%",
                    ha="right", va="bottom", color=INK2, fontsize=9)
            top = max(top, prev["frown"] * 100)
        ax.set_ylim(0, max(20, top * 1.25))
        ax.set_xticks(xs, [f"{d['day']:%a}\n{d['day']:%d}" for d in cur["days"]])
        ax.yaxis.grid(True, color=GRID, lw=0.8)
        ax.set_axisbelow(True)
        ax.yaxis.set_major_formatter(lambda v, _p: f"{v:.0f}%")
    else:
        empty(ax, "No frown data yet - calibrate frown in the window")

    # ── frowning by app ──
    ax = fig.add_subplot(gs[0, 2:4])
    style(ax, "What you're doing when you frown (by app in front)")
    need = 10 if cur["frown_min"] >= 120 else 3
    apps = sorted(((a, v, n) for a, (v, n) in cur["by_app"].items() if n >= need),
                  key=lambda t: -t[2])[:7]
    apps.sort(key=lambda t: t[1])                          # barh draws bottom-up: worst on top
    if apps:
        ys = list(range(len(apps)))
        ax.barh(ys, [v * 100 for _a, v, _n in apps], height=0.5, color=BLUE)
        for y, (a, v, n) in zip(ys, apps):
            ax.text(v * 100 + 1.2, y, f"{v * 100:.0f}%", va="center", color=INK, fontsize=9)
            ax.text(1.0, y, _hm(n), va="center", ha="right", color=INK2, fontsize=8.5,
                    transform=ax.get_yaxis_transform())
        ax.set_yticks(ys, [a for a, *_ in apps])
        ax.tick_params(axis="y", labelcolor=INK)
        ax.set_xlim(0, min(100, max(25, max(v for _a, v, _n in apps) * 100 * 1.45)))
        ax.xaxis.set_major_formatter(lambda v, _p: f"{v:.0f}%")
        ax.xaxis.grid(True, color=GRID, lw=0.8)
        ax.set_axisbelow(True)
        ax.text(1.0, 1.02, "time in app", transform=ax.transAxes, ha="right", color=INK2, fontsize=8.5)
    else:
        empty(ax, "Not enough app data yet - it builds up as you work")

    # ── frowning by hour ──
    ax = fig.add_subplot(gs[1, 0:2])
    style(ax, "Frowning by time of day")
    hours = {h: v for h, (v, n) in cur["by_hour"].items() if n >= (5 if cur["frown_min"] >= 120 else 2)}
    if hours:
        hs = list(range(min(hours), max(hours) + 1))
        ax.bar(hs, [hours.get(h, 0) * 100 for h in hs], width=0.5, color=BLUE)
        worst = max(hours, key=hours.get)
        ax.text(worst, hours[worst] * 100 + 1.5, f"{hours[worst] * 100:.0f}%", ha="center",
                va="bottom", color=INK, fontsize=9)
        ax.set_xticks(hs, [_hour_label(h) for h in hs])
        ax.set_xlim(hs[0] - 0.6, max(hs[-1], hs[0] + 8) + 0.6)   # keep bars thin on short days
        ax.set_ylim(0, max(20, max(hours.values()) * 125))
        ax.yaxis.grid(True, color=GRID, lw=0.8)
        ax.set_axisbelow(True)
        ax.yaxis.set_major_formatter(lambda v, _p: f"{v:.0f}%")
    else:
        empty(ax, "Not enough data yet")

    # ── desk time by day ──
    ax = fig.add_subplot(gs[1, 2:4])
    style(ax, "Time at the desk, day by day")
    desk = [d["desk_min"] / 60 for d in cur["days"]]
    ax.bar(xs, desk, width=0.5, color=AQUA)
    for x, d in zip(xs, cur["days"]):
        if d["desk_min"]:
            ax.text(x, d["desk_min"] / 60 + 0.12, _hm(d["desk_min"]), ha="center", va="bottom",
                    color=INK, fontsize=9)
    ax.set_xticks(xs, [f"{d['day']:%a}\n{d['day']:%d}" for d in cur["days"]])
    ax.set_ylim(0, max(4, max(desk) * 1.25))
    ax.yaxis.grid(True, color=GRID, lw=0.8)
    ax.set_axisbelow(True)
    ax.yaxis.set_major_formatter(lambda v, _p: f"{v:.0f} h")

    # ── one-line takeaway ──
    notes = []
    if len(apps) >= 2:
        hi, lo = apps[-1], apps[0]
        if hi[1] - lo[1] >= 0.05:
            notes.append(f"You frown most in {hi[0]} ({hi[1] * 100:.0f}%) and least in {lo[0]} ({lo[1] * 100:.0f}%).")
    if len(hours) >= 3:
        worst = max(hours, key=hours.get)
        notes.append(f"Toughest hour: around {_hour_label(worst)}.")
    if cur["longest"] >= 90:
        notes.append(f"Longest sit was {_hm(cur['longest'])} - try a break before the hour.")
    if notes:
        fig.text(0.06, 0.878, "   ".join(notes), fontsize=11, color=INK)

    expressions.MOOD.mkdir(exist_ok=True)
    out = expressions.MOOD / f"report-{end.isoformat()}.png"
    fig.savefig(out, dpi=120, facecolor=PLANE)
    plt.close(fig)
    return out


if __name__ == "__main__":
    import os
    end = date.fromisoformat(sys.argv[1]) if len(sys.argv) > 1 else date.today()
    path = build(end)
    print(path or "no data in that period")
    if path:
        os.startfile(path)
