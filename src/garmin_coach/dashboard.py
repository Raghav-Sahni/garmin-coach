"""One self-contained HTML page with the athlete's training, to share with a trainer.

Charts are drawn here as inline SVG, so the file needs no internet and still shows in viewers
that block scripts (phone attachment previews). The small script only adds hover read-outs.
Activity names are trimmed so the page doesn't say where the athlete trains.
"""

import html
import math
import re
from collections import defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path
from statistics import mean

from .data import is_run
from .util import fmt_clock, fmt_dur, fmt_pace

HIKE_PACE = 15 * 60  # "runs" slower than this per km are hikes and would distort run volume
KINDS = ["Running", "Strength", "HIIT", "Other"]
REQUEST = re.compile(r"^\s*(please\s+)?(generate|make|create|build)\b.*\b(html|dashboard)\b[^\n]*$", re.I)
esc = html.escape


def is_request(text):
    """True when someone typed 'generate shareable html' instead of a workout plan."""
    return bool(REQUEST.fullmatch(text.strip()))


# ----------------------------------------------------------------- numbers

def monday(d):
    return d - timedelta(days=d.weekday())


def day(s):
    return date.fromisoformat(s[:10])


def kind(a):
    t = a["type"].lower()
    if is_run(a):
        return "Running"
    if "strength" in t:
        return "Strength"
    return "HIIT" if "hiit" in t or "cardio" in t else "Other"


def is_hike(a):
    return is_run(a) and (a.get("pace_s_km") or 0) > HIKE_PACE


def session_name(a):
    """'Springfield - Long run' -> 'Long run'; Garmin's automatic 'Springfield Running' -> 'Running'."""
    name = a.get("name") or ""
    if " - " in name:
        return name.split(" - ", 1)[1]
    generic = a["type"].capitalize().replace("Hiit", "HIIT")
    return generic if name.lower().endswith(a["type"].split()[-1].lower()) else (name or generic)


def avg(rows, key):
    v = [r[key] for r in rows if r.get(key) is not None]
    return mean(v) if v else None


def rolling(rows, key, n=7):
    """[(date, mean of the last n days)] for days that have a value."""
    vals = [(day(r["date"]), r[key]) for r in rows if r.get(key) is not None]
    return [(d, mean(v for e, v in vals if d - timedelta(days=n) < e <= d)) for d, _ in vals]


def best_distance(laps, km):
    """Fastest consecutive laps adding up to about km -> seconds for km, or None."""
    best = None
    for i in range(len(laps)):
        dist = secs = 0
        for lap in laps[i:]:
            dist += lap["km"]
            secs += lap["s"]
            if dist >= km * 0.995:
                if dist <= km * 1.02:
                    best = min(best or 1e9, secs / dist * km)
                break
    return best


def reps_of(laps):
    """The work laps of an interval session ([] if it isn't one)."""
    idx = [i for i, x in enumerate(laps) if x["type"] == "ACTIVE" and x["s"] >= 90]
    if len(idx) < 3:
        return []
    split = all(any(x["type"] == "RECOVERY" for x in laps[a + 1:b]) for a, b in zip(idx, idx[1:]))
    return [laps[i] for i in idx] if split else []


def drift(laps):
    """Change in metres per heartbeat, 1st half vs 2nd half (first lap skipped as HR warms up)."""
    laps = [x for x in laps if x["km"] >= 0.5 and x.get("hr")][1:]
    if len(laps) < 4:
        return None

    def eff(part):
        return sum(x["km"] for x in part) * 1000 / sum(x["s"] / 60 * x["hr"] for x in part)
    half = len(laps) // 2
    return eff(laps[-half:]) / eff(laps[:half]) - 1


def analyse(acts, daily, details, status, today, weeks=12):
    start = monday(today) - timedelta(weeks=weeks)
    acts = sorted((a for a in acts if start <= day(a["start"]) <= today), key=lambda a: a["start"])
    daily = sorted((d for d in daily if start <= day(d["date"]) <= today), key=lambda d: d["date"])
    if not acts:
        raise ValueError("No training data in this period yet. Update from Garmin first.")
    first = monday(day(acts[0]["start"]))
    wk = []
    while first <= today:
        rows = [a for a in acts if monday(day(a["start"])) == first]
        runs = [a for a in rows if is_run(a) and not is_hike(a)]
        hours = defaultdict(float)
        for a in rows:
            hours["Other" if is_hike(a) else kind(a)] += a["duration_s"] / 3600
        wk.append({"start": first, "partial": first + timedelta(days=6) > today, "sessions": len(rows),
                   "km": sum(a["distance_km"] for a in runs), "hours": hours})
        first += timedelta(weeks=1)
    runs = [a for a in acts if is_run(a) and not is_hike(a) and a["distance_km"] >= 1]
    recent = [a for a in runs if day(a["start"]) > today - timedelta(days=28)]

    zones = [0] * 5
    for a in recent:
        for i, s in enumerate((details.get(a["id"]) or {}).get("zones") or []):
            zones[i] += s
    long_run = max((a for a in recent if a["duration_s"] >= 45 * 60 and not reps_of(laps_of(details, a))),
                   key=lambda a: a["duration_s"], default=None)
    best5 = min(((t, a) for a in runs if "treadmill" not in a["type"]
                 for t in [best_distance(laps_of(details, a), 5)] if t), key=lambda x: x[0], default=None)
    m = {"start": wk[0]["start"], "today": today, "acts": acts, "daily": daily, "weeks": wk, "runs": runs,
         "zones": zones, "long_run": long_run, "long_laps": laps_of(details, long_run) if long_run else [],
         "best5": best5, "status": status or {}, "vo2": [(day(d["date"]), d["vo2max"]) for d in daily if d.get("vo2max")],
         "stop_start": {a["id"] for a in runs if reps_of(laps_of(details, a))
                        or any(x["s"] / x["km"] > 1200 for x in laps_of(details, a))},
         "intervals": [(a, r) for a in runs for r in [reps_of(laps_of(details, a))] if r][-6:]}
    m["insights"] = insights(m)
    return m


