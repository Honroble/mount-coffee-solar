"""
Fill gaps inside the 1-minute data files from the logger (read-only download, the same as the collector).

The collector only appends minutes after the last one saved, so a gap in the middle of a file (for example when the
portal refused connections from 12:45 to 13:41 GMT on 23 Nov 2026 and only some files caught up) stays there. This
finds missing minutes in each file for the given days, downloads just those spans from the logger (it keeps a few
weeks), and merges them in time order. Columns are taken from each file's own header; nothing is ever written to
the logger, and command channels are never requested.

  python live\\fill_gaps.py --date 2026-11-23            # all five files for that day
  python live\\fill_gaps.py --date 2026-11-23 --files grid inv ctrl
  python live\\fill_gaps.py --date 2026-11-23 --dry-run  # list the gaps, download nothing
  python live\\fill_gaps.py                               # yesterday and today
  python live\\fill_gaps.py --auto                        # as run by alerts.py (hourly): the last 7 days; skips spans
                                                          #   already tried twice
"""
import json
import argparse
import csv
import os
import re
import time
import sys
from datetime import datetime, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from portal_collector import Portal, load_config, load_extra, parse_csv, file_channels, download_local  # noqa: E402

FILES = ["iv2", "iv1", "grid", "ctrl", "inv"]
MIN_GAP = 2            # hourly (--auto) run: download a span only when 2+ minutes are missing in a row
CHUNK_H = 3            # longest span per download
# The logger returns the minutes AFTER the window start, up to and including the end, and loses the minutes up
# to the next 3-hour mark when a window starts just before one (probe_boundary.py, 7 Dec). So every download
# starts exactly on a 3-hour mark (00:00, 03:00 ...) and pieces follow on without gaps.


def block_start(t):
    """The 3-hour mark at or before t."""
    return t.replace(hour=t.hour - t.hour % CHUNK_H, minute=0, second=0, microsecond=0)


def group_of(prefix):
    if prefix in ("iv1", "iv2"):
        return prefix
    for (fname, group) in load_extra():
        if fname == prefix:
            return group
    return None


def read_rows(path):
    with open(path, encoding="latin-1", newline="") as fh:
        rows = list(csv.reader(fh, delimiter=";"))
    return rows[0], rows[1], rows[2:]


def stamp(r):
    try:
        return datetime.strptime(r[0] + " " + r[1], "%d.%m.%Y %H:%M:%S")
    except Exception:
        return None


def find_gaps(day, body, now=None, min_gap=MIN_GAP):
    """Missing spans (exclusive ends) in the day, including before the first and after the last saved minute.
    The end of today stops 5 minutes before now (the collector is still appending there)."""
    start = datetime(day.year, day.month, day.day) - timedelta(minutes=1)
    end = start + timedelta(days=1, minutes=1)
    now = now or datetime.now(timezone.utc).replace(tzinfo=None)
    if end > now:
        end = now - timedelta(minutes=5)
    have = sorted({s.replace(second=0) for s in (stamp(r) for r in body) if s and s.date() == day})
    have = [start] + [t for t in have if start < t < end] + [end]
    if end <= start:
        return []
    gaps, prev = [], have[0]
    for t in have[1:]:
        if (t - prev).total_seconds() / 60 > min_gap:
            gaps.append((prev, t))
        prev = t
    return gaps


def nearest_file(live, prefix, day):
    best = None
    for f in os.listdir(live):
        m = re.fullmatch(prefix + r"_live_(\d{8})\.csv", f)
        if m:
            d = abs((datetime.strptime(m.group(1), "%Y%m%d").date() - day).days)
            if best is None or d < best[0]:
                best = (d, os.path.join(live, f))
    return best[1] if best else None


import requests  # noqa: E402

NETWORK_ERRORS = (requests.exceptions.ConnectionError, requests.exceptions.Timeout, OSError)


def retry(fn, tries=3, wait_s=20):
    """The PC's connection to the portal drops for a minute at a time: try again before giving up."""
    for i in range(tries):
        try:
            return fn()
        except NETWORK_ERRORS:
            if i == tries - 1:
                raise
            time.sleep(wait_s)


