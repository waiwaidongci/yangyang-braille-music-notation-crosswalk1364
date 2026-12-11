"""Regression tests for episode tracking and the class resumption workflow."""
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPConnection
from pathlib import Path
import json
import statistics
import threading
import time
import unittest
from tempfile import TemporaryDirectory

from service.application import Application
from service.domain import workflow
from service.errors import ServiceError
from service.http_api import ApiServer


SPANISH_SCOPE = "spanish-score"
D_LOCATION = "es/pitch/cells/⠙"
E_LOCATION = "es/pitch/cells/⠑"


def make_app(directory, name="resumption.db", read_actions=True):
    path = Path(directory) / name
    return Application(path, workflow.configure, workflow.ACTIONS,
                       workflow.REPLAY_ACTIONS,
                       workflow.READ_ACTIONS if read_actions else None)


def spanish_row(entity, revision, cells, label, music, context="pitch", language="es"):
    return {"id": entity, "revision": revision, "scope": SPANISH_SCOPE, "context": context,
            "language": language, "cells": cells, "label": label, "music": music,
            "table": "Music circle table in Spanish"}


def build_four_edition_history(app, scope=SPANISH_SCOPE, check_each=True):
    """Four consecutive editions where es ⠙ keeps mapping to ré and mi."""
    app.dispatch("stage-music-crosswalk", {"edition": "hist-1", "source": "snapshot", "entries": [
        spanish_row("es-note-d", 1, "⠙", "nota re", "pitch-d"),
        spanish_row("es-note-e", 1, "⠙", "nota mi", "pitch-e")]})
    app.dispatch("publish-music-notation", {"edition": "hist-1", "expected_generation": 0})
    if check_each:
        app.dispatch("check-notation-round-trips", {"scope": scope})
    fillers = [("hist-2", "⠋", "pitch-f", "nota fa"),
               ("hist-3", "⠛", "pitch-g", "nota sol"),
               ("hist-4", "⠟", "pitch-a", "nota la")]
    for index, (edition, cells, music, label) in enumerate(fillers, start=2):
        app.dispatch("stage-music-crosswalk", {"edition": edition, "source": "snapshot", "entries": [
            spanish_row(f"es-note-{music}", 1, cells, label, music)]})
        app.dispatch("publish-music-notation", {"edition": edition, "expected_generation": index - 1})
        if check_each:
            app.dispatch("check-notation-round-trips", {"scope": scope})


def canonical_order_payload(order_id="RO-CANON", **overrides):
    """The narrative's 24-student vs two 8-student trade-off on one slot."""
    payload = {
        "order_id": order_id,
        "scope": SPANISH_SCOPE,
        "today": "2026-12-11",
        "days": ["2026-12-11"],
        "reveal_date": "2026-12-11",
        "letters": {"A": ["pkg-late-a"], "B": ["pkg-late-b"]},
        "packages": [
            {"package_id": "pkg-24", "revision": 2, "letters": ["A", "B"],
             "release_date": "2026-12-11",
             "clears": [{"location": D_LOCATION, "meaning": "pitch-d"}]},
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
            {"class_id": "c24", "students": 24, "start_date": "2026-12-11",
             "end_date": "2026-12-11", "suspended_editions": [1, 2, 3, 4],
             "spots": [{"position": "pitch", "language": "es", "cells": "⠙",
                        "max_encounters": 1}]},
            {"class_id": "c8a", "students": 8, "start_date": "2026-12-11",
             "end_date": "2026-12-11", "suspended_editions": [1, 2, 3, 4],
             "spots": [{"position": "pitch", "language": "es", "cells": "⠋",
                        "max_encounters": 1}]},
            {"class_id": "c8b", "students": 8, "start_date": "2026-12-11",
             "end_date": "2026-12-11", "suspended_editions": [1, 2, 3, 4],
             "spots": [{"position": "pitch", "language": "es", "cells": "⠋",
                        "max_encounters": 1}]},
        ],
        "prefer": "students",
    }
    payload.update(overrides)
    return payload


