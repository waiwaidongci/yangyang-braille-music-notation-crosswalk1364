"""P95 check for the default Application construction (IMMEDIATE tx reads)."""
import sys, tempfile, threading, time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, "/workspace")
from service.application import Application
from service.domain import workflow

tmp = tempfile.mkdtemp(prefix="ro-perf-default-")
app = Application(Path(tmp) / "p.db", workflow.configure, workflow.ACTIONS, workflow.REPLAY_ACTIONS)

cells = [chr(0x2801 + i) for i in range(24)]
locs = [f"es/pitch/cells/{c}" for c in cells]
packages = [{"package_id": f"pkg{i}", "revision": i + 1, "letters": ["A", "B"],
             "release_date": "2026-12-11",
             "clears": [{"location": loc, "meaning": f"m{j}"} for j, loc in enumerate(locs)]}
            for i in range(6)]
classes = [{"class_id": f"c{i}", "students": 8 + i, "start_date": "2026-12-11",
            "end_date": "2026-12-15", "suspended_editions": [1, 2, 3, 4, 5],
            "spots": [{"position": "pitch", "language": "es", "cells": cells[i * 4 + s],
                       "max_encounters": 4} for s in range(4)]} for i in range(6)]
payload = {"order_id": "RO-PERF-DEFAULT", "scope": "spanish-score", "today": "2026-12-11",
           "days": ["2026-12-11", "2026-12-12", "2026-12-13", "2026-12-14", "2026-12-15"],
           "reveal_date": "2026-12-13",
           "letters": {"A": [f"pkg{i}" for i in range(6)], "B": [f"pkg{i}" for i in range(6)]},
           "packages": packages, "classes": classes, "prefer": "classes"}
order = app.dispatch("issue-resumption-order", payload)[0]
signed = order["daily_packages"]["A"]
stop = threading.Event()


def printer():
    time.sleep(0.005)
    for d, pid in enumerate(signed[:2]):
        try:
            app.dispatch("print-correction-package",
                          {"order_id": "RO-PERF-DEFAULT", "package_id": pid, "day_index": d})
        except Exception:
            pass
        time.sleep(0.004)
    for _ in range(8):
        if stop.is_set():
            break
        try:
            app.dispatch("print-correction-package",
                          {"order_id": "RO-PERF-DEFAULT", "package_id": signed[0], "day_index": 0})
        except Exception:
            pass
        time.sleep(0.002)


pt = threading.Thread(target=printer, daemon=True)
pt.start()
lat = []
lock = threading.Lock()


def reader():
    for _ in range(20):
        t0 = time.perf_counter()
        doc = app.dispatch("read-resumption-order", {"order_id": "RO-PERF-DEFAULT"})[0]
        dt = time.perf_counter() - t0
        assert doc["order_id"] == "RO-PERF-DEFAULT"
        with lock:
            lat.append(dt)
        app.dispatch("trace-braille-music-symbol",
                     {"scope": "spanish-score", "context": "pitch", "source_language": "es",
                      "target_language": "es", "cells": "⠙"})


with ThreadPoolExecutor(max_workers=2) as pool:
    list(pool.map(lambda _: reader(), range(2)))
stop.set()
pt.join(2)
lat.sort()
p95 = lat[int(round(0.95 * len(lat))) - 1]
print(f"default-app 40 reads: p50={lat[20]*1000:.2f}ms p95={p95*1000:.2f}ms max={max(lat)*1000:.2f}ms")
assert p95 <= 0.080
print("DEFAULT APP PERF OK")