def stop_offline(e, tried, a, sp):
    print(f"\nCannot reach the Gantner portal ({type(e).__name__}). Nothing more can be fetched now.")
    print("Check the PC's internet connection, then run the same command again - it carries on where it stopped.")
    if a.auto:
        with open(sp, "w", encoding="utf-8") as fh:
            json.dump(tried, fh, indent=1)
    sys.exit(3)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default=os.path.join(HERE, "config.json"))
    ap.add_argument("--date", action="append", help="YYYY-MM-DD (repeatable); default yesterday and today")
    ap.add_argument("--files", nargs="+", default=FILES, choices=FILES)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--auto", action="store_true", help="remember tried spans; give up on a span after 2 tries")
    ap.add_argument("--min-gap", type=int, default=None,
                    help="fetch a span only when more than this many minutes apart (default: 2 for --auto, 1 by hand, so single missing minutes are filled)")
    a = ap.parse_args()
    cfg = load_config(a.config)
    live = cfg["live_dir"]
    today = datetime.now(timezone.utc).replace(tzinfo=None).date()
    back = 7 if a.auto else 1        # the hourly run looks back a week, so days missed while the PC was off are filled
    days = ([datetime.strptime(d, "%Y-%m-%d").date() for d in a.date] if a.date
            else [today - timedelta(days=i) for i in range(0, back + 1)])   # newest first
    sp = os.path.join(live, "fill_gaps_state.json")
    try:
        tried = json.load(open(sp, encoding="utf-8")) if a.auto else {}
    except Exception:
        tried = {}
    p = None
    budget = 15 if a.auto else 10 ** 6   # downloads per hourly run (alerts.py has a time limit); the rest next hour
    for day in days:
        for prefix in a.files:
            path = os.path.join(live, f"{prefix}_live_{day:%Y%m%d}.csv")
            template = path
            if not os.path.exists(path):
                template = nearest_file(live, prefix, day)      # same channels as the nearest day's file
                if not template:
                    print(f"{prefix} {day}: no file, and no other {prefix} file to copy the channel list from")
                    continue
                print(f"{prefix} {day}: no file - will create it with the channels of {os.path.basename(template)}")
            head, units, body = read_rows(template)
            if template != path:
                body = []
            gaps = find_gaps(day, body, min_gap=a.min_gap if a.min_gap is not None else (MIN_GAP if a.auto else 1))
            if a.auto:
                gaps = [g for g in gaps if tried.get(f"{prefix} {g[0]:%Y-%m-%d %H:%M}-{g[1]:%H:%M}", 0) < 2]
            if not gaps:
                print(f"{prefix} {day}: no gaps")
                continue
            span = ", ".join(f"{a0:%H:%M}-{b0:%H:%M}" for a0, b0 in gaps)
            print(f"{prefix} {day}: {len(gaps)} gap(s): {span}")
            if a.dry_run:
                continue
            group = group_of(prefix)
            chans = [c for c in (file_channels(template) or []) if not re.search(r"cmd|Execute|select|Cancel|operation", c, re.I)]
            if not group or not chans:
                print(f"  skipped: no logger group/channels for {prefix}")
                continue
            if p is None:
                p = Portal(cfg)
                try:
                    retry(p.ensure)
                except Exception as e:
                    stop_offline(e, tried, a, sp)
            seen = {stamp(r) for r in body}
            added = []
            for g0, g1 in gaps:
                k = f"{prefix} {g0:%Y-%m-%d %H:%M}-{g1:%H:%M}"
                tried[k] = tried.get(k, 0) + 1
                t = block_start(g0)                       # the first missing minute is g0 + 1, after t
                last = g1 - timedelta(minutes=1)          # the last missing minute
                while t < last:
                    if budget <= 0:
                        print("  download budget for this run used up; the rest is fetched next run")
                        tried[k] -= 1                     # not a real try
                        break
                    budget -= 1
                    t2 = min(last, t + timedelta(hours=CHUNK_H))
                    try:
                        header, rows = parse_csv(retry(lambda: p.download(group, chans, t, t2) if prefix in ("iv1", "iv2")
                                                       else download_local(p, prefix, group, chans, t, t2)))
                    except NETWORK_ERRORS as e:            # the portal is unreachable: stop, this was not a real try
                        tried[k] -= 1
                        stop_offline(e, tried, a, sp)
                    except Exception as e:
                        print(f"  {t:%H:%M}-{t2:%H:%M}: download failed ({str(e)[:120]})")
                        t = t2
                        continue
                    idx = {n: i for i, n in enumerate(header)}
                    for r in rows:
                        s = stamp(r)
                        if not s or s in seen or not (g0 < s < g1):
                            continue
                        vals = [(r[idx[c]] if c in idx and idx[c] < len(r) else "") for c in head[3:]]
                        if not any(v.strip() for v in vals):
                            continue
                        added.append([r[0], r[1], "+0000"] + vals)
                        seen.add(s)
                    t = t2
            if not added:
                if budget > 0:
                    print("  nothing new from the logger (it may no longer hold those minutes)")
                continue
            body = read_rows(path)[2] if os.path.exists(path) else []   # re-read: the collector may have appended
            have = {stamp(r) for r in body}
            merged = sorted(body + [r for r in added if stamp(r) not in have], key=lambda r: stamp(r) or datetime.min)
            tmp = path + ".tmp"
            with open(tmp, "w", newline="", encoding="latin-1", errors="replace") as fh:
                w = csv.writer(fh, delimiter=";")
                w.writerow(head)
                w.writerow(units)
                w.writerows(merged)
            os.replace(tmp, path)
            print(f"  added {len(added)} minutes")
    if a.auto and not a.dry_run:
        cutoff = (datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=10)).strftime("%Y-%m-%d")
        with open(sp, "w", encoding="utf-8") as fh:
            json.dump({k: v for k, v in tried.items() if k.split(" ")[1] >= cutoff}, fh)
    if p is not None:
        try:
            p.save()
        except Exception:
            pass


if __name__ == "__main__":
    import threading
    _stop = threading.Timer(900, lambda: os._exit(3))   # never hang (the collector's tasks share the portal session)
    _stop.daemon = True
    _stop.start()
    main()