class DoubtEpisodeTracking(unittest.TestCase):
    def setUp(self):
        self.folder = TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.app = make_app(self.folder.name)

    def test_four_consecutive_mixed_editions_are_one_episode(self):
        build_four_edition_history(self.app)
        tracked = self.app.dispatch("track-recurring-findings", {"scope": SPANISH_SCOPE})[0]
        self.assertEqual(tracked["report_count"], 4)
        observation = tracked["observations"][0]
        self.assertEqual(observation["location"], D_LOCATION)
        # The bug reported four occurrences; the fix reports one episode.
        self.assertEqual(observation["occurrences"], 1)
        self.assertEqual(observation["episode_count"], 1)
        self.assertEqual(observation["edition_occurrences"], 4)
        self.assertTrue(observation["unresolved"])
        self.assertFalse(observation["recurred"])
        episode = observation["episodes"][0]
        self.assertEqual((episode["start_generation"], episode["end_generation"]), (1, 4))
        self.assertEqual(episode["start_edition"], "hist-1")
        self.assertEqual(episode["end_edition"], "hist-4")
        self.assertEqual(episode["status"], "ongoing")
        self.assertEqual(episode["checked_generations"], [1, 2, 3, 4])
        # Identity carries scope/language/position/symbol coordinates.
        self.assertEqual(observation["identity"]["scope"], SPANISH_SCOPE)
        self.assertEqual(observation["identity"]["language"], "es")
        self.assertEqual(observation["identity"]["context"], "pitch")
        self.assertEqual(observation["identity"]["key_kind"], "cells")
        self.assertEqual(observation["identity"]["value"], "⠙")

    def test_clear_edition_between_collisions_starts_recurrence(self):
        build_four_edition_history(self.app)
        # Edition 5 clears ⠙ by moving "nota mi" to ⠑ (revision fence 2).
        self.app.dispatch("stage-music-crosswalk", {"edition": "hist-5-clear", "source": "fix", "entries": [
            spanish_row("es-note-e", 2, "⠑", "nota mi", "pitch-e")]})
        self.app.dispatch("publish-music-notation", {"edition": "hist-5-clear", "expected_generation": 4})
        self.app.dispatch("check-notation-round-trips", {"scope": SPANISH_SCOPE})
        # Edition 6 re-introduces the ⠙ collision.
        self.app.dispatch("stage-music-crosswalk", {"edition": "hist-6-relapse", "source": "regression", "entries": [
            spanish_row("es-note-e", 3, "⠙", "nota mi", "pitch-e")]})
        self.app.dispatch("publish-music-notation", {"edition": "hist-6-relapse", "expected_generation": 5})
        self.app.dispatch("check-notation-round-trips", {"scope": SPANISH_SCOPE})

        tracked = self.app.dispatch("track-recurring-findings", {"scope": SPANISH_SCOPE})[0]
        observation = tracked["observations"][0]
        self.assertEqual(observation["episode_count"], 2)
        self.assertTrue(observation["recurred"])
        self.assertTrue(observation["unresolved"])
        first, second = observation["episodes"]
        self.assertEqual((first["start_generation"], first["end_generation"]), (1, 4))
        self.assertEqual(first["status"], "resolved")
        self.assertFalse(first["recurrence"])
        self.assertEqual((second["start_generation"], second["end_generation"]), (6, 6))
        self.assertEqual(second["status"], "ongoing")
        self.assertTrue(second["recurrence"])

        readback = self.app.dispatch("read-doubt-episodes",
                                     {"scope": SPANISH_SCOPE, "location": D_LOCATION})[0]
        identity = readback["identities"][0]
        self.assertEqual([state["generation"] for state in identity["edition_states"]
                          if state["ambiguous"]], [1, 2, 3, 4, 6])
        self.assertEqual(readback["checked_generations"], [1, 2, 3, 4, 5, 6])

    def test_missed_check_editions_still_complete_the_episode(self):
        # Only editions 1 and 4 get a proofreader report; 2 and 3 are unchecked.
        build_four_edition_history(self.app, check_each=False)
        self.app.dispatch("check-notation-round-trips",
                          {"scope": SPANISH_SCOPE, "generation": 1})
        self.app.dispatch("check-notation-round-trips",
                          {"scope": SPANISH_SCOPE, "generation": 4})
        readback = self.app.dispatch("read-doubt-episodes", {"scope": SPANISH_SCOPE})[0]
        self.assertEqual(readback["checked_generations"], [1, 4])
        identity = next(i for i in readback["identities"] if i["location"] == D_LOCATION)
        episode = identity["episodes"][0]
        self.assertEqual((episode["start_generation"], episode["end_generation"]), (1, 4))
        self.assertEqual(episode["checked_generations"], [1, 4])
        self.assertEqual(episode["missed_generations"], [2, 3])
        self.assertEqual(readback["missed_generations"], [2, 3])


