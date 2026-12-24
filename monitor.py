#!/usr/bin/env python3
"""Hourly CMTEB district-heating monitor for chosen blocks. Standard library only.

  python monitor.py              fetch the page, log one check, rebuild the dashboard
  python monitor.py --render     rebuild the dashboard from existing data
  python monitor.py --html FILE  parse a saved page instead of fetching
"""
import argparse, csv, json, re, sys, time, unicodedata, urllib.request
from datetime import datetime, timedelta, timezone
from html import escape
from html.parser import HTMLParser
from pathlib import Path
from zoneinfo import ZoneInfo

URL = "https://www.cmteb.ro/functionare_sistem_termoficare.php"
POINT, SECTOR = "3 Mărăşeşti", "3"
# Block -> its street. Each block is matched only on its own street.
BLOCKS = {"M53": "Panait Cerna", "M54": "Ştefan Octavian Iosif"}
TZ = ZoneInfo("Europe/Bucharest")
ROOT = Path(__file__).resolve().parent
CHECKS = ROOT / "data" / "checks.csv"
FIELDS = ["checked_at_utc", "checked_at_local", "status", "heating", "hot_water",
          "blocks_listed", "agent", "cause", "restart_estimate", "error"]
DAYS = 14
RANK = {"ok": 0, "low": 1, "off": 2}


def norm(s):
    """Lowercase, no diacritics (both ş/ș spellings appear on the page), single spaces."""
    s = "".join(c for c in unicodedata.normalize("NFKD", s) if not unicodedata.combining(c))
    return " ".join(s.lower().split())


# ---------- fetch and parse ----------
class Rows(HTMLParser):
    def __init__(self):
        super().__init__()
        self.rows, self.row, self.cell = [], None, None

    def handle_starttag(self, tag, attrs):
        if tag == "tr":
            self.row = []
            self.rows.append(self.row)
        elif tag in ("td", "th") and self.row is not None:
            self.cell = []
            self.row.append(self.cell)
        elif tag == "br" and self.cell is not None:
            self.cell.append("\n")

    def handle_endtag(self, tag):
        if tag in ("td", "th", "tr"):
            self.cell = None

    def handle_data(self, data):
        if self.cell is not None:
            self.cell.append(data)


def fetch():
    last = None
    for attempt in range(4):
        try:
            req = urllib.request.Request(URL, headers={"User-Agent": "Mozilla/5.0 (personal heating-status monitor; 1 request/hour)"})
            with urllib.request.urlopen(req, timeout=45) as r:
                return r.read().decode("utf-8", "replace")
        except Exception as e:
            last = e
            if attempt < 3:
                time.sleep(15 * (attempt + 1))
    raise last


def our_blocks(zone):
    """Which of our blocks a 'Zone afectate' cell lists on their own streets."""
    found = set()
    for line in zone.split("\n"):
        if "bl." in line:
            street, listed = line.split("bl.", 1)
            listed = {b.strip().upper() for b in listed.split(",")}
            found |= {b for b, s in BLOCKS.items() if b in listed and norm(s) in norm(street)}
    return found


def point_listed(zone):
    names = re.findall(r"Punct termic:\s*(.*?)\s*--", zone)
    return norm(POINT) in {norm(n) for n in names}


def parse(html):
    p = Rows()
    p.feed(html)
    rows = [["".join(c).strip() for c in r] for r in p.rows]
    # Without the known header the page is broken or redesigned: never report that as "OK".
    if not any(len(r) == 5 and norm(r[1]) == "zone afectate" for r in rows):
        raise ValueError("Status table not found: page layout changed or page is incomplete")
    heating = water = "ok"
    blocks, agents, causes, etas = set(), [], [], []
    for r in rows:
        if len(r) != 5 or SECTOR not in re.findall(r"\d+", r[0]):
            continue
        hit = our_blocks(r[1])
        if not hit and not point_listed(r[1]):
            continue
        blocks |= hit
        agent = norm(r[2])
        level = "off" if "oprire" in agent else "low"
        codes = re.findall(r"\b(acc|inc)\b", agent) or ["acc", "inc"]
        if "inc" in codes:
            heating = max(heating, level, key=RANK.get)
        if "acc" in codes:
            water = max(water, level, key=RANK.get)
        for lst, v in ((agents, r[2]), (causes, r[3]), (etas, r[4])):
            v = " ".join(v.split())
            if v and v not in lst:
                lst.append(v)
    return dict(status=max(heating, water, key=RANK.get), heating=heating, hot_water=water,
                blocks_listed=" ".join(sorted(blocks)), agent=" + ".join(agents),
                cause=" + ".join(causes), restart_estimate=" + ".join(etas), error="")


