"""Read-only test: which download windows return the 03:00 minute of 6 Dec from the logger?
Downloads a few minutes of grid data several ways and prints the minutes each returns. Writes nothing.
  python live\\probe_boundary.py"""
import os, sys
from datetime import datetime, timedelta
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from portal_collector import Portal, load_config, parse_csv, file_channels   # noqa: E402
from fill_gaps import group_of                                             # noqa: E402

cfg = load_config(os.path.join(HERE, "config.json"))
f = os.path.join(cfg["live_dir"], "grid_live_20261206.csv")
chans = [c for c in file_channels(f) if "Active power" in c][:3]
p = Portal(cfg); p.ensure()
T = datetime(2026, 12, 6, 3, 0)
tests = [("02:57-03:03 (across the hour)", T - timedelta(minutes=3), T + timedelta(minutes=3)),
         ("03:00-03:05 (starts on it)", T, T + timedelta(minutes=5)),
         ("02:55-03:00 (ends on it)", T - timedelta(minutes=5), T),
         ("02:55-03:01", T - timedelta(minutes=5), T + timedelta(minutes=1)),
         ("02:00-04:00 (2 h across)", T - timedelta(hours=1), T + timedelta(hours=1)),
         ("02:15-05:15 (3 h across, like Friday)", T - timedelta(minutes=45), T + timedelta(hours=2, minutes=15))]
for name, a, b in tests:
    try:
        head, rows = parse_csv(p.download(group_of("grid"), chans, a, b))
        mins = [r[1][:5] for r in rows if len(r) > 1]
        near = [m for m in mins if "02:5" <= m <= "03:0"]
        print(f"{name:40s} {len(rows):4d} rows | 03:00 {'YES' if '03:00' in mins else 'no '} | {' '.join(near)}")
    except Exception as e:
        print(f"{name:40s} failed: {str(e)[:100]}")