class ParetoPlanner(unittest.TestCase):
    def setUp(self):
        self.folder = TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.app = make_app(self.folder.name)

    def test_canonical_tradeoff_emits_both_frontier_combos_with_print_evidence(self):
        order = self.app.dispatch("issue-resumption-order", canonical_order_payload())[0]
        combos = {(c["class_count"], c["student_count"]): c for c in order["frontier"]}
        self.assertEqual(set(combos), {(1, 24), (2, 16)})
        # Default objective saves the most students: the 24-person class.
        self.assertEqual((order["class_count"], order["student_count"]), (1, 24))
        self.assertEqual(order["signed_class_ids"], ["c24"])
        for combo in order["frontier"]:
            schedules = combo["schedules"]
            self.assertEqual(len(schedules["A"]), 1)
            self.assertEqual(len(schedules["B"]), 1)
            # Every non-dominated combination carries its own print runs.
            evidence_pids = {run["package_id"]
                             for sheet in combo["print_evidence"] for run in sheet["print_runs"]}
            self.assertTrue(evidence_pids)
            self.assertEqual(combo["daily_packages"]["A"],
                             [entry["package_id"] for entry in schedules["A"]])
        c24 = combos[(1, 24)]
        self.assertEqual(c24["daily_packages"], {"A": ["pkg-24"], "B": ["pkg-24"]})
        c8 = combos[(2, 16)]
        self.assertEqual(set(c8["class_ids"]), {"c8a", "c8b"})
        self.assertEqual(c8["daily_packages"], {"A": ["pkg-8"], "B": ["pkg-8"]})
        # The order is readable through the alias entry point.
        fetched = self.app.dispatch("get-resumption-order", {"order_id": "RO-CANON"})[0]
        self.assertEqual(fetched["order_id"], "RO-CANON")
        self.assertEqual(fetched["combinations"], order["combinations"])

    def test_explicit_class_selection_and_classes_first_default(self):
        payload = canonical_order_payload("RO-CHOOSE", choose=["c8a", "c8b"])
        order = self.app.dispatch("issue-resumption-order", payload)[0]
        self.assertEqual((order["class_count"], order["student_count"]), (2, 16))
        self.assertEqual(order["signed"]["selection_source"], "explicit")
        payload2 = canonical_order_payload("RO-CLASSES", prefer="classes")
        order2 = self.app.dispatch("issue-resumption-order", payload2)[0]
        self.assertEqual((order2["class_count"], order2["student_count"]), (2, 16))

    def test_preview_is_side_effect_free_and_shows_two_letters(self):
        payload = canonical_order_payload("RO-PREVIEW")
        preview = self.app.dispatch("preview-correction-letters", payload)[0]
        self.assertTrue(preview["preview"])
        self.assertEqual({sheet["letter"] for sheet in preview["letter_sheets"]}, {"A", "B"})
        self.assertEqual(preview["reveal_date"], "2026-12-11")
        actions = self.app.dispatch("list-resumption-orders", {})[0]["orders"]
        self.assertEqual(actions, [])
        # The same payload can then be issued.
        issued = self.app.dispatch("issue-resumption-order", payload)[0]
        self.assertTrue(issued["created"])

    def test_prefix_prints_are_identical_before_reveal(self):
        payload = canonical_order_payload("RO-PREFIX")
        payload.update({
            "days": ["2026-12-11", "2026-12-12", "2026-12-13"],
            "reveal_date": "2026-12-12",
            "choose": ["c24"],
            "classes": [c for c in payload["classes"] if c["class_id"] == "c24"],
        })
        order = self.app.dispatch("issue-resumption-order", payload)[0]
        for combo in order["frontier"]:
            prefix_a = [e["package_id"] for e in combo["schedules"]["A"][:order["reveal_index"]]]
            prefix_b = [e["package_id"] for e in combo["schedules"]["B"][:order["reveal_index"]]]
            self.assertEqual(prefix_a, prefix_b)
        self.assertEqual(order["daily_packages"]["A"][:1], ["pkg-24"])
        self.assertEqual(order["common_prefix"][0]["package_id"], "pkg-24")

    def test_tolerance_uses_episodes_not_reports(self):
        build_four_edition_history(self.app)
        payload = canonical_order_payload("RO-TOL")
        # The four-report saga is one episode; tolerance 1 admits c24.
        payload["classes"] = [{
            "class_id": "c24", "students": 24, "start_date": "2026-12-11",
            "end_date": "2026-12-11", "suspended_editions": [1, 2, 3, 4],
            "spots": [{"position": "pitch", "language": "es", "cells": "⠙",
                        "max_encounters": 1}]}]
        order = self.app.dispatch("issue-resumption-order", payload)[0]
        self.assertEqual(order["class_count"], 1)
        # Tolerance zero rejects the class even though the tracker fixed count to one.
        payload["order_id"] = "RO-TOL-STRICT"
        payload["classes"][0]["spots"][0]["max_encounters"] = 0
        with self.assertRaises(ServiceError) as caught:
            self.app.dispatch("issue-resumption-order", payload | {"choose": ["c24"]})
        self.assertEqual(caught.exception.code, "combination_not_realizable")

    def test_recurrence_exhausts_tolerance_and_class_is_not_signable(self):
        build_four_edition_history(self.app)
        for edition, entries, expected in [
                ("hist-5", [spanish_row("es-note-e", 2, "⠑", "nota mi", "pitch-e")], 4),
                ("hist-6", [spanish_row("es-note-e", 3, "⠙", "nota mi", "pitch-e")], 5)]:
            self.app.dispatch("stage-music-crosswalk", {"edition": edition, "source": "x", "entries": entries})
            self.app.dispatch("publish-music-notation", {"edition": edition, "expected_generation": expected})
            self.app.dispatch("check-notation-round-trips", {"scope": SPANISH_SCOPE})
        payload = canonical_order_payload("RO-RECUR")
        payload["packages"] = [p for p in payload["packages"] if p["package_id"] in ("pkg-24",)]
        payload["letters"] = {"A": ["pkg-24"], "B": ["pkg-24"]}
        payload["classes"] = [{
            "class_id": "c-hard", "students": 30, "start_date": "2026-12-11",
            "end_date": "2026-12-11", "suspended_editions": [1, 2, 3, 4, 5, 6],
            "spots": [{"position": "pitch", "language": "es", "cells": "⠙",
                        "max_encounters": 1}]}]
        with self.assertRaises(ServiceError) as caught:
            self.app.dispatch("issue-resumption-order", payload | {"choose": ["c-hard"]})
        self.assertEqual(caught.exception.code, "combination_not_realizable")

    def test_select_another_frontier_combo_before_printing_drives_print_schedule(self):
        self.app.dispatch("issue-resumption-order", canonical_order_payload("RO-RESELECT"))
        selected = self.app.dispatch("select-resumption-combo", {
            "order_id": "RO-RESELECT", "key": "classes=2,students=16"})[0]
        self.assertEqual(selected["class_count"], 2)
        self.assertEqual(set(selected["signed_class_ids"]), {"c8a", "c8b"})
        self.assertEqual(selected["operative_plans"]["A"][0]["package_id"], "pkg-8")
        printed = self.app.dispatch("print-correction-package", {
            "order_id": "RO-RESELECT", "package_id": "pkg-8", "day_index": 0})[0]
        self.assertTrue(printed["created"])
        self.assertTrue(printed["reconciliation"]["ok"], printed["reconciliation"]["mismatches"])
        guaranteed = {row["class_id"]: row["guaranteed"]
                      for row in printed["reconciliation"]["signed_classes"]}
        self.assertEqual(guaranteed, {"c8a": True, "c8b": True})
        # Re-selection after printing is refused.
        with self.assertRaises(ServiceError) as caught:
            self.app.dispatch("select-resumption-combo", {
                "order_id": "RO-RESELECT", "key": "classes=1,students=24"})
        self.assertEqual(caught.exception.code, "order_already_printing")

    def test_input_bounds_are_enforced(self):
        base = canonical_order_payload("RO-BOUNDS")
        too_many_classes = dict(base)
        too_many_classes["classes"] = [
            {"class_id": f"c{i}", "students": 1, "start_date": "2026-12-11",
             "end_date": "2026-12-11", "spots": [{"cells": "⠙"}]} for i in range(7)]
        with self.assertRaises(ServiceError) as caught:
            self.app.dispatch("issue-resumption-order", too_many_classes)
        self.assertEqual(caught.exception.status, 422)
        bad_date = dict(base, today="2026-13-40")
        with self.assertRaises(ServiceError):
            self.app.dispatch("issue-resumption-order", bad_date)
        conflicting = dict(base)
        self.app.dispatch("issue-resumption-order", conflicting)
        with self.assertRaises(ServiceError) as caught:
            self.app.dispatch("issue-resumption-order", dict(conflicting, scope="other-scope"))
        self.assertEqual(caught.exception.code, "order_conflict")