# ---------- storage ----------
def load():
    if not CHECKS.exists():
        return []
    with CHECKS.open(encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f))


def append(rec):
    CHECKS.parent.mkdir(exist_ok=True)
    new = not CHECKS.exists()
    with CHECKS.open("a", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, FIELDS)
        if new:
            w.writeheader()
        w.writerow(rec)


def when(c):
    return datetime.fromisoformat(c["checked_at_utc"])


def build_events(checks):
    """One event per change in what CMTEB publishes. Failed checks neither open nor close one."""
    keys = ("heating", "hot_water", "agent", "cause", "restart_estimate", "blocks_listed")
    events = []
    for c in checks:
        if c["status"] == "error":
            continue
        state = {k: c[k] for k in keys}
        if not events or any(events[-1][k] != state[k] for k in keys):
            if events:
                events[-1]["until"] = c["checked_at_local"]
            events.append({"from": c["checked_at_local"], "until": None, "status": c["status"], **state})
    return events


# ---------- charts ----------
FILL = {"ok": "#0aac23", "low": "#fbb315", "off": "#dc3c3d"}
MARK = {"ok": "", "low": "!", "off": "×", "error": "?"}
LABEL = {"ok": "No issue listed", "low": "Reduced", "off": "Stopped", "error": "Check failed"}
THEMES = {"light": dict(bg="#ffffff", ink="#191919", sub="#666666", line="#e7e7e7", none="#f3f3f3", err="#c9c9c9"),
          "dark": dict(bg="#191919", ink="#efefef", sub="#9c9c9c", line="#303030", none="#242424", err="#5a5a5a")}


def heatmap(checks, theme, now):
    """Two day-by-hour grids (heating, hot water). Each cell shows the worst check in that hour."""
    t = THEMES[theme]
    cell, gap, left, top = 24, 2, 64, 84
    step = cell + gap
    days = [(now - timedelta(days=i)).date() for i in range(DAYS)]
    grid = {}
    for c in checks:
        d = when(c).astimezone(TZ)
        for svc in ("heating", "hot_water"):
            v = "error" if c["status"] == "error" else c[svc]
            k = (svc, d.date(), d.hour)
            old = grid.get(k)
            if old in (None, "error") or (v != "error" and RANK[v] > RANK[old]):
                grid[k] = v
    panel = top - 30 + DAYS * step + 26
    W, H = left + 24 * step + 16, 44 + 2 * panel
    o = [f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {W} {H}" width="{W}" height="{H}" role="img" '
         f'aria-label="Heating and hot water status by hour, last {DAYS} days" font-family="system-ui,-apple-system,Segoe UI,sans-serif">',
         f'<rect width="{W}" height="{H}" rx="8" fill="{t["bg"]}"/>']

    def mark(x, y, v, size):
        fill = FILL.get(v, t["err"])
        ink = "#0b0b0b" if v == "low" or (v == "error" and theme == "light") else "#ffffff"
        s = f'<rect x="{x}" y="{y}" width="{size}" height="{size}" rx="4" fill="{fill}"/>'
        if MARK[v]:
            s += (f'<text x="{x + size / 2}" y="{y + size / 2 + 4.5}" font-size="13" font-weight="700" '
                  f'text-anchor="middle" fill="{ink}">{MARK[v]}</text>')
        return s

    x = left
    for v in ("ok", "low", "off", "error"):
        o.append(mark(x, 14, v, 16))
        o.append(f'<text x="{x + 22}" y="27" font-size="12" fill="{t["sub"]}">{LABEL[v]}</text>')
        x += 42 + 7 * len(LABEL[v])
    o.append(f'<rect x="{x}" y="14" width="16" height="16" rx="4" fill="{t["none"]}" stroke="{t["line"]}"/>'
             f'<text x="{x + 22}" y="27" font-size="12" fill="{t["sub"]}">No check</text>')
    for n, (svc, title) in enumerate((("heating", "Heating"), ("hot_water", "Hot water"))):
        y0 = 44 + n * panel
        o.append(f'<text x="{left}" y="{y0 + 18}" font-size="14" font-weight="600" fill="{t["ink"]}">{title}</text>')
        for h in range(0, 24, 3):
            o.append(f'<text x="{left + h * step + cell / 2}" y="{y0 + 40}" font-size="11" text-anchor="middle" fill="{t["sub"]}">{h:02d}</text>')
        for r, d in enumerate(days):
            y = y0 + 48 + r * step
            o.append(f'<text x="{left - 8}" y="{y + 16}" font-size="11" text-anchor="end" fill="{t["sub"]}">{d:%d %b}</text>')
            for h in range(24):
                x = left + h * step
                v = grid.get((svc, d, h))
                o.append(mark(x, y, v, cell) if v else
                         f'<rect x="{x}" y="{y}" width="{cell}" height="{cell}" rx="4" fill="{t["none"]}"/>')
    o.append("</svg>")
    return "\n".join(o)