def laps_of(details, a):
    return (details.get(a["id"]) or {}).get("laps") or []


def insights(m):
    """[(good?, headline, explanation)] - only claims the data supports."""
    out = []
    full = [w["km"] for w in m["weeks"] if not w["partial"]][-4:]
    if len(full) == 4 and max(full) > 0:
        lo, hi = min(full), max(full)
        listing = ", ".join(f"{k:.0f}" for k in full)
        if lo < 0.5 * hi:
            out.append((False, "Running volume is uneven",
                        f"The last four full weeks were {listing} km. Similar weeks, built up gradually, "
                        "usually help endurance more than one big week."))
        else:
            out.append((True, "Running volume is steady", f"The last four full weeks were {listing} km."))
    v = m["vo2"]
    if len(v) >= 2 and abs(v[-1][1] - v[0][1]) >= 0.5:
        up = v[-1][1] > v[0][1]
        out.append((up, f"VO2max is {'up' if up else 'down'}",
                    f"Garmin's estimate went from {v[0][1]:.1f} to {v[-1][1]:.1f} since {dm(v[0][0])}."))
    d = m["daily"]
    if len(d) >= 28:
        for key, label, unit, better, step in (("resting_hr", "Resting heart rate", "bpm", -1, 2),
                                               ("hrv_last_night", "Overnight HRV", "ms", 1, 2)):
            a, b = avg(d[:14], key), avg(d[-14:], key)
            if a and b and abs(b - a) >= step:
                good = (b - a) * better > 0
                out.append((good, f"{label} is {'up' if b > a else 'down'}",
                            f"It averaged {a:.0f} {unit} in the first two weeks of data and {b:.0f} {unit} in the "
                            f"last two. {'That usually points to better' if good else 'That can point to poorer'} "
                            "recovery."))
    dr = drift(m["long_laps"])
    if dr is not None:
        when = dm(day(m["long_run"]["start"]))
        if dr <= -0.05:
            out.append((False, "Endurance fades on long runs",
                        f"On {when}, each heartbeat covered {-dr * 100:.0f}% less ground in the second half than in "
                        "the first. A slower start and regular long runs should narrow this."))
        else:
            out.append((True, "Long-run effort holds up", f"On {when}, pace for the same heart rate changed by only "
                                                          f"{abs(dr) * 100:.0f}% between halves."))
    s = [x["sleep_h"] for x in d if x.get("sleep_h")]
    if len(s) >= 14:
        short = sum(x < 6 for x in s)
        text = f"{short} of {len(s)} nights were under 6 hours. The average is {mean(s):.1f} hours."
        low = avg([x for x in d if x.get("sleep_h") and x["sleep_h"] < 6.5], "body_battery_max")
        high = avg([x for x in d if x.get("sleep_h") and x["sleep_h"] >= 7], "body_battery_max")
        if low and high and high - low >= 5:
            text += f" Body Battery peaks at {high:.0f} after 7+ hours, and {low:.0f} after less than 6.5."
        good = short / len(s) < 0.1 and mean(s) >= 7
        out.append((good, "Sleep is solid" if good else "Sleep is patchy", text))
    for f in m["status"].get("load_focus") or []:
        if f["value"] < f["min"]:
            out.append((False, f"{f['name']} load is low",
                        f"The four-week load is {f['value']:.0f}; Garmin's target is {f['min']:.0f}–{f['max']:.0f}."
                        + (" Tempo and threshold runs build this." if f["name"] == "High aerobic" else "")))
        elif f["value"] > f["max"]:
            out.append((False, f"{f['name']} load is high",
                        f"The four-week load is {f['value']:.0f}; Garmin's target is {f['min']:.0f}–{f['max']:.0f}."))
    return out


# ----------------------------------------------------------------- svg

W, H, L, R, T, B = 440, 210, 38, 14, 20, 26  # drawing size and margins
PW, PH = W - L - R, H - T - B


def dm(d):
    return f"{d.day} {d:%b}"


def ticks(lo, hi, n=4):
    raw = (hi - lo) / n or 1
    mag = 10 ** math.floor(math.log10(raw))
    step = next(s * mag for s in (1, 2, 2.5, 5, 10) if s * mag >= raw)
    t = math.floor(lo / step) * step
    out = [t]
    while out[-1] < hi - 1e-9:
        out.append(out[-1] + step)
    return out