class OrderLifecycle(unittest.TestCase):
    def setUp(self):
        self.folder = TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.app = make_app(self.folder.name)
        build_four_edition_history(self.app)

    def _life_payload(self, order_id="RO-LIFE", choose="c24"):
        payload = canonical_order_payload(order_id)
        payload.update({
            "days": ["2026-12-11", "2026-12-12", "2026-12-13", "2026-12-14", "2026-12-15"],
            "reveal_date": "2026-12-12",
            "choose": choose,
            "classes": [c for c in payload["classes"] if c["class_id"] == "c24"],
        })
        # Make the day-0 package carry real correction rows so printing
        # publishes a translation-table generation that the read APIs see.
        payload["packages"][0]["entries"] = [
            spanish_row("en-note-d", 1, "⠙", "staff D", "pitch-d", language="en"),
            spanish_row("es-note-d", 1, "⠙", "nota re", "pitch-d"),
            spanish_row("es-note-e", 2, "⠑", "nota mi", "pitch-e"),
        ]
        payload["packages"][0]["edition"] = None
        return payload

    def test_print_reconciles_table_package_and_signed_guarantee(self):
        order = self.app.dispatch("issue-resumption-order", self._life_payload())[0]
        self.assertEqual(order["daily_packages"]["A"][0], "pkg-24")
        printed = self.app.dispatch("print-correction-package", {
            "order_id": "RO-LIFE", "package_id": "pkg-24", "day_index": 0,
            "operator": "clerk-ana"})[0]
        self.assertTrue(printed["created"])
        self.assertEqual(printed["print"]["day_index"], 0)
        self.assertGreaterEqual(printed["generation"], 5)  # four history + package publication
        reconciliation = printed["reconciliation"]
        self.assertTrue(reconciliation["ok"], reconciliation["mismatches"])
        self.assertEqual(reconciliation["translation_table"]["generation"], printed["generation"])
        self.assertTrue(all(item["matches_order"] for item in reconciliation["schedule_alignment"]))
        self.assertEqual(reconciliation["signed_classes"][0]["class_id"], "c24")
        self.assertTrue(reconciliation["signed_classes"][0]["guaranteed"])

        # The published table now resolves ⠙ uniquely through the existing API.
        trace = self.app.dispatch("trace-braille-music-symbol", {
            "scope": SPANISH_SCOPE, "context": "pitch", "source_language": "en",
            "target_language": "es", "cells": "⠙"})[0]
        self.assertEqual(trace["outcome"], "musical_symbol_resolved")
        report = self.app.dispatch("check-notation-round-trips", {"scope": SPANISH_SCOPE})[0]
        self.assertEqual(report["status"], "clear")

        # The print room can read the next printable package from the same number.
        view = self.app.dispatch("read-resumption-order", {"order_id": "RO-LIFE"})[0]
        self.assertEqual(view["prints"][0]["package_id"], "pkg-24")
        self.assertEqual(view["next_printable"]["next_day_index"], 1)
        self.assertIn(view["next_printable"]["blocked_reason"], ("idle_day", "awaiting_reveal"))

    def test_duplicate_print_is_idempotent_and_day_conflict_rejected(self):
        self.app.dispatch("issue-resumption-order", self._life_payload("RO-DUP"))
        first = self.app.dispatch("print-correction-package", {
            "order_id": "RO-DUP", "package_id": "pkg-24", "day_index": 0})[0]
        self.assertTrue(first["created"])
        repeat = self.app.dispatch("print-correction-package", {
            "order_id": "RO-DUP", "package_id": "pkg-24", "day_index": 0})[0]
        self.assertFalse(repeat["created"])
        self.assertTrue(repeat["already_printed"])
        # A different package on the same day conflicts.
        with self.assertRaises(ServiceError) as caught:
            self.app.dispatch("print-correction-package", {
                "order_id": "RO-DUP", "package_id": "pkg-8", "day_index": 0})
        self.assertEqual(caught.exception.code, "day_already_printed")
        with self.app.storage.connection() as db:
            self.assertEqual(db.execute(
                "SELECT COUNT(*) FROM package_print WHERE order_id='RO-DUP'").fetchone()[0], 1)

    def test_reading_pin_survives_both_letters_and_reveal_replans(self):
        payload = self._life_payload("RO-PIN")
        # Give letter B a benign suffix package that keeps the taught reading.
        payload["packages"].append(
            {"package_id": "pkg-b-benign", "revision": 4, "letters": ["B"],
             "release_date": "2026-12-12",
             "clears": [{"location": "es/pitch/cells/⠋", "meaning": "pitch-f"}]})
        payload["letters"]["B"].append("pkg-b-benign")
        payload["classes"][0]["start_date"] = "2026-12-12"
        payload["classes"][0]["end_date"] = "2026-12-13"
        self.app.dispatch("issue-resumption-order", payload)
        self.app.dispatch("print-correction-package", {
            "order_id": "RO-PIN", "package_id": "pkg-24", "day_index": 0})
        reading = self.app.dispatch("record-class-reading", {
            "order_id": "RO-PIN", "class_id": "c24", "date": "2026-12-12",
            "spot": {"position": "pitch", "language": "es", "cells": "⠙"},
            "meaning": "pitch-d", "teacher": "teacher-ruiz"})[0]
        self.assertTrue(reading["created"])
        self.assertTrue(reading["pin_preservation"]["preserved_under_both"])
        # The slip is immutable for the same day/spot.
        with self.assertRaises(ServiceError) as caught:
            self.app.dispatch("record-class-reading", {
                "order_id": "RO-PIN", "class_id": "c24", "date": "2026-12-12",
                "location": D_LOCATION, "meaning": "pitch-e"})
        self.assertEqual(caught.exception.code, "reading_conflict")

        revealed = self.app.dispatch("reveal-correction-letter",
                                     {"order_id": "RO-PIN", "letter": "A"})[0]
        remaining = revealed["remaining_plan"]
        self.assertEqual(remaining["continued_class_ids"], ["c24"])
        self.assertEqual(remaining["closed_early"], [])
        self.assertTrue(all(check["preserved"] for check in remaining["pin_checks"]))
        # Original two signing-time arrangements remain queryable unchanged.
        teacher = self.app.dispatch("read-resumption-order", {"order_id": "RO-PIN"})[0]
        self.assertEqual(teacher["original_plans"]["A"][0]["package_id"], "pkg-24")
        self.assertEqual(teacher["original_plans"]["B"][0]["package_id"], "pkg-24")
        self.assertEqual(teacher["readings"][0]["meaning"], "pitch-d")
        # Revealing the other letter afterwards is a conflict; same letter is idempotent.
        again = self.app.dispatch("reveal-correction-letter",
                                  {"order_id": "RO-PIN", "letter": "A"})[0]
        self.assertTrue(again["already_revealed"])
        with self.assertRaises(ServiceError) as caught:
            self.app.dispatch("reveal-correction-letter",
                               {"order_id": "RO-PIN", "letter": "B"})
        self.assertEqual(caught.exception.code, "letter_already_revealed")

    def test_today_agreed_package_can_print_before_explicit_reveal(self):
        # The one-day canonical order has reveal_index 0; the signed c24
        # arrangement assigns the same today package under both letters.
        payload = canonical_order_payload("RO-TODAY")
        order = self.app.dispatch("issue-resumption-order", payload)[0]
        self.assertEqual(order["daily_packages"]["A"][0], "pkg-24")
        self.assertEqual(order["daily_packages"]["B"][0], "pkg-24")
        printed = self.app.dispatch("print-correction-package", {
            "order_id": "RO-TODAY", "package_id": "pkg-24", "day_index": 0})[0]
        self.assertTrue(printed["created"])
        self.assertTrue(printed["reconciliation"]["ok"])
        view = self.app.dispatch("read-resumption-order", {"order_id": "RO-TODAY"})[0]
        self.assertTrue(view["next_printable"]["completed"])
        revealed = self.app.dispatch("reveal-correction-letter",
                                     {"order_id": "RO-TODAY", "letter": "A"})[0]
        self.assertEqual(revealed["remaining_plan"]["continued_class_ids"], ["c24"])

    def test_package_release_gate_and_schedule_alignment(self):
        payload = self._life_payload("RO-GATE")
        # Move the day-0 package release to the reveal day; the class opens
        # that morning so the plan can still place the package on day 1.
        payload["packages"][0]["release_date"] = "2026-12-12"
        payload["classes"][0]["start_date"] = "2026-12-12"
        payload["classes"][0]["end_date"] = "2026-12-12"
        order = self.app.dispatch("issue-resumption-order", payload)[0]
        self.assertIn("pkg-24", order["daily_packages"]["A"])
        with self.assertRaises(ServiceError) as caught:
            self.app.dispatch("print-correction-package", {
                "order_id": "RO-GATE", "package_id": "pkg-24", "day_index": 0})
        self.assertEqual(caught.exception.code, "package_not_released")
        # Printing a package the order did not schedule for that day is rejected.
        payload2 = self._life_payload("RO-MISMATCH")
        self.app.dispatch("issue-resumption-order", payload2)
        with self.assertRaises(ServiceError) as caught2:
            self.app.dispatch("print-correction-package", {
                "order_id": "RO-MISMATCH", "package_id": "pkg-late-a", "day_index": 0})
        self.assertEqual(caught2.exception.code, "schedule_mismatch")