# ---------- dashboard ----------
ICON = {"ok": "🟢", "low": "🟠", "off": "🔴", "error": "⚪"}


def md(s):
    return escape(s, quote=False).replace("|", "\\|").replace("\n", " ") or "–"


def nice(iso):
    return f"{datetime.fromisoformat(iso):%d %b %Y %H:%M}" if iso else "now"


def share(checks, svc, since):
    good = [c for c in checks if c["status"] != "error" and when(c) >= since]
    return f"{sum(c[svc] != 'ok' for c in good)} of {len(good)}" if good else "–"


def render(checks, now=None):
    now = now or datetime.now(TZ)
    events = build_events(checks)
    (ROOT / "data" / "events.json").write_text(json.dumps(events, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (ROOT / "charts").mkdir(exist_ok=True)
    for theme in THEMES:
        (ROOT / "charts" / f"hours-{theme}.svg").write_text(heatmap(checks, theme, now), encoding="utf-8")
    valid = [c for c in checks if c["status"] != "error"]
    last = checks[-1] if checks else None
    cur = valid[-1] if valid else None
    L = ["# Heating monitor: blocks " + " and ".join(BLOCKS), "",
         " · ".join(f"**{b}** Str. {s}" for b, s in BLOCKS.items()), "",
         f"Sector {SECTOR} · Punct termic **{POINT}** · checked hourly against [CMTEB]({URL})", ""]
    if cur:
        L += ["| Heating | Hot water | Last successful check |", "|---|---|---|",
              f"| {ICON[cur['heating']]} **{LABEL[cur['heating']]}** | {ICON[cur['hot_water']]} **{LABEL[cur['hot_water']]}** | {nice(cur['checked_at_local'])} |", ""]
        if cur["status"] != "ok":
            L += [f"- **CMTEB status:** {md(cur['agent'])}", f"- **Cause:** {md(cur['cause'])}",
                  f"- **Estimated restart:** {md(cur['restart_estimate'])}",
                  f"- **Blocks listed:** {md(cur['blocks_listed'])}",
                  f"- **This notice first seen:** {nice(events[-1]['from'])}", ""]
    if last and last["status"] == "error":
        L += [f"> ⚠️ The latest check ({nice(last['checked_at_local'])}) failed, so the status above may be out of date: {md(last['error'])}", ""]
    L += [f"## Last {DAYS} days, hour by hour", "", "<picture>",
          '  <source media="(prefers-color-scheme: dark)" srcset="charts/hours-dark.svg">',
          '  <img alt="Heating and hot water status by hour" src="charts/hours-light.svg">', "</picture>", "",
          "| Checks with a problem | 24 hours | 7 days | 30 days |", "|---|---|---|---|"]
    for svc, name in (("heating", "Heating"), ("hot_water", "Hot water")):
        L.append(f"| {name} | " + " | ".join(share(checks, svc, now - timedelta(days=d)) for d in (1, 7, 30)) + " |")
    L += ["", "## Events", "", "A new row appears whenever CMTEB's notice for these blocks changes.", "",
          "| From | Until | Heating | Hot water | Cause | Estimated restart |", "|---|---|---|---|---|---|"]
    for e in reversed(events[-30:]):
        L.append(f"| {nice(e['from'])} | {nice(e['until'])} | {ICON[e['heating']]} {LABEL[e['heating']]} | "
                 f"{ICON[e['hot_water']]} {LABEL[e['hot_water']]} | {md(e['cause'])} | {md(e['restart_estimate'])} |")
    L += ["", "<details><summary>Last 48 hourly checks</summary>", "",
          "| Checked | Heating | Hot water | CMTEB status | Estimated restart |", "|---|---|---|---|---|"]
    for c in reversed(checks[-48:]):
        if c["status"] == "error":
            L.append(f"| {nice(c['checked_at_local'])} | {ICON['error']} | {ICON['error']} | Check failed | – |")
        else:
            L.append(f"| {nice(c['checked_at_local'])} | {ICON[c['heating']]} | {ICON[c['hot_water']]} | {md(c['agent'])} | {md(c['restart_estimate'])} |")
    L += ["", "</details>", "", "## Reading this", "",
          "- Green means CMTEB lists no problem for these blocks. It is not a measurement of the radiators or the water.",
          "- Times are Bucharest time. cron-job.org starts each check at 17 minutes past the hour; missed hours stay blank.",
          "- Data: [every check (CSV)](data/checks.csv) · [events (JSON)](data/events.json)",
          "- To check now: **Actions → Hourly check → Run workflow**.",
          "- To watch other blocks, edit the constants at the top of `monitor.py`.", "",
          "This page is generated by `monitor.py`; manual edits are overwritten.", ""]
    (ROOT / "README.md").write_text("\n".join(L), encoding="utf-8")
    render_page(checks, events, now)


# ---------- web page ----------
PAGE_CSS = """
:root{--bg:#f6f6f6;--card:#fff;--ink:#191919;--sub:#666;--line:#e7e7e7}
@media(prefers-color-scheme:dark){:root{--bg:#111;--card:#191919;--ink:#efefef;--sub:#9c9c9c;--line:#303030}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--ink);font:15px/1.5 system-ui,-apple-system,Segoe UI,sans-serif}
main{max-width:860px;margin:0 auto;padding:24px 16px 48px}h1{font-size:24px;margin:0 0 4px}h2{font-size:17px;margin:28px 0 10px}
.sub{color:var(--sub);margin:0}.sub a{color:inherit}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:12px;margin-top:20px}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:14px 16px}
.card .k{color:var(--sub);font-size:13px}.card .v{font-size:20px;font-weight:650;margin-top:2px}
.dot{display:inline-block;width:12px;height:12px;border-radius:4px;margin-right:8px;vertical-align:1px}
.notice{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:12px 16px;margin-top:12px}
.notice dt{color:var(--sub);font-size:13px}.notice dd{margin:0 0 8px}.warn{border-color:#fbb315}
.chart{background:var(--card);border:1px solid var(--line);border-radius:12px;padding:8px;overflow-x:auto}
.chart svg{display:block;max-width:100%;height:auto}.dk{display:none}
@media(prefers-color-scheme:dark){.lt{display:none}.dk{display:block}}
table{width:100%;border-collapse:collapse;background:var(--card);border:1px solid var(--line);border-radius:12px;overflow:hidden;font-size:14px}
th,td{text-align:left;padding:8px 10px;border-bottom:1px solid var(--line);vertical-align:top}th{color:var(--sub);font-weight:600}
tr:last-child td{border-bottom:0}.tw{overflow-x:auto}footer{color:var(--sub);font-size:13px;margin-top:28px}
"""


def badge(v):
    return f'<span class="dot" style="background:{FILL.get(v, "#9c9c9c")}"></span>{LABEL[v]}'


def render_page(checks, events, now):
    valid = [c for c in checks if c["status"] != "error"]
    cur, last = (valid[-1] if valid else None), (checks[-1] if checks else None)
    h = escape
    o = ['<!doctype html><html lang="en"><head><meta charset="utf-8">',
         '<meta name="viewport" content="width=device-width,initial-scale=1">',
         '<meta http-equiv="refresh" content="900">',
         f'<title>Heating monitor: {" and ".join(BLOCKS)}</title><style>{PAGE_CSS}</style></head><body><main>',
         f'<h1>Heating monitor: blocks {" and ".join(BLOCKS)}</h1>',
         '<p class="sub">' + " · ".join(f"{b} Str. {h(s)}" for b, s in BLOCKS.items()) +
         f' · Sector {SECTOR} · Punct termic {h(POINT)} · source <a href="{URL}">CMTEB</a></p>']
    if cur:
        o.append('<div class="cards">'
                 f'<div class="card"><div class="k">Heating</div><div class="v">{badge(cur["heating"])}</div></div>'
                 f'<div class="card"><div class="k">Hot water</div><div class="v">{badge(cur["hot_water"])}</div></div>'
                 f'<div class="card"><div class="k">Last successful check</div><div class="v">{nice(cur["checked_at_local"])}</div></div></div>')
        if cur["status"] != "ok":
            o.append('<dl class="notice">' + "".join(f"<dt>{k}</dt><dd>{h(v) or '–'}</dd>" for k, v in (
                ("CMTEB status", cur["agent"]), ("Cause", cur["cause"]),
                ("Estimated restart", cur["restart_estimate"]), ("Blocks listed", cur["blocks_listed"]),
                ("This notice first seen", nice(events[-1]["from"])))) + "</dl>")
    else:
        o.append('<p class="notice">No successful check yet.</p>')
    if last and last["status"] == "error":
        o.append(f'<p class="notice warn">The latest check ({nice(last["checked_at_local"])}) failed, so the status above may be out of date.</p>')
    o += [f"<h2>Last {DAYS} days, hour by hour</h2>",
          f'<div class="chart"><div class="lt">{heatmap(checks, "light", now)}</div><div class="dk">{heatmap(checks, "dark", now)}</div></div>',
          "<h2>Checks with a problem</h2><div class=\"tw\"><table><tr><th></th><th>24 hours</th><th>7 days</th><th>30 days</th></tr>"]
    for svc, name in (("heating", "Heating"), ("hot_water", "Hot water")):
        o.append(f"<tr><td>{name}</td>" + "".join(f"<td>{share(checks, svc, now - timedelta(days=d))}</td>" for d in (1, 7, 30)) + "</tr>")
    o += ["</table></div><h2>Events</h2><div class=\"tw\"><table><tr><th>From</th><th>Until</th><th>Heating</th><th>Hot water</th><th>Cause</th><th>Estimated restart</th></tr>"]
    for e in reversed(events[-30:]):
        o.append(f"<tr><td>{nice(e['from'])}</td><td>{nice(e['until'])}</td><td>{badge(e['heating'])}</td>"
                 f"<td>{badge(e['hot_water'])}</td><td>{h(e['cause']) or '–'}</td><td>{h(e['restart_estimate']) or '–'}</td></tr>")
    o += ["</table></div>",
          f"<footer>Checked hourly against CMTEB's published notices; green means no problem is listed, not a measurement. "
          f"Times are Bucharest time. Page generated {now:%d %b %Y %H:%M} and reloads every 15 minutes.</footer></main></body></html>"]
    (ROOT / "site").mkdir(exist_ok=True)
    (ROOT / "site" / "index.html").write_text("\n".join(o), encoding="utf-8")


def main():
    a = argparse.ArgumentParser()
    a.add_argument("--render", action="store_true")
    a.add_argument("--html")
    a = a.parse_args()
    failed = False
    if not a.render:
        now = datetime.now(timezone.utc).replace(microsecond=0)
        rec = dict.fromkeys(FIELDS, "")
        try:
            rec.update(parse(Path(a.html).read_text(encoding="utf-8") if a.html else fetch()))
        except Exception as e:
            failed = True
            rec.update(status="error", error=f"{type(e).__name__}: {e}"[:300])
        rec.update(checked_at_utc=now.isoformat(), checked_at_local=now.astimezone(TZ).isoformat())
        append(rec)
        print(json.dumps(rec, ensure_ascii=False, indent=1))
    render(load())
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