def text(x, y, s, cls="ax", anchor="middle"):
    return f'<text x="{x:.1f}" y="{y:.1f}" class="{cls}" text-anchor="{anchor}">{esc(str(s))}</text>'


def svg(label, body):
    return f'<svg viewBox="0 0 {W} {H}" role="img" aria-label="{esc(label, True)}">{"".join(body)}</svg>'


def grid(ts, y, fmt):
    out = []
    for i, t in enumerate(ts):
        out.append(f'<line x1="{L}" x2="{W - R}" y1="{y(t):.1f}" y2="{y(t):.1f}" class="{"g" if i else "base"}"/>')
        out.append(text(L - 6, y(t) + 4, fmt(t), anchor="end"))
    return out


def hit(x, w, tip):
    return f'<rect class="hit" x="{x:.1f}" y="{T}" width="{w:.1f}" height="{PH}" tabindex="0" data-tip="{esc(tip, True)}"/>'


def cap(x, y, w, h, cls):
    """Column with a rounded top and a square foot."""
    r = min(4, w / 2, h)
    return (f'<path class="{cls}" d="M{x:.1f},{y + h:.1f}v{-(h - r):.1f}q0,{-r:.1f} {r:.1f},{-r:.1f}h{w - 2 * r:.1f}'
            f'q{r:.1f},0 {r:.1f},{r:.1f}v{h - r:.1f}z"/>')


def columns(label, rows, unit, ref=None, fmt="{:.1f}", mark_max=True):
    """rows: [(x label, tooltip label, [(css class, name, value)], partial)] - stacked if several parts."""
    tot = [sum(v for _, _, v in parts) for _, _, parts, _ in rows]
    ts = ticks(0, max(tot + [ref[0] if ref else 0]) or 1)
    y = lambda v: T + PH * (1 - v / ts[-1])  # noqa: E731
    band = PW / len(rows)
    bw = min(24, band - 2 if band < 8 else band * 0.68)
    every = math.ceil(len(rows) / 6)
    out = grid(ts, y, lambda t: f"{t:g}")
    if ref:
        out.append(f'<line x1="{L}" x2="{W - R}" y1="{y(ref[0]):.1f}" y2="{y(ref[0]):.1f}" class="ref"/>')
        out.append(text(W - R, T - 7, f"dashed line: {ref[1]}", anchor="end"))
    top = max(range(len(tot)), key=tot.__getitem__)
    hits = []
    for i, (xl, tl, parts, partial) in enumerate(rows):
        x, foot = L + band * i + (band - bw) / 2, 0.0
        shown = [p for p in parts if p[2] > 0]
        for j, (cls, _, v) in enumerate(shown):
            h = max(PH * v / ts[-1] - (2 if j else 0), 0.5)
            c = cls + (" partial" if partial else "")
            yy = y(foot + v)
            out.append(cap(x, yy, bw, h, c) if j == len(shown) - 1 else
                       f'<rect class="{c}" x="{x:.1f}" y="{yy:.1f}" width="{bw:.1f}" height="{h:.1f}"/>')
            foot += v
        if mark_max and i == top:
            out.append(text(x + bw / 2, y(tot[i]) - 5, fmt.format(tot[i]), "val"))
        if i % every == 0:
            out.append(text(x + bw / 2, H - 8, xl))
        tip = f"{tl}{' (so far)' if partial else ''}\n{fmt.format(tot[i])} {unit}"
        if len(parts) > 1:
            tip += "".join(f"\n{n}: {fmt.format(v)} {unit}" for _, n, v in shown)
        hits.append(hit(L + band * i, band, tip))
    return svg(label, out + hits)


def lines(label, pts, fmt, xfmt, dots=None, invert=False, tip=None):
    """pts: [(x, y)] drawn as a line; dots: faint raw values behind it."""
    num = lambda x: x.toordinal() if isinstance(x, date) else x  # noqa: E731
    allp = pts + (dots or [])
    xs, ys = [num(x) for x, _ in allp], [v for _, v in allp]
    pad = (max(ys) - min(ys)) * 0.1 or 1
    ts = ticks(min(ys) - pad, max(ys) + pad)
    span = (max(xs) - min(xs)) or 1
    X = lambda x: L + 8 + (PW - 34) * (num(x) - min(xs)) / span  # noqa: E731
    f = lambda v: (v - ts[0]) / (ts[-1] - ts[0])  # noqa: E731
    Y = lambda v: T + PH * (f(v) if invert else 1 - f(v))  # noqa: E731
    out = grid(ts[::-1] if invert else ts, Y, fmt)
    for x, v in dots or []:
        out.append(f'<circle class="raw" cx="{X(x):.1f}" cy="{Y(v):.1f}" r="2"/>')
    out.append(f'<polyline class="ln" points="{" ".join(f"{X(x):.1f},{Y(v):.1f}" for x, v in pts)}"/>')
    ex, ev = pts[-1]
    out.append(f'<circle class="dot s1" cx="{X(ex):.1f}" cy="{Y(ev):.1f}" r="4.5"/>')
    out.append(text(X(ex) + 1, Y(ev) - 10, fmt(ev), "val"))
    n = min(5, len(pts))
    for k in range(n):
        x = pts[round(k * (len(pts) - 1) / max(n - 1, 1))][0]
        out.append(text(X(x), H - 8, xfmt(x)))
    raw = dict(dots or [])
    pos = [X(x) for x, _ in pts]
    for i, (x, v) in enumerate(pts):
        a = (pos[i - 1] + pos[i]) / 2 if i else L
        b = (pos[i] + pos[i + 1]) / 2 if i + 1 < len(pts) else W - R
        t = tip(x, v, raw.get(x)) if tip else f"{xfmt(x)}\n{fmt(v)}"
        out.append(hit(a, max(b - a, 1), t))
    return svg(label, out)