class PinFlipEarlyClosure(unittest.TestCase):
    """An indivisible later bundle that flips a taught reading closes the class early."""

    def setUp(self):
        self.folder = TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.app = make_app(self.folder.name)

    def _payload(self, order_id="RO-FLIP", letter_a_flips=True):
        bundle_a_means = "pitch-e" if letter_a_flips else "pitch-d"
        return {
            "order_id": order_id, "scope": SPANISH_SCOPE, "today": "2026-12-11",
            "days": ["2026-12-11", "2026-12-12", "2026-12-13"],
            "reveal_date": "2026-12-12",
            "letters": {"A": ["pkg-bundle-a"], "B": ["pkg-bundle-b"]},
            "packages": [
                {"package_id": "pkg-base", "revision": 1, "letters": ["A", "B"],
                 "release_date": "2026-12-11",
                 "clears": [{"location": D_LOCATION, "meaning": "pitch-d"}]},
                {"package_id": "pkg-bundle-a", "revision": 2, "letters": ["A"],
                 "release_date": "2026-12-12",
                 "clears": [{"location": E_LOCATION, "meaning": "pitch-e"},
                            {"location": D_LOCATION, "meaning": bundle_a_means}]},
                {"package_id": "pkg-bundle-b", "revision": 2, "letters": ["B"],
                 "release_date": "2026-12-12",
                 "clears": [{"location": E_LOCATION, "meaning": "pitch-e"},
                            {"location": D_LOCATION, "meaning": "pitch-d"}]},
            ],
            "classes": [{
                "class_id": "c-flip", "students": 12,
                "start_date": "2026-12-12", "end_date": "2026-12-13",
                "suspended_editions": [1, 2],
                "spots": [
                    {"position": "pitch", "language": "es", "cells": "⠙", "max_encounters": 4},
                    {"position": "pitch", "language": "es", "cells": "⠑", "max_encounters": 4},
                ]}],
            "choose": ["c-flip"],
        }

    def test_flip_bundle_breaks_teaching_pin_and_class_is_closed_early(self):
        self.app.dispatch("issue-resumption-order", self._payload())
        self.app.dispatch("print-correction-package",
                          {"order_id": "RO-FLIP", "package_id": "pkg-base", "day_index": 0})
        # The reveal-day bundles differ by letter; that day cannot be printed
        # before the arriving letter is recorded.
        with self.assertRaises(ServiceError) as blocked:
            self.app.dispatch("print-correction-package", {
                "order_id": "RO-FLIP", "package_id": "pkg-bundle-a", "day_index": 1})
        self.assertEqual(blocked.exception.code, "awaiting_reveal")
        reading = self.app.dispatch("record-class-reading", {
            "order_id": "RO-FLIP", "class_id": "c-flip", "date": "2026-12-12",
            "location": D_LOCATION, "meaning": "pitch-d"})[0]
        preservation = reading["pin_preservation"]
        self.assertFalse(preservation["A"]["preserved"])
        self.assertTrue(preservation["B"]["preserved"])
        self.assertFalse(preservation["preserved_under_both"])

        revealed = self.app.dispatch("reveal-correction-letter",
                                     {"order_id": "RO-FLIP", "letter": "A"})[0]
        remaining = revealed["remaining_plan"]
        self.assertEqual(remaining["continued_class_ids"], [])
        self.assertEqual([c["class_id"] for c in remaining["closed_early"]], ["c-flip"])
        self.assertIn("reading_pin_unpreservable", remaining["closed_early"][0]["reasons"])
        # The original order still shows both signing-time branch arrangements.
        view = self.app.dispatch("read-resumption-order", {"order_id": "RO-FLIP"})[0]
        self.assertEqual(view["original_plans"]["A"][1]["package_id"], "pkg-bundle-a")
        self.assertEqual(view["original_plans"]["B"][1]["package_id"], "pkg-bundle-b")

    def test_benign_letter_keeps_the_reading_and_continues(self):
        self.app.dispatch("issue-resumption-order", self._payload("RO-BENIGN", letter_a_flips=False))
        self.app.dispatch("print-correction-package",
                          {"order_id": "RO-BENIGN", "package_id": "pkg-base", "day_index": 0})
        self.app.dispatch("record-class-reading", {
            "order_id": "RO-BENIGN", "class_id": "c-flip", "date": "2026-12-12",
            "location": D_LOCATION, "meaning": "pitch-d"})
        revealed = self.app.dispatch("reveal-correction-letter",
                                     {"order_id": "RO-BENIGN", "letter": "A"})[0]
        self.assertEqual(revealed["remaining_plan"]["continued_class_ids"], ["c-flip"])
        self.assertEqual(revealed["remaining_plan"]["closed_early"], [])


