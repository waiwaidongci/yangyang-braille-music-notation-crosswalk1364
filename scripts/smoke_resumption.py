"""Manual end-to-end smoke for the resumption feature (not part of the suite)."""
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, "/workspace")

from service.application import Application
from service.domain import workflow

tmp = tempfile.mkdtemp(prefix="ro-smoke-")
app = Application(Path(tmp) / "smoke.db", workflow.configure, workflow.ACTIONS,
                  workflow.REPLAY_ACTIONS, workflow.READ_ACTIONS)


def call(action, data, request_id=None):
    result, replayed = app.dispatch(action, data, request_id)
    print(f"\n=== {action} replayed={replayed}")
    return result


# ---- Build the four-edition Spanish ⠙ history ---------------------------
def stage_edition(edition, entries):
    return call("stage-music-crosswalk", {"edition": edition, "source": "smoke", "entries": entries})


def publish(edition, expected):
    return call("publish-music-notation", {"edition": edition, "expected_generation": expected})


stage_edition("hist-1", [
    {"id": "es-note-d", "revision": 1, "scope": "spanish-score", "context": "pitch",
     "language": "es", "cells": "⠙", "label": "nota re", "music": "pitch-d", "table": "t"},
    {"id": "es-note-e", "revision": 1, "scope": "spanish-score", "context": "pitch",
     "language": "es", "cells": "⠙", "label": "nota mi", "music": "pitch-e", "table": "t"},
])
publish("hist-1", 0)
call("check-notation-round-trips", {"scope": "spanish-score"})

for i, (eid, cells, music, label) in enumerate([
        ("hist-2", "⠋", "pitch-f", "nota fa"),
        ("hist-3", "⠛", "pitch-g", "nota sol"),
        ("hist-4", "⠟", "pitch-a", "nota la")], start=2):
    stage_edition(eid, [
        {"id": f"es-note-{music}", "revision": 1, "scope": "spanish-score", "context": "pitch",
         "language": "es", "cells": cells, "label": label, "music": music, "table": "t"}])
    publish(eid, i - 1)
    call("check-notation-round-trips", {"scope": "spanish-score"})

rec = call("track-recurring-findings", {"scope": "spanish-score"})
obs = rec["observations"][0]
print("EPISODES:", json.dumps(obs["episodes"], ensure_ascii=False))
assert obs["episode_count"] == 1, obs
assert obs["occurrences"] == 1
assert obs["unresolved"] is True
assert obs["episodes"][0]["start_generation"] == 1
assert obs["episodes"][0]["end_generation"] == 4
assert obs["episodes"][0]["missed_generations"] == []

eps = call("read-doubt-episodes", {"scope": "spanish-score"})
print("episode identities:", [(i["location"], i["episode_count"], i["still_unresolved"]) for i in eps["identities"]])

# ---- Canonical 24 vs 8+8 frontier on a single critical today slot ----------
canon = {
    "order_id": "RO-CANON-1",
    "scope": "spanish-score",
    "today": "2026-12-11",
    "days": ["2026-12-11"],
    "reveal_date": "2026-12-11",
    "letters": {"A": ["pkg-late-a"], "B": ["pkg-late-b"]},
    "packages": [
        {"package_id": "pkg-24", "revision": 2, "letters": ["A", "B"],
         "release_date": "2026-12-11",
         "clears": [{"location": "es/pitch/cells/⠙", "meaning": "pitch-d"}]},
        {"package_id": "pkg-8", "revision": 2, "letters": ["A", "B"],
         "release_date": "2026-12-11",
         "clears": [{"location": "es/pitch/cells/⠋", "meaning": "pitch-f"}]},
        {"package_id": "pkg-late-a", "revision": 3, "letters": ["A"],
         "release_date": "2026-12-11",
         "clears": [{"location": "es/duration/cells/⠃", "meaning": "dur-quarter"}]},
        {"package_id": "pkg-late-b", "revision": 3, "letters": ["B"],
         "release_date": "2026-12-11",
         "clears": [{"location": "es/duration/cells/⠉", "meaning": "dur-half"}]},
    ],
    "classes": [
        {"class_id": "c24", "students": 24, "start_date": "2026-12-11", "end_date": "2026-12-11",
         "suspended_editions": [1, 2, 3, 4],
         "spots": [{"position": "pitch", "language": "es", "cells": "⠙", "max_encounters": 1}]},
        {"class_id": "c8a", "students": 8, "start_date": "2026-12-11", "end_date": "2026-12-11",
         "suspended_editions": [1, 2, 3, 4],
         "spots": [{"position": "pitch", "language": "es", "cells": "⠋", "max_encounters": 1}]},
        {"class_id": "c8b", "students": 8, "start_date": "2026-12-11", "end_date": "2026-12-11",
         "suspended_editions": [1, 2, 3, 4],
         "spots": [{"position": "pitch", "language": "es", "cells": "⠋", "max_encounters": 1}]},
    ],
    "prefer": "students",
}
order = call("issue-resumption-order", canon)
print("FRONTIER:", [(c["key"], c["class_ids"]) for c in order["frontier"]])
print("SIGNED:", order["signed_key"], order["signed_class_ids"], order["class_count"], order["student_count"])
for combo in order["frontier"]:
    print(" evidence", combo["key"], combo["daily_packages"])