def scatter(label, series, fmt):
    """series: [(css class, name, [(date, value, tooltip)])]"""
    pts = [p for _, _, ps in series for p in ps]
    lo, hi = min(p[0] for p in pts).toordinal(), max(p[0] for p in pts).toordinal()
    ts = ticks(min(p[1] for p in pts) - 0.02, max(p[1] for p in pts) + 0.02)
    X = lambda d: L + 14 + (PW - 28) * (d.toordinal() - lo) / ((hi - lo) or 1)  # noqa: E731
    Y = lambda v: T + PH * (1 - (v - ts[0]) / (ts[-1] - ts[0]))  # noqa: E731
    out = grid(ts, Y, fmt)
    for k in range(5):
        o = lo + (hi - lo) * k // 4
        out.append(text(X(date.fromordinal(o)), H - 8, dm(date.fromordinal(o))))
    for cls, _, ps in series:
        for d, v, tip in ps:
            out.append(f'<circle class="dot {cls}" cx="{X(d):.1f}" cy="{Y(v):.1f}" r="5"/>'
                       f'<circle class="hit" cx="{X(d):.1f}" cy="{Y(v):.1f}" r="12" tabindex="0" '
                       f'data-tip="{esc(tip, True)}"/>')
    return svg(label, out)


# ----------------------------------------------------------------- page

def table(head, rows, cls=""):
    h = "".join(f"<th>{esc(c)}</th>" for c in head)
    b = "".join("<tr>" + "".join(f"<td>{esc(str(c))}</td>" for c in r) + "</tr>" for r in rows)
    return f'<div class="scroll"><table class="{cls}"><thead><tr>{h}</tr></thead><tbody>{b}</tbody></table></div>'


def card(title, sub, body, tbl=None, legend=None, wide=False):
    leg = ""
    if legend:
        leg = '<div class="legend">' + "".join(f'<span><i class="{c}"></i>{esc(n)}</span>' for c, n in legend) + "</div>"
    det = f"<details><summary>Show numbers</summary>{table(*tbl)}</details>" if tbl else ""
    return (f'<section class="card{" wide" if wide else ""}"><h3>{esc(title)}</h3><p class="sub">{esc(sub)}</p>'
            f"{leg}{body}{det}</section>")


def tile(label, value, unit, note):
    return (f'<div class="tile"><span>{esc(label)}</span><b>{esc(value)}<small> {esc(unit)}</small></b>'
            f"<em>{esc(note)}</em></div>")


def tiles(m):
    out = []
    full = [w["km"] for w in m["weeks"] if not w["partial"]]
    if full:
        now = mean(full[-4:])
        prev = full[-8:-4]
        out.append(tile("Running per week", f"{now:.1f}", "km", "last 4 full weeks"
                        + (f"; {mean(prev):.1f} the 4 before" if len(prev) == 4 else "")))
    if m["best5"]:
        t, a = m["best5"]
        out.append(tile("Best 5K in training", fmt_clock(t), "", f"{fmt_pace(t / 5)}/km on {dm(day(a['start']))}"))
    if m["vo2"]:
        v = m["vo2"]
        out.append(tile("VO2max", f"{v[-1][1]:.1f}", "", f"{v[0][1]:.1f} on {dm(v[0][0])}"))
    d = m["daily"]
    for key, label, unit, f in (("resting_hr", "Resting heart rate", "bpm", "{:.0f}"),
                                ("hrv_last_night", "Overnight HRV", "ms", "{:.0f}"),
                                ("sleep_h", "Sleep", "h", "{:.1f}")):
        a, b = avg(d[-7:], key), avg(d, key)
        if a:
            out.append(tile(label, f.format(a), unit, f"last 7 days; {f.format(b)} over the period"))
    return "".join(out)


