import json, sys, tempfile
from pathlib import Path
sys.path.insert(0, "/workspace")
from service.application import Application
from service.domain import workflow, resumption

tmp = tempfile.mkdtemp(prefix="ro-dbg-")
app = Application(Path(tmp)/"d.db", workflow.configure, workflow.ACTIONS,
                  workflow.REPLAY_ACTIONS, workflow.READ_ACTIONS)

def call(a, d, k=None):
    return app.dispatch(a, d, k)[0]

# minimal history
for ed, entries, exp in [
    ("h1", [{"id":"d","revision":1,"scope":"s","context":"pitch","language":"es","cells":"⠙","label":"re","music":"pitch-d","table":"t"},
            {"id":"e","revision":1,"scope":"s","context":"pitch","language":"es","cells":"⠙","label":"mi","music":"pitch-e","table":"t"}], 0),
    ("h2", [{"id":"f","revision":1,"scope":"s","context":"pitch","language":"es","cells":"⠋","label":"fa","music":"pitch-f","table":"t"}], 1)]:
    call("stage-music-crosswalk", {"edition": ed, "source":"x", "entries": entries})
    call("publish-music-notation", {"edition": ed, "expected_generation": exp})

life = {
 "order_id":"RO-DBG","scope":"s","today":"2026-12-11",
 "days":["2026-12-11","2026-12-12","2026-12-13","2026-12-14","2026-12-15"],
 "reveal_date":"2026-12-12","letters":{"A":["pa"],"B":["pb"]},
 "packages":[
   {"package_id":"p24","revision":2,"letters":["A","B"],"release_date":"2026-12-11",
    "clears":[{"location":"es/pitch/cells/⠙","meaning":"pitch-d"}]},
   {"package_id":"pa","revision":3,"letters":["A"],"release_date":"2026-12-12",
    "clears":[{"location":"es/duration/cells/⠃","meaning":"q"}]},
   {"package_id":"pb","revision":3,"letters":["B"],"release_date":"2026-12-12",
    "clears":[{"location":"es/duration/cells/⠉","meaning":"h"}]}],
 "classes":[{"class_id":"c24","students":24,"start_date":"2026-12-11","end_date":"2026-12-11",
   "suspended_editions":[1,2],"spots":[{"position":"pitch","language":"es","cells":"⠙","max_encounters":1}]}],
 "choose":["c24"]}
o = call("issue-resumption-order", life)
print("signed A:", o["daily_packages"]["A"])
call("print-correction-package", {"order_id":"RO-DBG","package_id":"p24","day_index":0})
call("record-class-reading", {"order_id":"RO-DBG","class_id":"c24","date":"2026-12-11",
  "spot":{"position":"pitch","language":"es","cells":"⠙"},"meaning":"pitch-d"})

with app.storage.connection() as db:
    row = resumption._load_order(db, "RO-DBG")
    spec = resumption._spec_from_row(row)
    decision = json.loads(row["decision"])
    prints = resumption._prints(db, "RO-DBG")
    print("prints:", prints)
    seqs = resumption.enumerate_schedules(spec, "A")
    print("num A schedules:", len(seqs))
    printed = {p["day_index"]: p["package_id"] for p in prints}
    consistent = [s for s in seqs if all(s[d]==pid for d,pid in printed.items())]
    print("consistent:", consistent[:5], "count", len(consistent))
    try:
        rem = resumption._compute_remaining(db, row, spec, decision, "A")
        print("remaining:", rem["daily_packages"], rem["continued_class_ids"], rem["closed_early"])
    except Exception as ex:
        import traceback; traceback.print_exc()