assert {c["key"] for c in order["frontier"]} == {"classes=1,students=24", "classes=2,students=16"}
assert order["class_count"] == 1 and order["student_count"] == 24

# ---- Lifecycle order: 5 days, reveal tomorrow, explicitly sign c24 ---------
life = dict(canon)
life.update({
    "order_id": "RO-LIFE-1",
    "days": ["2026-12-11", "2026-12-12", "2026-12-13", "2026-12-14", "2026-12-15"],
    "reveal_date": "2026-12-12",
    "choose": ["c24"],
    "classes": [c for c in canon["classes"] if c["class_id"] == "c24"],
})
life_order = call("issue-resumption-order", life)
print("\nLIFE signed plans A:", life_order["daily_packages"]["A"])
print("LIFE signed plans B:", life_order["daily_packages"]["B"])
assert life_order["daily_packages"]["A"][0] == "pkg-24"
assert life_order["daily_packages"]["A"][:1] == life_order["daily_packages"]["B"][:1]

print_payload = {"order_id": "RO-LIFE-1", "package_id": "pkg-24", "day_index": 0,
                 "operator": "clerk-1"}
printed = call("print-correction-package", print_payload, "print-key-1")
print("PRINT ok:", printed["reconciliation"]["ok"], printed["reconciliation"]["mismatches"])
assert printed["created"] is True and printed["reconciliation"]["ok"]
retry_body, retry_replayed = app.dispatch("print-correction-package", print_payload, "print-key-1")
print("RETRY receipt replayed:", retry_replayed)
assert retry_replayed is True and retry_body["created"] is True
again = app.dispatch("print-correction-package",
                     {"order_id": "RO-LIFE-1", "package_id": "pkg-24", "day_index": 0})[0]
assert again["already_printed"] is True

got = call("read-resumption-order", {"order_id": "RO-LIFE-1"})
print("next printable:", json.dumps(got["next_printable"], ensure_ascii=False))
print("table gen:", got["table_generation"])

reading = call("record-class-reading", {
    "order_id": "RO-LIFE-1", "class_id": "c24", "date": "2026-12-12",
    "spot": {"position": "pitch", "language": "es", "cells": "⠙"},
    "meaning": "pitch-d", "teacher": "teacher-ruiz"})
print("pin preservation:", reading["pin_preservation"])
assert reading["pin_preservation"]["preserved_under_both"]

revealed = call("reveal-correction-letter", {"order_id": "RO-LIFE-1", "letter": "A"})
rp = revealed["remaining_plan"]
print("remaining:", rp["daily_packages"], "continued:", rp["continued_class_ids"],
      "closed:", rp["closed_early"], "pin:", rp["pin_checks"])
assert rp["continued_class_ids"] == ["c24"] and not rp["closed_early"]

# Same letter reveal is idempotent; other letter conflicts.
call("reveal-correction-letter", {"order_id": "RO-LIFE-1", "letter": "A"})
try:
    call("reveal-correction-letter", {"order_id": "RO-LIFE-1", "letter": "B"})
except Exception as exc:
    print("conflict as expected:", getattr(exc, "code", exc))

# Teacher still sees original two arrangements via the same number.
teacher_view = call("read-resumption-order", {"order_id": "RO-LIFE-1"})
assert teacher_view["original_plans"]["A"][0]["package_id"] == "pkg-24"
print("\nSMOKE OK; db at", tmp)