def charts(m):
    out = []
    wk = m["weeks"]
    lab = [(dm(w["start"]), "Week of " + dm(w["start"])) for w in wk]
    out.append(card("Running distance per week", "Kilometres. The faded bar is the current week.",
                    columns("Running distance per week", [(a, b, [("s1", "Running", w["km"])], w["partial"])
                                                          for (a, b), w in zip(lab, wk)], "km"),
                    (["Week of", "Run km", "Sessions (all)"], [(a, f"{w['km']:.1f}", w["sessions"])
                                                               for (a, _), w in zip(lab, wk)])))
    used = [k for k in KINDS if any(w["hours"][k] for w in wk)]
    cls = {k: f"s{i + 1}" for i, k in enumerate(KINDS)}
    out.append(card("Training time per week", "Hours, by type of session.",
                    columns("Training hours per week", [(a, b, [(cls[k], k, w["hours"][k]) for k in used], w["partial"])
                                                        for (a, b), w in zip(lab, wk)], "h"),
                    (["Week of"] + used, [[a] + [f"{w['hours'][k]:.1f}" for k in used] for (a, _), w in zip(lab, wk)]),
                    [(cls[k], k) for k in used]))
    if len(m["vo2"]) >= 2:
        out.append(card("VO2max", "Garmin's running estimate. Higher means fitter.",
                        lines("VO2max", m["vo2"], "{:.1f}".format, dm),
                        (["Date", "VO2max"], [(dm(d), f"{v:.1f}") for d, v in m["vo2"]])))
    steady = [a for a in m["runs"] if a["distance_km"] >= 3 and a.get("pace_s_km") and a.get("avg_hr")
              and "interval" not in (a.get("name") or "").lower() and a["id"] not in m["stop_start"]]
    if len(steady) >= 4:
        def pt(a):
            v = 60000 / a["pace_s_km"] / a["avg_hr"]
            return (day(a["start"]), v, f"{dm(day(a['start']))} – {session_name(a)}\n{v:.2f} m per beat\n"
                                        f"{fmt_pace(a['pace_s_km'])}/km at {a['avg_hr']:.0f} bpm")
        ser = [(c, n, [pt(a) for a in steady if ("treadmill" in a["type"]) == tm])
               for c, n, tm in (("s1", "Outdoor", False), ("s2", "Treadmill", True))]
        ser = [s for s in ser if s[2]]
        out.append(card("Distance per heartbeat", "Metres, steady runs of 3 km or more. Higher is better. Treadmill pace "
                        "isn't comparable with outdoors.", scatter("Metres per heartbeat", ser, "{:.2f}".format),
                        (["Date", "Where", "Pace /km", "Avg HR", "m/beat"],
                         [(dm(day(a["start"])), "Treadmill" if "treadmill" in a["type"] else "Outdoor",
                           fmt_pace(a["pace_s_km"]), f"{a['avg_hr']:.0f}", f"{60000 / a['pace_s_km'] / a['avg_hr']:.2f}")
                          for a in steady]), [(c, n) for c, n, _ in ser]))
    if sum(m["zones"]):
        tot = sum(m["zones"])
        names = ["Zone 1", "Zone 2", "Zone 3", "Zone 4", "Zone 5"]
        bar = "".join(f'<div class="z{i + 1}" style="flex-grow:{s / tot:.4f}" tabindex="0" data-tip="{names[i]}\n'
                      f'{s / 60:.0f} min, {s / tot * 100:.0f}%">{f"{s / tot * 100:.0f}%" if s / tot > 0.09 else ""}</div>'
                      for i, s in enumerate(m["zones"]) if s)
        out.append(card("Running time by heart-rate zone", "Last 28 days. Zone 1 is easiest, zone 5 is hardest.",
                        f'<div class="seg">{bar}</div>',
                        (["Zone", "Minutes", "Share"], [(n, f"{s / 60:.0f}", f"{s / tot * 100:.0f}%")
                                                        for n, s in zip(names, m["zones"])]),
                        [(f"z{i + 1}", n) for i, n in enumerate(names)]))
    focus = m["status"].get("load_focus")
    if focus:
        top = max(max(f["value"], f["max"]) for f in focus) * 1.05
        rows = "".join(
            f'<div class="bul" tabindex="0" data-tip="{f["name"]}\nLoad {f["value"]:.0f}\nTarget {f["min"]:.0f}–{f["max"]:.0f}">'
            f'<span>{f["name"]} <b>{f["value"]:.0f}</b></span><div class="track">'
            f'<i class="rng" style="left:{f["min"] / top * 100:.1f}%;width:{(f["max"] - f["min"]) / top * 100:.1f}%"></i>'
            f'<i class="pin" style="left:{f["value"] / top * 100:.1f}%"></i></div></div>' for f in focus)
        out.append(card("Training load against target", "Garmin's four-week load. The dot is the actual load and the "
                        "shaded band is the target.", rows,
                        (["Type", "Load", "Target"], [(f["name"], f"{f['value']:.0f}", f"{f['min']:.0f}–{f['max']:.0f}")
                                                      for f in focus])))
    d = m["daily"]
    for key, title, unit, better in (("resting_hr", "Resting heart rate", "bpm", "Lower"),
                                     ("hrv_last_night", "Overnight HRV", "ms", "Higher")):
        r = rolling(d, key)
        if len(r) >= 7:
            raw = [(day(x["date"]), x[key]) for x in d if x.get(key) is not None]
            out.append(card(title, f"{unit}. Line: 7-day average. Dots: single days. {better} is usually better.",
                            lines(title, r, "{:.0f}".format, dm, dots=raw,
                                  tip=lambda x, v, one, u=unit: f"{dm(x)}\n{one:.0f} {u}\n7-day average {v:.0f} {u}"),
                            (["Date", unit, "7-day average"], [(dm(x), f"{o:.0f}", f"{v:.0f}")
                                                               for (x, v), (_, o) in zip(r, raw)])))
    s = [x for x in d if day(x["date"]) > m["today"] - timedelta(days=28)]
    if any(x.get("sleep_h") for x in s):
        out.append(card("Sleep per night", "Hours, last 28 days.",
                        columns("Sleep per night", [(dm(day(x["date"])), dm(day(x["date"])),
                                                     [("s1", "Sleep", x.get("sleep_h") or 0)], False) for x in s],
                                "h", ref=(7, "7 h")),
                        (["Date", "Hours", "Sleep score"], [(dm(day(x["date"])), x.get("sleep_h") or "–",
                                                             x.get("sleep_score") or "–") for x in s])))
    plan = m["status"].get("upcoming")
    if plan:
        out.append(card("Coming up", "Scheduled in Garmin for the next two weeks.",
                        table(["Date", "Workout"], [(f"{day(p['date']):%a} {dm(day(p['date']))}", p["title"])
                                                    for p in plan])))
    laps = [x for x in m["long_laps"] if x["km"] >= 0.5 and x.get("hr")]
    if len(laps) >= 4:
        a, at, seen = m["long_run"], [], 0
        for x in laps:
            seen += x["km"]
            at.append(round(seen, 1))
        kmf = lambda x: f"{x:g} km"  # noqa: E731
        rows = [(kmf(k), fmt_pace(x["s"] / x["km"]), f"{x['hr']:.0f}") for k, x in zip(at, laps)]
        head = f"{dm(day(a['start']))}, {a['distance_km']:.1f} km in {fmt_dur(a['duration_s'])}"
        out.append(card("Longest recent run: pace", f"{head}. Minutes per km; higher on the chart is faster.",
                        lines("Pace by km", [(k, x["s"] / x["km"]) for k, x in zip(at, laps)], fmt_pace, kmf, invert=True),
                        (["At", "Pace /km", "Avg HR"], rows)))
        out.append(card("Longest recent run: heart rate", f"{head}. Beats per minute.",
                        lines("Heart rate by km", [(k, x["hr"]) for k, x in zip(at, laps)], "{:.0f}".format, kmf),
                        (["At", "Pace /km", "Avg HR"], rows)))
    return "".join(out)