class PersistenceAndEditionRefs(unittest.TestCase):
    def setUp(self):
        self.folder = TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.path = Path(self.folder.name) / "persist.db"
        self.app = make_app(self.folder.name, name="persist.db")
        build_four_edition_history(self.app)

    def test_string_edition_refs_and_restart_keep_order(self):
        payload = canonical_order_payload("RO-PERSIST")
        payload["classes"] = [{
            "class_id": "c24", "students": 24, "start_date": "2026-12-11",
            "end_date": "2026-12-11",
            "suspended_editions": ["hist-1", "hist-2", "hist-3", "hist-4"],
            "spots": [{"position": "pitch", "language": "es", "cells": "⠙",
                        "max_encounters": 1}]}]
        order = self.app.dispatch("issue-resumption-order", payload)[0]
        self.assertEqual(order["class_count"], 1)
        # Simulate a service restart with a fresh Application on the same file.
        restarted = Application(self.path, workflow.configure, workflow.ACTIONS,
                                workflow.REPLAY_ACTIONS, workflow.READ_ACTIONS)
        fetched = restarted.dispatch("read-resumption-order", {"order_id": "RO-PERSIST"})[0]
        self.assertEqual(fetched["order_id"], "RO-PERSIST")
        self.assertEqual(fetched["frontier"][0]["key"], order["frontier"][0]["key"])
        tracked = restarted.dispatch("track-recurring-findings",
                                     {"scope": SPANISH_SCOPE})[0]
        self.assertEqual(tracked["observations"][0]["episode_count"], 1)