def tables(m):
    out = []
    if m["intervals"]:
        out.append(card("Interval sessions", "Pace of each work rep, in order.", table(
            ["Date", "Reps", "Pace /km", "Max HR"],
            [(dm(day(a["start"])), len(r), "  ".join(fmt_pace(x["s"] / x["km"]) for x in r),
              f"{max(x.get('max_hr') or 0 for x in r):.0f}") for a, r in reversed(m["intervals"])]), wide=True))
    rows = [(dm(day(a["start"])), session_name(a), fmt_dur(a["duration_s"]),
             f"{a['distance_km']:.1f} km" if a["distance_km"] >= 1 else "–",
             fmt_pace(a["pace_s_km"]) if is_run(a) and a["distance_km"] >= 1 else "–",
             f"{a['avg_hr']:.0f}" if a.get("avg_hr") else "–", f"{a['max_hr']:.0f}" if a.get("max_hr") else "–")
            for a in reversed(m["acts"]) if a["duration_s"] >= 300]
    head = ["Date", "Session", "Time", "Distance", "Pace /km", "Avg HR", "Max HR"]
    body = table(head, rows[:15])
    if len(rows) > 15:
        body += f"<details><summary>Show {len(rows) - 15} earlier sessions</summary>{table(head, rows[15:])}</details>"
    out.append(card("Session log", "Newest first. Sessions under 5 minutes are left out.", body, wide=True))
    return "".join(out)


def render(m, name="", cfg=None):
    cfg = cfg or {}
    title = f"{name}’s training" if name else "Training dashboard"
    facts = [f"{dm(m['start'])} {m['start'].year} – {dm(m['today'])} {m['today'].year}"]
    if cfg.get("threshold_pace") and cfg.get("threshold_hr"):
        facts.append(f"Threshold {cfg['threshold_pace']}/km at {cfg['threshold_hr']} bpm")
    r = m["status"].get("race") or {}
    if r:
        facts.append("Garmin race predictions: " + ", ".join(f"{k} {fmt_clock(v)}" for k, v in r.items()))

    def block(good, head):
        items = [i for i in m["insights"] if i[0] == good]
        return (f'<div class="ins {"good" if good else "warn"}"><h2>{head}</h2>' + "".join(
            f"<div><h3>{esc(h)}</h3><p>{esc(t)}</p></div>" for _, h, t in items) + "</div>") if items else ""
    return (PAGE.replace("%TITLE%", esc(title)).replace("%FACTS%", "".join(f"<li>{esc(f)}</li>" for f in facts))
            .replace("%TILES%", tiles(m))
            .replace("%INSIGHTS%", block(True, "✓ Going well") + block(False, "! Worth working on"))
            .replace("%CHARTS%", charts(m)).replace("%TABLES%", tables(m)))


def default_path(today=None):
    folder = Path.home() / "Downloads"
    return (folder if folder.is_dir() else Path.home()) / f"Training dashboard {today or date.today()}.html"


def generate(profile, out=None, weeks=12, today=None):
    """Write the page from the stored data and return its path."""
    today = today or date.today()
    cfg = profile.config()
    m = analyse(profile.load("activities.json", []), profile.load("daily.json", []),
                profile.load("details.json", {}), profile.load("status.json", {}), today, weeks)
    out = Path(out) if out else default_path(today)
    out.write_text(render(m, cfg.get("account_name", ""), cfg), encoding="utf-8")
    return out


# ----------------------------------------------------------------- extra data from Garmin

def fetch_extras(profile, api, weeks=12, log=print):
    """Laps and zone times for each run (kept, so each run is fetched once), plus today's status and plan."""
    today = date.today()
    start = monday(today) - timedelta(weeks=weeks)
    details = profile.load("details.json", {})
    for a in profile.load("activities.json", []):
        if a["id"] in details or a.get("source") != "api" or not is_run(a) or is_hike(a) \
                or a["distance_km"] < 1 or day(a["start"]) < start:
            continue
        try:
            laps = [{"km": x["distance"] / 1000, "s": x["duration"], "hr": x.get("averageHR"), "max_hr": x.get("maxHR"),
                     "type": x.get("intensityType")}
                    for x in api.get_activity_splits(a["id"]).get("lapDTOs") or []
                    if (x.get("distance") or 0) > 50 and x.get("duration")]
            zones = [0] * 5
            for z in api.get_activity_hr_in_timezones(a["id"]) or []:
                if 1 <= z["zoneNumber"] <= 5:
                    zones[z["zoneNumber"] - 1] = z.get("secsInZone") or 0
            details[a["id"]] = {"laps": laps, "zones": zones}
        except Exception as e:  # noqa: BLE001 - one bad run shouldn't stop the page
            log(f"  no lap details for {a['start'][:10]}: {e}")
    profile.save("details.json", details)
    profile.save("status.json", fetch_status(api, today, log))


def fetch_status(api, today, log=print):
    out = {}

    def part(name, fn):
        try:
            v = fn()
            if v:
                out[name] = v
        except Exception as e:  # noqa: BLE001
            log(f"  {name} not available: {e}")

    def load_focus():
        per_device = ((api.get_training_status(today.isoformat()) or {}).get("mostRecentTrainingLoadBalance") or {}).get(
            "metricsTrainingLoadBalanceDTOMap") or {}
        d = next((x for x in per_device.values() if x.get("primaryTrainingDevice")), None)
        if not d or (today - day(d["calendarDate"])).days > 7:
            return None
        keys = (("Low aerobic", "monthlyLoadAerobicLow"), ("High aerobic", "monthlyLoadAerobicHigh"),
                ("Anaerobic", "monthlyLoadAnaerobic"))
        return [{"name": n, "value": d[k], "min": d[k + "TargetMin"], "max": d[k + "TargetMax"]} for n, k in keys]

    def race():
        r = api.get_race_predictions() or {}
        return {n: r[k] for n, k in (("5K", "time5K"), ("10K", "time10K"), ("half marathon", "timeHalfMarathon"))
                if r.get(k)}

    def upcoming():
        end, items = today + timedelta(days=14), {}
        for y, mo in sorted({(today.year, today.month), (end.year, end.month)}):
            for i in (api.get_scheduled_workouts(y, mo) or {}).get("calendarItems") or []:
                if i.get("itemType") == "workout" and today <= day(i["date"]) <= end:
                    items[i["id"]] = {"date": i["date"], "title": i.get("title") or "Workout",
                                      "type": (i.get("sportTypeKey") or "").replace("_", " ").capitalize()}
        return sorted(items.values(), key=lambda x: x["date"])
    part("load_focus", load_focus)
    part("race", race)
    part("upcoming", upcoming)
    out["fetched"] = datetime.now().isoformat(timespec="seconds")
    return out