class ConcurrentPrinting(unittest.TestCase):
    def setUp(self):
        self.folder = TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.app = make_app(self.folder.name)
        payload = canonical_order_payload("RO-CONC")
        payload.update({
            "days": ["2026-12-11", "2026-12-12"],
            "reveal_date": "2026-12-12",
            "choose": ["c24"],
            "classes": [c for c in payload["classes"] if c["class_id"] == "c24"],
            "letters": {"A": ["pkg-24"], "B": ["pkg-24"]},
        })
        payload["packages"] = [{
            "package_id": "pkg-24", "revision": 2, "letters": ["A", "B"],
            "release_date": "2026-12-11",
            "clears": [{"location": D_LOCATION, "meaning": "pitch-d"}],
            "entries": [
                spanish_row("es-note-d", 1, "⠙", "nota re", "pitch-d"),
                spanish_row("es-note-e", 2, "⠑", "nota mi", "pitch-e")]}]
        self.app.dispatch("issue-resumption-order", payload)

    def test_eight_concurrent_same_day_submissions_publish_once(self):
        barrier = threading.Barrier(8)

        def submit(_):
            barrier.wait()
            return self.app.dispatch("print-correction-package", {
                "order_id": "RO-CONC", "package_id": "pkg-24", "day_index": 0,
                "operator": "clerk"})[0]

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(submit, range(8)))
        created = [r for r in results if r["created"]]
        already = [r for r in results if r["already_printed"]]
        self.assertEqual(len(created), 1)
        self.assertEqual(len(already), 7)
        with self.app.storage.connection() as db:
            self.assertEqual(db.execute(
                "SELECT COUNT(*) FROM package_print WHERE order_id='RO-CONC'").fetchone()[0], 1)
            self.assertEqual(db.execute(
                "SELECT COUNT(*) FROM import_commit WHERE edition LIKE 'ro%'").fetchone()[0], 1)
            self.assertEqual(db.execute(
                "SELECT COUNT(*) FROM feed_delivery WHERE edition LIKE 'ro%'").fetchone()[0], 1)