PAGE = """<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="robots" content="noindex"><title>%TITLE%</title><style>
:root{color-scheme:light;--page:#f9f9f9;--card:#fff;--ink:#191919;--ink2:#666;--grid:#e7e7e7;--base:#c2c2c2;
--line:rgba(11,11,11,.1);--s1:#257de0;--s2:#f47230;--s3:#00b894;--s4:#f2a600;--good:#006c10;--warn:#9a5b00;
--z1:#84b9f3;--z2:#519ced;--z3:#2370cd;--z4:#1757ac;--z5:#0e3d7e;--on12:#0b0b0b;--on3:#fff;--on45:#fff}
@media(prefers-color-scheme:dark){:root{color-scheme:dark;--page:#0b0b0b;--card:#191919;--ink:#efefef;--ink2:#9c9c9c;
--grid:#303030;--base:#474747;--line:rgba(255,255,255,.1);--s1:#338ced;--s2:#e76624;--s3:#00a888;--s4:#d28e05;
--good:#53c556;--warn:#fbb315;--z1:#1757ac;--z2:#2370cd;--z3:#338ced;--z4:#6aabf1;--z5:#b6d5f8;
--on12:#fff;--on3:#0b0b0b;--on45:#0b0b0b}}
*{box-sizing:border-box}body{margin:0;background:var(--page);color:var(--ink);
font:16px/1.5 system-ui,-apple-system,"Segoe UI",sans-serif}
main{max-width:1080px;margin:0 auto;padding:36px 20px 56px}h1{font-size:32px;line-height:1.2;margin:0 0 8px}
h2{font-size:20px;margin:0 0 12px}h3{font-size:16px;margin:0}p{margin:0}
.facts{list-style:none;margin:0 0 28px;padding:0;color:var(--ink2);font-size:14px}
.tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:20px 24px;padding:20px 0;
border-top:1px solid var(--line);border-bottom:1px solid var(--line);margin-bottom:32px}
.tile span,.tile em{display:block;font-size:13px;font-style:normal;color:var(--ink2);line-height:1.4}
.tile b{display:block;font-size:30px;font-weight:600;line-height:1.3}.tile small{font-size:15px;font-weight:400}
.insights{display:grid;grid-template-columns:repeat(auto-fit,minmax(300px,1fr));gap:28px 40px;margin-bottom:36px}
.ins div{margin-bottom:14px}.ins p{color:var(--ink2);font-size:15px}
.good h2{color:var(--good)}.warn h2{color:var(--warn)}
.grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:16px}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:18px;min-width:0}
.wide{grid-column:1/-1}.sub{color:var(--ink2);font-size:13px;margin:2px 0 10px}
svg{display:block;width:100%;height:auto}.ax{font-size:11px;fill:var(--ink2)}.val{font-size:12px;font-weight:600;fill:var(--ink)}
.g{stroke:var(--grid)}.base{stroke:var(--base)}.ref{stroke:var(--ink2);stroke-width:1.5;stroke-dasharray:6 4}
.ln{fill:none;stroke:var(--s1);stroke-width:2;stroke-linejoin:round;stroke-linecap:round}
.raw{fill:var(--s1);opacity:.35}.dot{stroke:var(--card);stroke-width:2}.partial{opacity:.45}
.s1{fill:var(--s1);background:var(--s1)}.s2{fill:var(--s2);background:var(--s2)}
.s3{fill:var(--s3);background:var(--s3)}.s4{fill:var(--s4);background:var(--s4)}
.z1{background:var(--z1);color:var(--on12)}.z2{background:var(--z2);color:var(--on12)}.z3{background:var(--z3);color:var(--on3)}
.z4{background:var(--z4);color:var(--on45)}.z5{background:var(--z5);color:var(--on45)}
.hit{fill:var(--ink);fill-opacity:0;outline:none}.hit:hover,.hit:focus-visible{fill-opacity:.08}
.legend{display:flex;flex-wrap:wrap;gap:4px 14px;font-size:13px;color:var(--ink2);margin-bottom:8px}
.legend i{display:inline-block;width:10px;height:10px;border-radius:3px;margin-right:6px}
.seg{display:flex;gap:2px;margin:14px 0}.seg div{flex:1 1 0;height:28px;border-radius:4px;font-size:13px;line-height:28px;
padding-left:0;text-indent:7px;min-width:3px}
.bul{margin:12px 0 16px;font-size:14px}.track{position:relative;height:12px;border-radius:6px;background:var(--grid);margin-top:6px}
.rng{position:absolute;top:0;height:12px;background:var(--s1);opacity:.35}
.pin{position:absolute;top:-1px;width:14px;height:14px;margin-left:-7px;border-radius:50%;background:var(--s1);border:2px solid var(--card)}
details{margin-top:10px;font-size:14px}summary{cursor:pointer;color:var(--ink2);font-size:13px}
.scroll{overflow-x:auto}table{border-collapse:collapse;width:100%;font-size:14px;font-variant-numeric:tabular-nums}
th,td{text-align:left;padding:7px 14px 7px 0;border-bottom:1px solid var(--grid);white-space:nowrap}
th{font-weight:500;color:var(--ink2);font-size:13px}
#tip{position:fixed;display:none;pointer-events:none;background:var(--card);color:var(--ink);border:1px solid var(--base);
border-radius:8px;padding:7px 10px;font-size:13px;white-space:pre-line;max-width:240px;z-index:9}
footer{color:var(--ink2);font-size:13px;margin-top:28px}
@media(max-width:760px){.grid{grid-template-columns:minmax(0,1fr)}main{padding:24px 16px 40px}h1{font-size:26px}
.tiles{grid-template-columns:1fr 1fr}.ax{font-size:14px}.val{font-size:15px}}
@media print{.card{break-inside:avoid}details{display:none}}
</style></head><body><main>
<h1>%TITLE%</h1><ul class="facts">%FACTS%</ul>
<div class="tiles">%TILES%</div>
<div class="insights">%INSIGHTS%</div>
<div class="grid">%CHARTS%%TABLES%</div>
<footer>Made with Garmin Coach from Garmin Connect data. Wrist heart rate can be off during intervals and lifting, so trust
trends over single readings. Hikes logged as runs are left out of the running charts. This page contains personal health
data: share it only with people you trust.</footer>
</main><div id="tip" role="status"></div><script>
(function(){var t=document.getElementById("tip");
function show(e,x,y){t.textContent=e.getAttribute("data-tip");t.style.display="block";
var w=t.offsetWidth,h=t.offsetHeight;t.style.left=Math.max(8,Math.min(x+14,innerWidth-w-8))+"px";
t.style.top=(y-h-14<8?y+18:y-h-14)+"px"}
function hide(){t.style.display="none"}
document.addEventListener("pointermove",function(e){var m=e.target.closest&&e.target.closest("[data-tip]");
m?show(m,e.clientX,e.clientY):hide()});
document.addEventListener("focusin",function(e){if(e.target.hasAttribute("data-tip")){var r=e.target.getBoundingClientRect();
show(e.target,r.left+r.width/2,r.top)}});document.addEventListener("focusout",hide);addEventListener("scroll",hide,true)})();
</script></body></html>
"""