class HttpAndPerformance(unittest.TestCase):
    def setUp(self):
        self.folder = TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.app = make_app(self.folder.name)
        self.api = ApiServer(("127.0.0.1", 0), self.app)
        self.addCleanup(self.api.server_close)
        worker = threading.Thread(target=self.api.serve_forever, kwargs={"poll_interval": 0.01},
                                  daemon=True)
        worker.start()
        self.addCleanup(worker.join, 2)
        self.addCleanup(self.api.shutdown)
        self.base = f"http://127.0.0.1:{self.api.server_address[1]}"

    def request(self, action, body, headers=None):
        conn = HTTPConnection(self.api.server_address[0], self.api.server_address[1], timeout=5)
        self.addCleanup(conn.close)
        raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers = {"Content-Type": "application/json", **(headers or {})}
        conn.request("POST", f"/v1/actions/{action}", raw, headers)
        response = conn.getresponse()
        return response.status, json.loads(response.read())

    def test_actions_listed_and_http_order_flow_with_idempotent_concurrent_prints(self):
        conn = HTTPConnection(*self.api.server_address, timeout=5)
        self.addCleanup(conn.close)
        conn.request("GET", "/v1/actions")
        listed = json.loads(conn.getresponse().read())["actions"]
        for name in ("issue-resumption-order", "read-resumption-order",
                     "print-correction-package", "reveal-correction-letter",
                     "record-class-reading", "read-doubt-episodes"):
            self.assertIn(name, listed)

        payload = canonical_order_payload("RO-HTTP")
        payload.update({"days": ["2026-12-11", "2026-12-12"], "reveal_date": "2026-12-12",
                        "choose": ["c24"],
                        "classes": [c for c in payload["classes"] if c["class_id"] == "c24"],
                        "letters": {"A": ["pkg-24"], "B": ["pkg-24"]}})
        payload["packages"] = [p for p in payload["packages"] if p["package_id"] == "pkg-24"]
        payload["packages"][0]["letters"] = ["A", "B"]
        status, body = self.request("issue-resumption-order", payload)
        self.assertEqual(status, 200, body)
        self.assertTrue(body["result"]["created"])

        # Two clerks submit the same day's record with the same idempotency key.
        results = []
        errors = []

        def clerk(key):
            try:
                status, response = self.request("print-correction-package", {
                    "order_id": "RO-HTTP", "package_id": "pkg-24", "day_index": 0},
                    {"Idempotency-Key": key})
                results.append((status, response.get("replayed"),
                                response.get("result", {}).get("created")))
            except Exception as exc:  # pragma: no cover - reported as failure
                errors.append(exc)

        threads = [threading.Thread(target=clerk, args=("shared-print-key",)) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertFalse(errors)
        self.assertEqual({status for status, _, _ in results}, {200})
        self.assertEqual(sum(1 for _, replayed, _ in results if replayed), 1)
        with self.app.storage.connection() as db:
            self.assertEqual(db.execute(
                "SELECT COUNT(*) FROM package_print WHERE order_id='RO-HTTP'").fetchone()[0], 1)

        status, body = self.request("read-resumption-order", {"order_id": "RO-HTTP"})
        self.assertEqual(status, 200)
        self.assertEqual(body["result"]["order_id"], "RO-HTTP")

    def test_forty_order_reads_p95_under_80ms_while_printing(self):
        # Maximum bounded order: six packages, five days, six classes, four spots.
        spot_cells = [chr(0x2801 + i) for i in range(24)]  # 24 distinct six-dot cells
        locs = [f"es/pitch/cells/{cell}" for cell in spot_cells]
        packages = []
        for i in range(6):
            packages.append({
                "package_id": f"pkg{i}", "revision": 1 + i, "letters": ["A", "B"],
                "release_date": "2026-12-11",
                "clears": [{"location": loc, "meaning": f"meaning-{j}"} for j, loc in enumerate(locs)]})
        classes = []
        for c in range(6):
            spots = [{"position": "pitch", "language": "es",
                      "cells": spot_cells[c * 4 + s], "max_encounters": 4} for s in range(4)]
            classes.append({"class_id": f"class{c}", "students": 8 + c,
                            "start_date": "2026-12-11", "end_date": "2026-12-15",
                            "suspended_editions": [1, 2, 3, 4, 5], "spots": spots})
        payload = {"order_id": "RO-PERF", "scope": SPANISH_SCOPE, "today": "2026-12-11",
                   "days": ["2026-12-11", "2026-12-12", "2026-12-13", "2026-12-14", "2026-12-15"],
                   "reveal_date": "2026-12-13", "letters": {"A": [f"pkg{i}" for i in range(6)],
                                                             "B": [f"pkg{i}" for i in range(6)]},
                   "packages": packages, "classes": classes, "prefer": "classes"}
        order = self.app.dispatch("issue-resumption-order", payload)[0]
        self.assertEqual(order["class_count"], 6)

        stop = threading.Event()
        first_package = order["daily_packages"]["A"][0]
        second_package = order["daily_packages"]["A"][1]

        def printer():
            # The print room sends the two common-prefix packages on their days,
            # with a couple of retries; reads happen throughout the commits.
            time.sleep(0.005)
            for day_index, package_id in ((0, first_package), (1, second_package)):
                try:
                    self.app.dispatch("print-correction-package", {
                        "order_id": "RO-PERF", "package_id": package_id,
                        "day_index": day_index, "operator": "print-room"})
                except ServiceError:
                    pass
                time.sleep(0.004)
            for _ in range(6):
                if stop.is_set():
                    break
                try:  # retries of the same day's record must not republish
                    self.app.dispatch("print-correction-package", {
                        "order_id": "RO-PERF", "package_id": first_package, "day_index": 0})
                except ServiceError:
                    pass
                time.sleep(0.002)

        printer_thread = threading.Thread(target=printer, daemon=True)
        printer_thread.start()
        latencies = []
        lock = threading.Lock()

        def reader():
            for _ in range(20):
                started = time.perf_counter()
                document = self.app.dispatch("read-resumption-order", {"order_id": "RO-PERF"})[0]
                elapsed = time.perf_counter() - started
                self.assertEqual(document["order_id"], "RO-PERF")
                with lock:
                    latencies.append(elapsed)
                # The translation table read stays available alongside printing.
                self.app.dispatch("trace-braille-music-symbol", {
                    "scope": SPANISH_SCOPE, "context": "pitch", "source_language": "es",
                    "target_language": "es", "cells": "⠙"})

        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(lambda _: reader(), range(2)))
        stop.set()
        printer_thread.join(timeout=2)
        self.assertEqual(len(latencies), 40)
        ordered = sorted(latencies)
        p95 = ordered[min(len(ordered) - 1, int(round(0.95 * len(ordered))) - 1)]
        median = statistics.median(latencies)
        print(f"\n[perf] 40 order reads: p50={median * 1000:.2f}ms p95={p95 * 1000:.2f}ms "
              f"max={max(latencies) * 1000:.2f}ms")
        self.assertLessEqual(p95, 0.080, f"P95 order-read latency {p95*1000:.1f}ms exceeds 80ms")


if __name__ == "__main__":
    unittest.main()
