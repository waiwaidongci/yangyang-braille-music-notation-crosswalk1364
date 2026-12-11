"""Resumption orders for classes whose score handouts were suspended.

The module implements the whole "复课单" workflow described by the reading
room operations:

* two possible correction letters (``A``/``B``) with a shared reveal day,
  each carrying at most six whole correction packages;
* up to six classes, each with headcount, opening/last day, suspended
  edition numbers and at most four required score spots with a per-spot
  tolerance for doubt episodes;
* a deterministic Pareto solver over daily package schedules (at most one
  package per print day, each package at most once, sheet packages only
  printable from the reveal morning) whose pre-reveal prefix is identical for
  both letters;
* one signed order document carrying every non-dominated
  ``(class_count, student_count)`` combination together with the print
  schedules that evidence it;
* a concurrency-safe print ledger that also publishes package editions through
  the existing revision-fenced projection;
* letter reveal plus a remaining-day replan that honours already printed days
  and teacher reading pins (taught meanings are frozen);
* reading slips (阅览凭条) and order reconciliation.

All handlers are ``(db, data)`` action functions and raise ``ValueError`` for
bad input (mapped to 422 by the application) or :class:`ServiceError` for
state conflicts.
"""
from collections import defaultdict
from datetime import date, timedelta
import hashlib
import json

from ..codec import encode
from ..errors import ServiceError
from . import doubt, intake, projection

LETTERS = ("A", "B")
MAX_PACKAGES = 6
MAX_DAYS = 5
MAX_CLASSES = 6
MAX_SPOTS = 4
MAX_COURSE_DAYS = 62
ORDER_ID_RE = __import__("re").compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,79}\Z")
CODE_RE = __import__("re").compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,79}\Z")

# ---------------------------------------------------------------------------
# Storage
# ---------------------------------------------------------------------------


def setup(db):
    db.execute('''CREATE TABLE IF NOT EXISTS resumption_order(
        order_id TEXT PRIMARY KEY,
        scope TEXT NOT NULL,
        sign_date TEXT NOT NULL,
        days TEXT NOT NULL,
        reveal_date TEXT NOT NULL,
        reveal_index INTEGER NOT NULL,
        payload TEXT NOT NULL,
        decision TEXT NOT NULL,
        selected_key TEXT,
        status TEXT NOT NULL DEFAULT 'signed',
        revealed_letter TEXT,
        revealed_at TEXT,
        remaining TEXT,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    ) WITHOUT ROWID''')
    db.execute('''CREATE TABLE IF NOT EXISTS package_print(
        order_id TEXT NOT NULL REFERENCES resumption_order(order_id),
        day_index INTEGER NOT NULL,
        print_date TEXT NOT NULL,
        package_id TEXT NOT NULL,
        letter TEXT,
        generation INTEGER,
        revision INTEGER,
        operator TEXT NOT NULL DEFAULT 'print-room',
        request_ref TEXT,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY(order_id, package_id)
    ) WITHOUT ROWID''')
    db.execute('''CREATE UNIQUE INDEX IF NOT EXISTS package_print_day
        ON package_print(order_id, day_index)''')
    db.execute('''CREATE TABLE IF NOT EXISTS class_reading(
        order_id TEXT NOT NULL REFERENCES resumption_order(order_id),
        class_id TEXT NOT NULL,
        reading_date TEXT NOT NULL,
        location TEXT NOT NULL,
        meaning TEXT NOT NULL,
        recorded_by TEXT NOT NULL DEFAULT 'teacher',
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY(order_id, class_id, reading_date, location)
    ) WITHOUT ROWID''')
    _ensure_column(db, "resumption_order", "selected_key", "TEXT")


def _ensure_column(db, table, column, declaration):
    columns = {row["name"] for row in db.execute(f"PRAGMA table_info({table})").fetchall()}
    if column not in columns:
        db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {declaration}")


# ---------------------------------------------------------------------------
# Input normalization (tolerant of the operator-facing vocabulary)
# ---------------------------------------------------------------------------

def _pick(data, keys, default=None):
    for key in keys:
        if isinstance(data, dict) and key in data and data[key] is not None:
            return data[key]
    return default


def _code(value, field):
    if not isinstance(value, str) or not CODE_RE.fullmatch(value):
        raise ValueError(f"{field} must be a 1–80 character identifier")
    return value


def _order_id(value):
    if not isinstance(value, str) or not ORDER_ID_RE.fullmatch(value):
        raise ValueError("order_id must be a 1–80 character order number")
    return value


def _date_value(value, field):
    if not isinstance(value, str) or len(value) != 10:
        raise ValueError(f"{field} must be YYYY-MM-DD")
    try:
        parsed = date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"{field} must be a valid calendar date") from exc
    if parsed.isoformat() != value:
        raise ValueError(f"{field} must be YYYY-MM-DD")
    return value


def _opt_int(value, field, low=1, high=10**9):
    if value is None:
        return None
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f"{field} must be an integer between {low} and {high}")
    return value


def _list(value, field, max_items):
    if not isinstance(value, list) or not 1 <= len(value) <= max_items:
        raise ValueError(f"{field} must contain 1–{max_items} items")
    return value


def _normalize_days(data, sign_date):
    raw = _pick(data, ("days", "print_days", "calendar_days", "printing_days", "dates"))
    if raw is not None:
        if not isinstance(raw, list) or not 1 <= len(raw) <= MAX_DAYS:
            raise ValueError(f"days must contain 1–{MAX_DAYS} YYYY-MM-DD values")
        days = [_date_value(item, "print day") for item in raw]
        if any(days[i] >= days[i + 1] for i in range(len(days) - 1)):
            raise ValueError("print days must be strictly ascending")
        return days
    count = _pick(data, ("horizon_days", "days_count", "day_count", "print_day_count"), 5)
    count = intake.integer(count, "horizon_days", 1, MAX_DAYS)
    start = date.fromisoformat(sign_date)
    return [(start + timedelta(days=i)).isoformat() for i in range(count)]


def _normalize_reveal(data, days):
    index = _pick(data, ("reveal_index", "reveal_day_index"))
    raw_day = _pick(data, ("reveal_day", "reveal_day_number"))
    if index is None and isinstance(raw_day, int):
        index = raw_day  # zero-based position in the planned day sequence
    if index is not None:
        index = intake.integer(index, "reveal_index", 0, len(days) - 1)
        return days[index], index
    raw_date = _pick(data, ("reveal_date", "reveal_day_date", "announce_date",
                            "arrival_date", "letter_date", "revealed_on"))
    if raw_date is None:
        return days[0], 0
    reveal_date = _date_value(raw_date, "reveal_date")
    if reveal_date not in days:
        raise ValueError("reveal_date must be one of the planned print days")
    return reveal_date, days.index(reveal_date)


def _letter_membership(raw):
    """Normalize a package's own letter declaration to a sorted A/B list."""
    values = _pick(raw, ("letters", "letter", "belongs_to", "scenarios", "letter_membership"))
    if values is None:
        return []
    if isinstance(values, str):
        values = [values]
    if not isinstance(values, list):
        raise ValueError("package letters must be a list of A/B")
    result = set()
    for item in values:
        token = str(item).strip().lower()
        if token in ("a", "letter-a", "alpha", "first", "one"):
            result.add("A")
        elif token in ("b", "letter-b", "beta", "second", "two"):
            result.add("B")
        elif token in ("common", "both", "all", "shared", "either"):
            result.update(LETTERS)
        else:
            raise ValueError(f"unknown correction letter: {item!r}")
    return sorted(result)


def _normalize_clear(item, scope):
    if isinstance(item, str):
        identity = doubt.normalize_identity(item, scope)
        return {"location": identity["location"], "meaning": None}
    if isinstance(item, dict):
        identity_raw = item.get("identity") or item.get("spot") or item
        identity = doubt.normalize_identity(identity_raw, scope)
        meaning = _pick(item, ("meaning", "settles", "resolves_to", "resolved_meaning", "music"))
        if meaning is not None:
            meaning = intake.text(meaning, "resolved meaning", 140)
        return {"location": identity["location"], "meaning": meaning}
    raise ValueError("package clears entries must be locations or objects")


def _normalize_package(raw, position, scope, reveal_date):
    if not isinstance(raw, dict):
        raise ValueError(f"package #{position} must be an object")
    pid = _code(_pick(raw, ("package_id", "id", "pkg", "package", "code", "pack_id", "packet_id")),
                f"package #{position} id")
    revision = _opt_int(_pick(raw, ("revision", "table_revision", "translation_revision", "rev")),
                        "package revision")
    membership = _letter_membership(raw)
    release = _pick(raw, ("release_date", "available_from", "earliest_date", "printable_from", "effective_date"))
    release_index = _pick(raw, ("release_index", "earliest_day", "earliest_day_index"))
    if release is not None:
        release = _date_value(release, "package release date")
    elif isinstance(release_index, int):
        # Resolved against the day sequence after normalization; marker kept.
        release = f"#day:{intake.integer(release_index, 'release_index', 0, MAX_DAYS - 1)}"
    clears_raw = _pick(raw, ("clears", "resolves", "fixes", "resolves_locations", "cleared")) or []
    if not isinstance(clears_raw, list):
        raise ValueError("package clears must be a list")
    clears = [_normalize_clear(item, scope) for item in clears_raw]
    settles_raw = _pick(raw, ("settles", "meanings", "settled_meanings")) or {}
    settles = {}
    if isinstance(settles_raw, dict):
        for key, meaning in settles_raw.items():
            loc = key if "/" in key else doubt.normalize_identity(
                {"location": key} if isinstance(key, str) else key, scope)["location"]
            settles[loc] = intake.text(meaning, "settled meaning", 140)
    elif isinstance(settles_raw, list):
        for item in settles_raw:
            normalized = _normalize_clear(item, scope)
            if normalized["meaning"]:
                settles[normalized["location"]] = normalized["meaning"]
    for clear in clears:
        if clear["meaning"] is None and clear["location"] in settles:
            clear["meaning"] = settles[clear["location"]]
    entries = _pick(raw, ("entries", "source_entries", "lines"))
    if entries is not None and (not isinstance(entries, list) or len(entries) > 180):
        raise ValueError("package entries must contain at most 180 source lines")
    edition = _pick(raw, ("edition", "edition_id", "source_edition", "feed_edition"))
    if edition is not None:
        edition = intake.identifier(edition, "package edition")
    name = _pick(raw, ("name", "title", "label"))
    if name is not None:
        name = intake.text(name, "package name", 120)
    return {
        "package_id": pid,
        "name": name,
        "revision": revision,
        "letters": membership,
        "release_date": release,
        "reveal_default": reveal_date,
        "clears": clears,
        "settles": settles,
        "edition": edition,
        "entries": entries,
        "common_stock": bool(raw.get("common") or raw.get("shared") or raw.get("stock")
                             or raw.get("pre_reveal") or raw.get("available_now")),
    }


def _consume_letter_sheet(letter, value, packages, by_id, scope, reveal_date, letters):
    if value is None:
        return
    if isinstance(value, dict) and any(key in value for key in
                                       ("packages", "package_ids", "packs", "corrections", "items")):
        pkg_list = _pick(value, ("packages", "package_ids", "packs", "corrections", "items"), [])
        sheet_letter = _pick(value, ("letter", "code", "scenario"))
        if isinstance(sheet_letter, str) and sheet_letter.strip().upper() in LETTERS:
            letter = sheet_letter.strip().upper()
    elif isinstance(value, dict) and _pick(value, ("package_id", "id", "pkg", "package", "code")):
        pkg_list = [value]  # a single inline package definition
    elif isinstance(value, list):
        pkg_list = value
    else:
        raise ValueError("letters must be an object keyed A/B or a list of two sheets")
    if not isinstance(pkg_list, list):
        raise ValueError(f"letter {letter} packages must be a list")
    for item in pkg_list:
        if isinstance(item, dict):
            pid = _code(_pick(item, ("package_id", "id", "pkg", "package", "code")),
                        f"letter-{letter} package id")
            if pid in by_id:
                pkg = by_id[pid]
                if letter not in pkg["letters"]:
                    pkg["letters"].append(letter)
            else:
                pkg = _normalize_package(item, len(packages) + 1, scope, reveal_date)
                pkg["letters"] = sorted(set(pkg["letters"] + [letter]))
                packages.append(pkg)
                by_id[pid] = pkg
            letters[letter].append(pid)
        else:
            pid = _code(item, f"letter-{letter} package id")
            letters[letter].append(pid)
            if pid in by_id and letter not in by_id[pid]["letters"]:
                by_id[pid]["letters"].append(letter)


def _normalize_letters(data, packages):
    """Normalize the two candidate letters and merge inline package defs."""
    raw_letters = _pick(data, ("letters", "correction_letters", "notices", "letter_sheets", "scenarios"))
    letters = {"A": [], "B": []}
    by_id = {pkg["package_id"]: pkg for pkg in packages}
    scope = data["_scope"]
    reveal_date = data["_reveal_date"]

    if isinstance(raw_letters, dict):
        for key, value in raw_letters.items():
            token = str(key).strip().lower()
            letter = {"a": "A", "b": "B", "letter-a": "A", "letter-b": "B",
                      "first": "A", "second": "B", "one": "A", "two": "B"}.get(token)
            if letter is None:
                raise ValueError(f"unknown letter key: {key!r}")
            _consume_letter_sheet(letter, value, packages, by_id, scope, reveal_date, letters)
    elif isinstance(raw_letters, list):
        if len(raw_letters) != 2:
            raise ValueError("exactly two correction letters are possible")
        for letter, value in zip(LETTERS, raw_letters):
            _consume_letter_sheet(letter, value, packages, by_id, scope, reveal_date, letters)
    # Packages never assigned to a sheet are common stock usable in both worlds.
    for pkg in packages:
        if not pkg["letters"]:
            pkg["letters"] = list(LETTERS)
        else:
            pkg["letters"] = sorted(set(pkg["letters"]) & set(LETTERS)) or list(LETTERS)
    # Release dates: explicit (#day markers resolved against the day sequence)
    # > sheet packages locked to the reveal morning > common stock immediate.
    for pkg in packages:
        release = pkg["release_date"]
        if isinstance(release, str) and release.startswith("#day:"):
            index = int(release.split(":", 1)[1])
            pkg["release_date"] = data["_days"][index]
        elif release is None:
            listed = any(pkg["package_id"] in letters[L] for L in LETTERS)
            pkg["release_date"] = data["_reveal_date"] if listed and not pkg["common_stock"] \
                else data["_sign_date"]
    if not packages:
        raise ValueError("at least one correction package is required")
    if len(packages) > MAX_PACKAGES:
        raise ValueError(f"at most {MAX_PACKAGES} packages may be ordered")
    return letters


def _normalize_spot(raw, scope):
    identity = doubt.normalize_identity(raw, scope)
    tolerance = _pick(raw, ("max_encounters", "tolerance", "max_doubts", "allowed_episodes",
                            "max_hits", "max_episodes", "encounter_limit", "limit"))
    tolerance = intake.integer(tolerance if tolerance is not None else 1, "max_encounters", 0, 100)
    override = _pick(raw, ("encounter_count", "episode_count", "known_encounters", "observed_encounters"))
    if override is not None:
        override = intake.integer(override, "encounter_count", 0, 100)
    return {
        "location": identity["location"],
        "identity": identity,
        "max_encounters": tolerance,
        "encounter_count_override": override,
    }


def _normalize_class(raw, position, scope):
    if not isinstance(raw, dict):
        raise ValueError(f"class #{position} must be an object")
    class_id = _code(_pick(raw, ("class_id", "id", "course_id", "class", "group_id", "group")),
                     f"class #{position} id")
    students = _pick(raw, ("students", "headcount", "pupils", "student_count", "people", "size", "count"))
    students = intake.integer(students, "students", 1, 100000)
    start = _date_value(_pick(raw, ("start_date", "start", "opening_date", "开课日", "first_day")),
                       "class start_date")
    end_raw = _pick(raw, ("end_date", "last_day", "last_date", "finish_date", "end", "final_day"))
    end = _date_value(end_raw, "class end_date") if end_raw is not None else start
    if end < start:
        raise ValueError(f"class {class_id}: end date precedes start date")
    span_days = (date.fromisoformat(end) - date.fromisoformat(start)).days + 1
    explicit_days = _pick(raw, ("course_days", "class_days", "teaching_days", "dates"))
    if explicit_days is not None:
        if not isinstance(explicit_days, list) or not 1 <= len(explicit_days) <= MAX_COURSE_DAYS:
            raise ValueError(f"class {class_id}: course_days must contain 1–{MAX_COURSE_DAYS} dates")
        course_days = sorted({_date_value(item, "course day") for item in explicit_days})
    else:
        if span_days > MAX_COURSE_DAYS:
            raise ValueError(f"class {class_id}: course span exceeds {MAX_COURSE_DAYS} days")
        course_days = [(date.fromisoformat(start) + timedelta(days=i)).isoformat()
                       for i in range(span_days)]
    suspended = _pick(raw, ("suspended_editions", "suspended", "stopped_editions",
                            "halted_editions", "edition_numbers", "suspended_edition_numbers",
                            "blocked_editions")) or []
    if not isinstance(suspended, list) or len(suspended) > 64:
        raise ValueError(f"class {class_id}: suspended_editions must be a list")
    suspended_refs = []
    for ref in suspended:
        if type(ref) is int:
            suspended_refs.append(("generation", intake.integer(ref, "suspended edition", 1)))
        elif isinstance(ref, str):
            suspended_refs.append(("edition", intake.identifier(ref, "suspended edition")))
        else:
            raise ValueError(f"class {class_id}: suspended edition refs must be numbers or edition ids")
    spots_raw = _pick(raw, ("spots", "symbols", "requirements", "positions", "required_symbols", "uses"))
    if not isinstance(spots_raw, list) or not 1 <= len(spots_raw) <= MAX_SPOTS:
        raise ValueError(f"class {class_id}: spots must contain 1–{MAX_SPOTS} required symbols")
    spots = [_normalize_spot(spot, scope) for spot in spots_raw]
    name = _pick(raw, ("name", "title", "label", "course_name"))
    if name is not None:
        name = intake.text(name, "class name", 120)
    suspended_date = _pick(raw, ("suspended_date", "suspension_date", "stopped_date"))
    if suspended_date is not None:
        suspended_date = _date_value(suspended_date, "suspended_date")
    return {
        "class_id": class_id,
        "name": name,
        "students": students,
        "start_date": start,
        "end_date": end,
        "course_days": course_days,
        "suspended_refs": suspended_refs,
        "suspended_date": suspended_date,
        "spots": spots,
    }


def _normalize_selection(data, class_ids):
    prefer = str(_pick(data, ("prefer", "objective", "tie_break", "priority", "optimize"), "students")).lower()
    prefer = {"class": "classes", "classes": "classes", "class_count": "classes",
              "students": "students", "student": "students", "student_count": "students",
              "headcount": "students", "people": "students"}.get(prefer, prefer)
    if prefer not in ("classes", "students"):
        raise ValueError("prefer must be 'classes' or 'students'")
    chosen = _pick(data, ("choose", "select", "selected", "chosen", "signed_classes",
                          "selected_class_ids", "choice"))
    choose_ids = None
    choose_key = None
    if isinstance(chosen, str):
        if "=" in chosen or ":" in chosen:
            choose_key = chosen
        else:
            choose_ids = [_code(chosen, "chosen class")]
    elif isinstance(chosen, list):
        choose_ids = [_code(item if isinstance(item, str) else _pick(item, ("class_id", "id")),
                            "chosen class") for item in chosen]
    elif isinstance(chosen, dict):
        ids = _pick(chosen, ("class_ids", "classes", "selected"))
        if isinstance(ids, list):
            choose_ids = [_code(item, "chosen class") for item in ids]
        choose_key = _pick(chosen, ("key", "combo", "combination"))
        if choose_key is None and "class_count" in chosen and "student_count" in chosen:
            choose_key = f"classes={int(chosen['class_count'])},students={int(chosen['student_count'])}"
    if choose_ids is not None:
        unknown = [cid for cid in choose_ids if cid not in class_ids]
        if unknown:
            raise ValueError(f"chosen classes are not on the order: {', '.join(unknown)}")
        if len(set(choose_ids)) != len(choose_ids):
            raise ValueError("chosen class list contains duplicates")
    return {"prefer": prefer, "choose_ids": choose_ids, "choose_key": choose_key}


def _normalize_episode_override(raw):
    if raw is None:
        return {}
    result = {}
    if isinstance(raw, dict):
        items = raw.items()
        for location, episodes in items:
            result[location] = _clean_episodes(episodes)
    elif isinstance(raw, list):
        for entry in raw:
            if not isinstance(entry, dict):
                raise ValueError("doubt episode override entries must be objects")
            location = entry.get("location") or doubt.normalize_identity(
                entry.get("identity", entry), None)["location"]
            result[location] = _clean_episodes(entry.get("episodes", entry.get("history", [])))
    else:
        raise ValueError("doubt_episodes must be an object or list")
    return result


def _clean_episodes(episodes):
    if not isinstance(episodes, list):
        raise ValueError("episode override must be a list")
    cleaned = []
    for index, ep in enumerate(episodes, 1):
        if not isinstance(ep, dict):
            raise ValueError("episode must be an object")
        start = intake.integer(ep.get("start_generation", ep.get("start")), "episode start", 1)
        end = intake.integer(ep.get("end_generation", ep.get("end"), start), "episode end", 1)
        if end < start:
            raise ValueError("episode end precedes start")
        cleaned.append({"index": ep.get("index", index), "start_generation": start,
                        "end_generation": end, "open": bool(ep.get("open", end == start)),
                        "recurrence": bool(ep.get("recurrence", index > 1))})
    return cleaned


def normalize_spec(data):
    """Validate and canonicalize the whole order request (no database access)."""
    if not isinstance(data, dict):
        raise ValueError("resumption order request must be a JSON object")
    scope = intake.identifier(data.get("scope"), "scope")
    sign_raw = _pick(data, ("today", "sign_date", "signing_date", "date", "as_of",
                            "current_date", "signed_on"))
    sign_date = _date_value(sign_raw, "sign date") if sign_raw is not None else date.today().isoformat()
    days = _normalize_days(data, sign_date)
    reveal_date, reveal_index = _normalize_reveal(data, days)
    package_raw = _pick(data, ("packages", "correction_packages", "packs", "package_list",
                               "corrections", "packages_catalog"))
    if package_raw is None:
        package_raw = []
    if not isinstance(package_raw, list) or len(package_raw) > MAX_PACKAGES:
        raise ValueError(f"packages must contain at most {MAX_PACKAGES} items")
    packages = [_normalize_package(raw, i + 1, scope, reveal_date)
                for i, raw in enumerate(package_raw)]
    # The letter normalizer may append inline packages; give it a mutable view.
    data["_scope"] = scope
    data["_days"] = days
    data["_sign_date"] = sign_date
    data["_reveal_date"] = reveal_date
    letters = _normalize_letters(data, packages)
    class_raw = _pick(data, ("classes", "class_list", "groups", "class_reports", "resumption_classes"))
    class_raw = _list(class_raw if class_raw is not None else [], "classes", MAX_CLASSES)
    classes = [_normalize_class(raw, i + 1, scope) for i, raw in enumerate(class_raw)]
    selection = _normalize_selection(data, [c["class_id"] for c in classes])
    episode_override = _normalize_episode_override(
        _pick(data, ("doubt_episodes", "episodes", "episode_history", "known_episodes")))
    order_id = _pick(data, ("order_id", "order", "id", "order_no", "order_number", "单号"))
    if order_id is not None:
        order_id = _order_id(order_id)
    return {
        "order_id": order_id,
        "scope": scope,
        "sign_date": sign_date,
        "days": days,
        "reveal_date": reveal_date,
        "reveal_index": reveal_index,
        "packages": packages,
        "package_by_id": {p["package_id"]: p for p in packages},
        "letters": letters,
        "classes": classes,
        "selection": selection,
        "episode_override": episode_override,
    }


# ---------------------------------------------------------------------------
# Database enrichment
# ---------------------------------------------------------------------------


def enrich_spec(db, spec):
    """Resolve suspended edition refs and load package correction lines."""
    head = projection.head(db)
    edition_generation = {}
    rows = db.execute("SELECT edition, generation FROM import_commit WHERE edition IS NOT NULL").fetchall()
    for row in rows:
        edition_generation.setdefault(row["edition"], row["generation"])
    for cls in spec["classes"]:
        gens = []
        for kind, ref in cls["suspended_refs"]:
            if kind == "generation":
                if head and ref > head:
                    raise ServiceError(404, "edition_missing",
                                       f"class {cls['class_id']} references unpublished edition {ref}")
                gens.append(ref)
            else:
                if ref not in edition_generation:
                    raise ServiceError(404, "edition_missing",
                                       f"suspended edition {ref!r} has no published generation")
                gens.append(edition_generation[ref])
        cls["suspended_generations"] = sorted(set(gens))
        cls["suspended_span"] = [min(gens), max(gens)] if gens else None
    lines_by_pkg = {}
    for pkg in spec["packages"]:
        if pkg.get("entries"):
            lines = []
            for entry in pkg["entries"]:
                entity, revision, payload = intake.clean(entry)
                lines.append((entity, revision, json.loads(payload) if payload is not None else None))
            lines_by_pkg[pkg["package_id"]] = lines
        elif pkg.get("edition"):
            delivery = db.execute("SELECT 1 FROM feed_delivery WHERE edition=?",
                                  (pkg["edition"],)).fetchone()
            if delivery is None:
                raise ServiceError(404, "edition_missing",
                                   f"package {pkg['package_id']} references unknown edition {pkg['edition']}")
            feed_rows = db.execute(
                "SELECT entity,revision,payload FROM feed_line WHERE edition=? ORDER BY position",
                (pkg["edition"],)).fetchall()
            lines_by_pkg[pkg["package_id"]] = [
                (row["entity"], row["revision"],
                 json.loads(row["payload"]) if row["payload"] is not None else None)
                for row in feed_rows]
        else:
            lines_by_pkg[pkg["package_id"]] = []
    spec["lines_by_pkg"] = lines_by_pkg
    spec["head_generation"] = head
    return spec


def episode_map_for(spec, db):
    if spec["episode_override"]:
        return spec["episode_override"]
    return doubt.episode_map(db, spec["scope"])[0]


def encounter_count(cls, spot, episodes):
    if spot.get("encounter_count_override") is not None:
        return spot["encounter_count_override"]
    span = cls.get("suspended_span")
    if not span:
        return len(episodes)
    low, high = span
    return sum(1 for ep in episodes
               if int(ep["end_generation"]) >= low and int(ep["start_generation"]) <= high)


# ---------------------------------------------------------------------------
# Schedule simulation and class evaluation
# ---------------------------------------------------------------------------

def enumerate_schedules(spec, letter):
    """All valid daily package sequences for one letter.

    Each day holds at most one package (or ``None`` for an idle day); every
    package is used at most once; a package cannot be printed before its
    release date.
    """
    eligible = [p for p in spec["packages"] if letter in p["letters"]]
    days = spec["days"]
    results = []
    seq = [None] * len(days)

    def dfs(day, used):
        if day == len(days):
            results.append(tuple(seq))
            return
        seq[day] = None
        dfs(day + 1, used)
        for pkg in eligible:
            pid = pkg["package_id"]
            if pid in used:
                continue
            if pkg["release_date"] and pkg["release_date"] > days[day]:
                continue
            seq[day] = pid
            dfs(day + 1, used | {pid})
        seq[day] = None

    dfs(0, frozenset())
    return results


def _loc_states(material, required_locs):
    states = {loc: set() for loc in required_locs}
    for record in material.values():
        language = record.get("language")
        context = record.get("context")
        music = record.get("music")
        for kind, value in (("cells", record.get("cells")), ("label", record.get("label"))):
            if value is None or language is None or context is None:
                continue
            loc = doubt.make_location(language, context, kind, value)
            bucket = states.get(loc)
            if bucket is not None and music is not None:
                bucket.add(music)
    return {loc: tuple(sorted(values)) for loc, values in states.items()}


def _apply_lines(material, lines):
    for entity, revision, payload in lines:
        current = material.get(entity)
        current_revision = current.get("source_revision", 0) if current else 0
        if revision <= current_revision:
            continue
        if payload is None:
            material.pop(entity, None)
        else:
            record = dict(payload)
            record["id"] = entity
            record["source_revision"] = revision
            material[entity] = record


def trajectory(spec, base_material, sequence, required_locs):
    """Apply a schedule day by day and snapshot identity meanings."""
    material = dict(base_material)
    declared = {}
    boundaries = []
    for day_index, pid in enumerate(sequence):
        if pid:
            pkg = spec["package_by_id"][pid]
            _apply_lines(material, spec["lines_by_pkg"].get(pid, []))
            for clear in pkg["clears"]:
                loc = clear["location"]
                if clear["meaning"]:
                    declared[loc] = (clear["meaning"],)
                elif not spec["lines_by_pkg"].get(pid):
                    declared[loc] = ("__cleared_unique__",)
        states = _loc_states(material, required_locs)
        for loc, meanings in declared.items():
            if loc in required_locs:
                states[loc] = meanings
        boundaries.append(states)
    base_states = _loc_states(base_material, required_locs)
    return {"base": base_states, "boundaries": boundaries}


def state_on(trajectory, days, course_date):
    index = -1
    for day_index, day in enumerate(days):
        if day <= course_date:
            index = day_index
        else:
            break
    return trajectory["base"] if index < 0 else trajectory["boundaries"][index]


def _pin_holds(pin, meanings):
    if meanings == ("__cleared_unique__",):
        return False
    return len(meanings) == 1 and meanings[0] == pin["meaning"]


def evaluate_class(model, trajectory, days, pins=None):
    spots_out = []
    eligible = True
    reasons = []
    pins = pins or []
    for spot in model["spots"]:
        loc = spot["location"]
        tolerance_ok = spot["encounter_count"] <= spot["max_encounters"]
        blocked_days = []
        for course_date in model["course_days"]:
            meanings = state_on(trajectory, days, course_date).get(loc, ())
            if len(meanings) != 1 or meanings == ("__cleared_unique__",):
                blocked_days.append({"date": course_date, "meanings": list(meanings)})
        pin_failures = []
        for pin in pins:
            if pin["location"] != loc:
                continue
            for course_date in model["course_days"]:
                if course_date < pin["reading_date"]:
                    continue
                meanings = state_on(trajectory, days, course_date).get(loc, ())
                if not _pin_holds(pin, meanings):
                    pin_failures.append({"date": course_date, "reading_date": pin["reading_date"],
                                         "taught_meaning": pin["meaning"],
                                         "current_meanings": list(meanings)})
        unique_ok = not blocked_days
        pin_ok = not pin_failures
        if not tolerance_ok:
            eligible = False
            reasons.append("tolerance_exceeded")
        if not unique_ok:
            eligible = False
            reasons.append("symbol_not_unique")
        if not pin_ok:
            eligible = False
            reasons.append("reading_pin_unpreservable")
        spots_out.append({
            "location": loc,
            "identity": spot["identity"],
            "max_encounters": spot["max_encounters"],
            "encounter_count": spot["encounter_count"],
            "tolerance_ok": tolerance_ok,
            "unique_every_day": unique_ok,
            "blocked_days": blocked_days[:8],
            "blocked_day_count": len(blocked_days),
            "pin_failures": pin_failures[:8],
        })
    return {"class_id": model["class_id"], "eligible": eligible,
            "reasons": sorted(set(reasons)), "spots": spots_out}


# ---------------------------------------------------------------------------
# Pareto solver
# ---------------------------------------------------------------------------


def day_entries(spec, sequence):
    entries = []
    for index, pid in enumerate(sequence):
        pkg = spec["package_by_id"].get(pid) if pid else None
        entries.append({
            "day_index": index,
            "date": spec["days"][index],
            "package_id": pid,
            "package": pid,
            "revision": pkg["revision"] if pkg else None,
            "table_revision": pkg["revision"] if pkg else None,
            "letters": list(pkg["letters"]) if pkg else [],
            "release_date": pkg["release_date"] if pkg else None,
        })
    return entries


def print_runs(spec, sequence, letter):
    return [{"day_index": i, "date": spec["days"][i], "package_id": pid,
             "revision": spec["package_by_id"][pid]["revision"]}
            for i, pid in enumerate(sequence) if pid]


def _first_covering(entries, class_bitmask):
    for sequence, mask in entries:
        if (mask & class_bitmask) == class_bitmask:
            return sequence
    return None


def _combo_document(spec, models, class_bits, witness):
    prefix, seq_a, seq_b = witness
    ids = [models[i]["class_id"] for i in range(len(models)) if class_bits & (1 << i)]
    students = sum(models[i]["students"] for i in range(len(models)) if class_bits & (1 << i))
    schedules = {"A": day_entries(spec, seq_a), "B": day_entries(spec, seq_b)}
    return {
        "key": f"classes={len(ids)},students={students}",
        "class_count": len(ids),
        "student_count": students,
        "classes_saved": len(ids),
        "students_saved": students,
        "class_ids": ids,
        "prefix": list(prefix),
        "common_prefix_packages": [pid for pid in prefix],
        "daily_packages": {"A": list(seq_a), "B": list(seq_b)},
        "schedules": schedules,
        "print_evidence": [
            {"letter": "A", "daily_packages": schedules["A"], "print_runs": print_runs(spec, seq_a, "A")},
            {"letter": "B", "daily_packages": schedules["B"], "print_runs": print_runs(spec, seq_b, "B")},
        ],
        "evidence": {"prefix": list(prefix),
                     "schedules": {"A": [e["package_id"] for e in schedules["A"]],
                                   "B": [e["package_id"] for e in schedules["B"]]}},
    }


def solve(db, spec, pins_by_class=None):
    """Enumerate joint two-letter plans and return the Pareto decision."""
    models = []
    episode_map = episode_map_for(spec, db)
    for cls in spec["classes"]:
        spots = []
        for spot in cls["spots"]:
            episodes = episode_map.get(spot["location"], [])
            spots.append({**spot, "episodes": episodes,
                           "encounter_count": encounter_count(cls, spot, episodes)})
        models.append({**cls, "spots": spots})
    required_locs = sorted({spot["location"] for model in models for spot in model["spots"]})
    base_material = {row["id"]: row for row in projection.view(
        db, spec["scope"], spec.get("head_generation") or projection.head(db))}
    groups = {letter: defaultdict(list) for letter in LETTERS}
    schedule_eval = {}
    for letter in LETTERS:
        for sequence in enumerate_schedules(spec, letter):
            trajectory_data = trajectory(spec, base_material, sequence, required_locs)
            mask = 0
            evaluations = {}
            for index, model in enumerate(models):
                pins = (pins_by_class or {}).get(model["class_id"], [])
                evaluation = evaluate_class(model, trajectory_data, spec["days"], pins)
                evaluations[model["class_id"]] = evaluation
                if evaluation["eligible"]:
                    mask |= 1 << index
            schedule_eval[(letter, sequence)] = {"mask": mask, "evaluations": evaluations}
            groups[letter][sequence[:spec["reveal_index"]]].append((sequence, mask))

    common_prefixes = sorted(set(groups["A"]) & set(groups["B"]), key=lambda p: tuple(
        (x is None, x or "") for x in p))
    witness = {}
    for class_bits in range(1, 1 << len(models)):
        for prefix in common_prefixes:
            seq_a = _first_covering(groups["A"][prefix], class_bits)
            seq_b = _first_covering(groups["B"][prefix], class_bits)
            if seq_a is not None and seq_b is not None:
                witness[class_bits] = (prefix, seq_a, seq_b)
                break

    selection = spec["selection"]
    chosen_bits = None
    if selection["choose_ids"] is not None:
        chosen_bits = 0
        for cid in selection["choose_ids"]:
            chosen_bits |= 1 << next(i for i, c in enumerate(models) if c["class_id"] == cid)
        if chosen_bits not in witness:
            raise ServiceError(409, "combination_not_realizable",
                               "The requested class group cannot be covered under both letters")

    best_by_count = {}
    for class_bits, _witness in witness.items():
        count = class_bits.bit_count()
        students = sum(models[i]["students"] for i in range(len(models)) if class_bits & (1 << i))
        current = best_by_count.get(count)
        if current is None or students > current[0] or (
                students == current[0] and class_bits < current[1]):
            best_by_count[count] = (students, class_bits)

    frontier = []
    best_students_higher = -1
    for count in range(len(models), 0, -1):
        if count not in best_by_count:
            continue
        students, class_bits = best_by_count[count]
        if students > best_students_higher:
            frontier.append(_combo_document(spec, models, class_bits, witness[class_bits]))
            best_students_higher = students
    frontier.sort(key=lambda combo: (-combo["class_count"], -combo["student_count"]))
    if not frontier:
        if selection["choose_key"]:
            raise ServiceError(409, "combination_not_on_frontier",
                               f"Combination {selection['choose_key']} is not available")
        raise ServiceError(409, "no_realizable_class",
                           "No class can be guaranteed under either correction letter")

    signed = None
    if selection["choose_ids"] is not None:
        signed = _combo_document(spec, models, chosen_bits, witness[chosen_bits])
        signed["selection_source"] = "explicit"
    elif selection["choose_key"]:
        key = selection["choose_key"].replace(" ", "")
        matched = next((combo for combo in frontier if combo["key"].replace(" ", "") == key), None)
        if matched is None:
            raise ServiceError(409, "combination_not_on_frontier",
                               f"Combination {selection['choose_key']} is not a non-dominated arrangement")
        signed = matched
        signed["selection_source"] = "request"
    else:
        wanted = selection["prefer"]
        if wanted == "classes":
            signed = frontier[0]  # sorted by descending class count
        else:
            signed = frontier[-1]  # frontier sorted (-classes,-students): max students last
        signed = dict(signed)
        signed["selection_source"] = f"default_{wanted}"
        signed["recommended"] = True

    sa = tuple(signed["daily_packages"]["A"])
    sb = tuple(signed["daily_packages"]["B"])
    evaluations = {
        "A": schedule_eval[("A", sa)]["evaluations"],
        "B": schedule_eval[("B", sb)]["evaluations"],
    }
    return {
        "schema": "resumption-order-decision/v1",
        "scope": spec["scope"],
        "base_generation": spec.get("head_generation"),
        "sign_date": spec["sign_date"],
        "days": spec["days"],
        "reveal_date": spec["reveal_date"],
        "reveal_index": spec["reveal_index"],
        "letters": {letter: list(spec["letters"][letter]) for letter in LETTERS},
        "frontier": frontier,
        "combinations": frontier,
        "pareto_frontier": frontier,
        "options": frontier,
        "arrangements": frontier,
        "frontier_keys": [combo["key"] for combo in frontier],
        "signed": signed,
        "signed_key": signed["key"],
        "signed_class_ids": signed["class_ids"],
        "class_count": signed["class_count"],
        "student_count": signed["student_count"],
        "classes_saved": signed["class_count"],
        "students_saved": signed["student_count"],
        "saved_classes": signed["class_count"],
        "saved_students": signed["student_count"],
        "plans": signed["schedules"],
        "plans_by_letter": signed["schedules"],
        "daily_packages": signed["daily_packages"],
        "common_prefix": signed["schedules"]["A"][:spec["reveal_index"]],
        "class_evaluations": evaluations,
        "feasible_group_count": len(witness),
    }


# ---------------------------------------------------------------------------
# Order persistence and read model
# ---------------------------------------------------------------------------


def _spec_json(spec):
    """JSON-safe canonical spec (private runtime line cache is excluded)."""
    public = {key: value for key, value in spec.items()
              if key not in ("package_by_id", "lines_by_pkg", "head_generation")}
    return encode(public)


def _load_order(db, order_id):
    order_id = _order_id(order_id)
    row = db.execute("SELECT * FROM resumption_order WHERE order_id=?", (order_id,)).fetchone()
    if row is None:
        raise ServiceError(404, "resumption_order_missing", f"Resumption order {order_id} was not found")
    return row


def _spec_from_row(row):
    spec = json.loads(row["payload"])
    spec["package_by_id"] = {pkg["package_id"]: pkg for pkg in spec["packages"]}
    return spec


def _prints(db, order_id):
    rows = db.execute(
        "SELECT * FROM package_print WHERE order_id=? ORDER BY day_index", (order_id,)).fetchall()
    return [dict(row) for row in rows]


def _readings(db, order_id, class_id=None):
    if class_id is None:
        rows = db.execute(
            "SELECT * FROM class_reading WHERE order_id=? ORDER BY reading_date,location",
            (order_id,)).fetchall()
    else:
        rows = db.execute(
            "SELECT * FROM class_reading WHERE order_id=? AND class_id=? ORDER BY reading_date,location",
            (order_id, class_id)).fetchall()
    return [dict(row) for row in rows]


def _operative_combo(row, decision):
    """The frontier combination currently operative on the order.

    The issuance document (``decision['signed']`` and ``decision['plans']``)
    stays immutable for the teacher's readback; a pre-print re-selection via
    ``select-resumption-combo`` changes which frontier evidence the print room
    follows.
    """
    key = row["selected_key"] or decision["signed_key"]
    return next((combo for combo in decision["frontier"] if combo["key"] == key),
                decision["signed"])


def effective_schedule(row, decision):
    """Day-index -> package id the print room follows right now.

    Before the letter is recorded, only the identical pre-reveal prefix is a
    committed schedule; on/after the reveal day a day is also committable when
    the two signing-time branch plans agree on it (the signed group's evidence
    coincides).  Branch-divergent days stay closed until the reveal action
    selects the letter.
    """
    if row["remaining"]:
        remaining = json.loads(row["remaining"])
        return list(remaining["daily_packages"]), "remaining"
    if row["revealed_letter"]:
        return list(decision["plans"][row["revealed_letter"]]), f"signed:{row['revealed_letter']}"
    combo = _operative_combo(row, decision)
    reveal_index = decision["reveal_index"]
    plan_a = [entry["package_id"] for entry in combo["schedules"]["A"]]
    plan_b = [entry["package_id"] for entry in combo["schedules"]["B"]]
    schedule = []
    for day_index in range(len(decision["days"])):
        if day_index < reveal_index or plan_a[day_index] == plan_b[day_index]:
            schedule.append(plan_a[day_index])
        else:
            schedule.append(None)
    return schedule, "common_prefix"


def _authoritative_packages(row, decision):
    return effective_schedule(row, decision)


def _next_printable(row, spec, decision, prints):
    days = spec["days"]
    printed_days = {print_row["day_index"] for print_row in prints}
    schedule, source = effective_schedule(row, decision)
    next_day = next((d for d in range(len(days)) if d not in printed_days), None)
    if next_day is None:
        return {"completed": True, "source": source, "printed_days": sorted(printed_days)}
    candidate = schedule[next_day] if next_day < len(schedule) else None
    future_package = None
    for d in range(next_day, len(days)):
        pid = schedule[d] if d < len(schedule) else None
        if pid:
            future_package = {"day_index": d, "date": days[d], "package_id": pid,
                              "revision": spec["package_by_id"][pid]["revision"]}
            break
    combo = _operative_combo(row, decision)
    plan_a = [entry["package_id"] for entry in combo["schedules"]["A"]]
    plan_b = [entry["package_id"] for entry in combo["schedules"]["B"]]
    divergent = (row["revealed_letter"] is None
                 and next_day >= decision["reveal_index"]
                 and plan_a[next_day] != plan_b[next_day])
    blocked_reason = "awaiting_reveal" if divergent else ("idle_day" if candidate is None else None)
    return {
        "completed": False,
        "source": source,
        "next_day_index": next_day,
        "next_date": days[next_day],
        "scheduled_package_id": candidate,
        "scheduled_package": candidate,
        "printable": candidate is not None and not divergent,
        "blocked_reason": blocked_reason,
        "reveal_pending": divergent,
        "next_package": future_package,
        "printed_days": sorted(printed_days),
    }


def order_document(db, row=None, order_id=None):
    if row is None:
        row = _load_order(db, order_id)
    spec = _spec_from_row(row)
    decision = json.loads(row["decision"])
    prints = _prints(db, row["order_id"])
    readings = _readings(db, row["order_id"])
    selected_key = row["selected_key"] or decision["signed_key"]
    operative = next((combo for combo in decision["frontier"]
                      if combo["key"] == selected_key), decision["signed"])
    remaining = json.loads(row["remaining"]) if row["remaining"] else None
    head = projection.head(db)
    return {
        "order_id": row["order_id"],
        "id": row["order_id"],
        "scope": row["scope"],
        "status": row["status"],
        "sign_date": row["sign_date"],
        "today": row["sign_date"],
        "days": json.loads(row["days"]),
        "reveal_date": row["reveal_date"],
        "reveal_index": decision["reveal_index"],
        "revealed_letter": row["revealed_letter"],
        "revealed_at": row["revealed_at"],
        "created_at": row["created_at"],
        "selected_key": selected_key,
        "signed_key": decision["signed_key"],
        "operative_signed": operative,
        "operative_plans": operative["schedules"],
        "signed": decision["signed"],
        "frontier": decision["frontier"],
        "combinations": decision["combinations"],
        "pareto_frontier": decision["pareto_frontier"],
        "options": decision.get("options", decision["frontier"]),
        "arrangements": decision.get("arrangements", decision["frontier"]),
        "plans": decision["plans"],
        "plans_by_letter": decision.get("plans_by_letter", decision["plans"]),
        "original_plans": decision["plans"],
        "daily_packages": decision["daily_packages"],
        "common_prefix": decision["common_prefix"],
        "class_evaluations": decision["class_evaluations"],
        "signed_class_ids": operative["class_ids"],
        "class_count": operative["class_count"],
        "student_count": operative["student_count"],
        "classes_saved": operative["class_count"],
        "students_saved": operative["student_count"],
        "saved_classes": operative["class_count"],
        "saved_students": operative["student_count"],
        "spec": {key: value for key, value in spec.items()
                 if key not in ("package_by_id", "lines_by_pkg", "head_generation")},
        "packages": spec["packages"],
        "classes": spec["classes"],
        "letters": decision["letters"],
        "prints": prints,
        "printed_packages": prints,
        "readings": readings,
        "reading_slips": readings,
        "remaining_plan": remaining,
        "remaining": remaining,
        "next_printable": _next_printable(row, spec, decision, prints),
        "table_generation": head,
        "translation_table": {"generation": head, "scope": row["scope"],
                              "record_count": len(projection.view(db, head, row["scope"]))},
    }


def preview(db, data):
    """Compute the two letter sheets and the Pareto plan without persisting."""
    spec = normalize_spec(data)
    enrich_spec(db, spec)
    decision = solve(db, spec)
    return {
        "preview": True,
        "scope": spec["scope"],
        "sign_date": spec["sign_date"],
        "days": spec["days"],
        "reveal_date": spec["reveal_date"],
        "reveal_index": spec["reveal_index"],
        "letter_sheets": [
            {"letter": letter, "package_ids": spec["letters"][letter],
             "packages": [_public_package(spec, pid) for pid in spec["letters"][letter]]}
            for letter in LETTERS],
        "print_rules": {"max_packages": MAX_PACKAGES, "max_days": MAX_DAYS,
                        "one_package_per_day": True, "package_once": True,
                        "sheet_packages_from_reveal_morning": True,
                        "prefix_identical_before_reveal": True},
        **decision,
    }


def _public_package(spec, pid):
    pkg = spec["package_by_id"][pid]
    result = {key: value for key, value in pkg.items() if key != "entries"}
    if pkg.get("entries"):
        result["has_entries"] = True
    return result


def payload_digest(spec):
    from ..codec import payload_hash
    public = {key: value for key, value in spec.items()
              if key not in ("package_by_id", "lines_by_pkg", "head_generation")}
    return payload_hash(public)


def issue(db, data):
    """Create (or idempotently return) the signed resumption order."""
    requested_id = _pick(data, ("order_id", "order", "id", "order_no", "order_number"))
    spec = normalize_spec(data)
    if spec["order_id"] is None and requested_id is not None:
        spec["order_id"] = _order_id(requested_id)
    if spec["order_id"] is None:
        spec["order_id"] = "RO-" + hashlib.sha1(
            encode(data).encode("utf-8")).hexdigest()[:16].upper()
    order_id = spec["order_id"]
    former = db.execute("SELECT * FROM resumption_order WHERE order_id=?", (order_id,)).fetchone()
    if former is not None:
        stored_spec = _spec_from_row(former)
        if payload_digest(stored_spec) != payload_digest(spec):
            raise ServiceError(409, "order_conflict",
                               "Order number already identifies another resumption specification")
        document = order_document(db, row=former)
        document["created"] = False
        return document
    enrich_spec(db, spec)
    decision = solve(db, spec)
    db.execute('''INSERT INTO resumption_order
        (order_id,scope,sign_date,days,reveal_date,reveal_index,payload,decision,selected_key,status)
        VALUES(?,?,?,?,?,?,?,?,?, 'signed')''',
        (order_id, spec["scope"], spec["sign_date"], encode(spec["days"]),
         spec["reveal_date"], spec["reveal_index"], _spec_json(spec), encode(decision),
         decision["signed_key"]))
    row = _load_order(db, order_id)
    document = order_document(db, row=row)
    document["created"] = True
    return document


def read(db, data):
    order_id = _pick(data, ("order_id", "order", "id", "order_no", "order_number", "单号"))
    if order_id is None:
        raise ValueError("order_id is required")
    return order_document(db, order_id=_order_id(order_id))


def list_orders(db, data):
    scope = _pick(data, ("scope",))
    limit = intake.integer(data.get("limit", 50), "limit", 1, 200)
    after = data.get("after")
    sql = ("SELECT order_id,scope,sign_date,reveal_date,status,revealed_letter,selected_key,created_at "
           "FROM resumption_order WHERE 1=1")
    params = []
    if scope is not None:
        scope = intake.identifier(scope, "scope")
        sql += " AND scope=?"
        params.append(scope)
    if after:
        intake.identifier(after, "after")
        sql += " AND order_id>?"
        params.append(after)
    sql += " ORDER BY order_id DESC LIMIT ?"
    params.append(limit + 1)
    rows = db.execute(sql, params).fetchall()
    selected = [dict(row) for row in rows[:limit]]
    return {"orders": selected, "next_after": selected[-1]["order_id"] if len(rows) > limit else None}


# ---------------------------------------------------------------------------
# Printing ledger
# ---------------------------------------------------------------------------


def _resolve_print_day(data, spec, schedule, prints):
    """Return (day_index, date, package_id) for a print submission."""
    pid = _pick(data, ("package_id", "package", "pkg", "package_code", "packet_id"))
    day_index = _pick(data, ("day_index", "day", "slot", "day_number"))
    print_date = _pick(data, ("date", "print_date", "printing_date", "day_date"))
    if day_index is not None:
        day_index = intake.integer(day_index, "day_index", 0, len(spec["days"]) - 1)
    if print_date is not None:
        print_date = _date_value(print_date, "print date")
        if day_index is None:
            if print_date not in spec["days"]:
                raise ValueError("print date must be one of the planned days")
            day_index = spec["days"].index(print_date)
    if pid is None and day_index is not None:
        pid = schedule[day_index] if day_index < len(schedule) else None
    if pid is None and day_index is None:
        raise ValueError("provide day_index/date or a package scheduled on the order")
    if pid is None:
        raise ValueError("package_id is required")
    pid = _code(pid, "package_id")
    if day_index is None:
        candidates = [d for d, scheduled in enumerate(schedule) if scheduled == pid]
        printed_days = {row["day_index"] for row in prints}
        candidates = [d for d in candidates if d not in printed_days]
        if not candidates:
            raise ValueError("package has no remaining scheduled print day on the order")
        day_index = candidates[0]
    print_date = spec["days"][day_index]
    return day_index, print_date, pid


def print_package(db, data):
    order_id = _order_id(_pick(data, ("order_id", "order", "id", "order_no")))
    row = _load_order(db, order_id)
    spec = _spec_from_row(row)
    decision = json.loads(row["decision"])
    prints = _prints(db, order_id)
    schedule, source = _authoritative_packages(row, decision)
    day_index, print_date, pid = _resolve_print_day(data, spec, schedule, prints)

    pkg = spec["package_by_id"].get(pid)
    if pkg is None:
        raise ServiceError(404, "package_missing", f"Package {pid} is not on order {order_id}")

    existing_pkg = next((p for p in prints if p["package_id"] == pid), None)
    existing_day = next((p for p in prints if p["day_index"] == day_index), None)
    if existing_pkg is not None:
        return _duplicate_print_response(row, existing_pkg, "package already printed")
    if existing_day is not None:
        if existing_day["package_id"] == pid:
            return _duplicate_print_response(row, existing_day, "same-day record already exists")
        raise ServiceError(409, "day_already_printed",
                           f"Day {print_date} already prints package {existing_day['package_id']}")

    if pkg["release_date"] and print_date < pkg["release_date"]:
        raise ServiceError(409, "package_not_released",
                           f"Package {pid} is not printable before {pkg['release_date']} "
                           f"(reveal {spec['reveal_date']})")

    # The print must follow the order's authoritative daily package number:
    # the common pre-reveal prefix, the agreed reveal-day commitment, or the
    # revealed letter's (replanned) remainder.
    expected = schedule[day_index] if day_index < len(schedule) else None
    if expected != pid:
        if (row["revealed_letter"] is None and day_index >= decision["reveal_index"]
                and decision["plans"]["A"][day_index]["package_id"] !=
                decision["plans"]["B"][day_index]["package_id"]):
            raise ServiceError(409, "awaiting_reveal",
                               f"Day {print_date} differs between the two possible letters; "
                               "reveal the arriving letter before printing this day")
        raise ServiceError(409, "schedule_mismatch",
                           f"Order {order_id} schedules {expected or 'an idle day'} on {print_date}; "
                           f"submitted {pid}")

    operator = intake.text(_pick(data, ("operator", "printer", "submitted_by", "clerk", "printed_by"))
                          or "print-room", "operator", 80)
    request_ref = _pick(data, ("request_id", "idempotency_key", "request_ref"))
    if request_ref is not None:
        request_ref = intake.text(request_ref, "request_ref", 128)

    generation, revision = _publish_package(db, order_id, pkg)
    db.execute('''INSERT INTO package_print
        (order_id,day_index,print_date,package_id,letter,generation,revision,operator,request_ref)
        VALUES(?,?,?,?,?,?,?,?,?)''',
        (order_id, day_index, print_date, pid,
         row["revealed_letter"], generation, revision, operator, request_ref))
    print_row = dict(db.execute("SELECT * FROM package_print WHERE order_id=? AND package_id=?",
                                (order_id, pid)).fetchone())
    fresh_row = _load_order(db, order_id)
    return _print_response(db, fresh_row, spec, decision, print_row, created=True)


def _publish_package(db, order_id, pkg):
    """Publish package correction rows through the revision fence.

    Returns ``(generation, revision)``.  Edition-backed packages project the
    staged edition; inline entries are staged under a deterministic
    order-scoped edition id first; declared-only packages take effect at the
    current table head with their stated revision.
    """
    pid = pkg["package_id"]
    revision = pkg["revision"]
    if pkg.get("edition"):
        edition = pkg["edition"]
        if db.execute("SELECT 1 FROM import_commit WHERE edition=?", (edition,)).fetchone():
            raise ServiceError(409, "package_already_published",
                               f"Edition {edition} already has a publication generation")
        result = projection.project(db, {"edition": edition,
                                          "expected_generation": projection.head(db)})
        return result["generation"], revision
    if pkg.get("entries"):
        edition = "ro" + hashlib.sha1(f"{order_id}\0{pid}".encode("utf-8")).hexdigest()[:16]
        if db.execute("SELECT digest FROM feed_delivery WHERE edition=?", (edition,)).fetchone() is None:
            intake.stage(db, {"edition": edition,
                              "source": f"resumption order {order_id} package {pid}",
                              "entries": pkg["entries"]})
        result = projection.project(db, {"edition": edition,
                                          "expected_generation": projection.head(db)})
        return result["generation"], revision
    return projection.head(db), revision


def _duplicate_print_response(row, print_row, note):
    """Compact idempotent reply for a retry/duplicate submission.

    The original submission's response already carries the reconciliation;
    retries only need the durable ledger record so concurrent clerks and
    retries never republish.
    """
    record = dict(print_row)
    return {
        "order_id": row["order_id"],
        "printed": True,
        "created": False,
        "already_printed": True,
        "note": note,
        "print": record,
        "print_record": record,
        "generation": record.get("generation"),
        "revision": record.get("revision"),
    }


def _print_response(db, row, spec, decision, print_row, created, note=None):
    document = order_document(db, row=row)
    reconciliation = reconcile_document(db, row, spec, decision)
    return {
        "order_id": row["order_id"],
        "printed": True,
        "created": created,
        "already_printed": not created,
        "note": note,
        "print": print_row,
        "print_record": print_row,
        "generation": print_row.get("generation"),
        "revision": print_row.get("revision"),
        "reconciliation": reconciliation,
        "order": document,
    }


def reconcile(db, data):
    order_id = _order_id(_pick(data, ("order_id", "order", "id")))
    row = _load_order(db, order_id)
    spec = _spec_from_row(row)
    decision = json.loads(row["decision"])
    return reconcile_document(db, row, spec, decision)


def _package_lines(db, spec, pkg):
    if pkg.get("entries"):
        lines = []
        for entry in pkg["entries"]:
            entity, revision, payload = intake.clean(entry)
            lines.append((entity, revision, json.loads(payload) if payload is not None else None))
        return lines
    if pkg.get("edition"):
        feed_rows = db.execute(
            "SELECT entity,revision,payload FROM feed_line WHERE edition=? ORDER BY position",
            (pkg["edition"],)).fetchall()
        return [(r["entity"], r["revision"], json.loads(r["payload"]) if r["payload"] else None)
                for r in feed_rows]
    return []


def reconcile_document(db, row, spec, decision):
    prints = _prints(db, row["order_id"])
    schedule, source = _authoritative_packages(row, decision)
    alignment = []
    mismatches = []
    for print_row in prints:
        d = print_row["day_index"]
        expected = schedule[d] if d < len(schedule) else None
        matches = expected == print_row["package_id"]
        alignment.append({"day_index": d, "date": print_row["print_date"],
                          "printed_package_id": print_row["package_id"],
                          "scheduled_package_id": expected, "matches_order": matches,
                          "generation": print_row["generation"], "revision": print_row["revision"]})
        if not matches:
            mismatches.append({"kind": "package_schedule_mismatch", "day_index": d,
                               "printed": print_row["package_id"], "scheduled": expected})
    if len({p["package_id"] for p in prints}) != len(prints):
        mismatches.append({"kind": "duplicate_package_print"})
    if len({p["day_index"] for p in prints}) != len(prints):
        mismatches.append({"kind": "duplicate_day_print"})
    head = projection.head(db)
    signed_ids = _operative_ids(row, decision)
    pins = _pins_by_class(db, row["order_id"])
    spec["lines_by_pkg"] = {pkg["package_id"]: _package_lines(db, spec, pkg)
                            for pkg in spec["packages"]}
    episode_map = episode_map_for(spec, db)
    models = {c["class_id"]: c for c in spec["classes"]}
    full_schedule = [None] * len(spec["days"])
    for print_row in prints:
        full_schedule[print_row["day_index"]] = print_row["package_id"]
    for d, pid in enumerate(schedule):
        if full_schedule[d] is None and d < len(full_schedule):
            full_schedule[d] = pid
    required_locs = sorted({s["location"] for c in spec["classes"] for s in c["spots"]})
    base_material = {r["id"]: r for r in projection.view(db, head, spec["scope"])}
    traj = trajectory(spec, base_material, tuple(full_schedule), required_locs)
    signed_guarantees = []
    for cid in signed_ids:
        cls = models[cid]
        model = {**cls, "spots": []}
        for spot in cls["spots"]:
            eps = episode_map.get(spot["location"], [])
            model["spots"].append({**spot, "episodes": eps,
                                   "encounter_count": encounter_count(cls, spot, eps)})
        evaluation = evaluate_class(model, traj, spec["days"], pins.get(cid, []))
        signed_guarantees.append({"class_id": cid, "guaranteed": evaluation["eligible"],
                                  "reasons": evaluation["reasons"]})
        if not evaluation["eligible"]:
            mismatches.append({"kind": "signed_class_not_guaranteed", "class_id": cid,
                               "reasons": evaluation["reasons"]})
    return {
        "order_id": row["order_id"],
        "ok": not mismatches,
        "source_schedule": source,
        "translation_table": {"generation": head, "scope": row["scope"],
                              "revision": max((p["revision"] or 0) for p in prints) if prints else None},
        "table_generation": head,
        "printed_packages": [dict(p) for p in prints],
        "today_printed": [dict(p) for p in prints],
        "schedule_alignment": alignment,
        "signed_classes": signed_guarantees,
        "mismatches": mismatches,
    }


def _operative_ids(row, decision):
    return list(_operative_combo(row, decision)["class_ids"])


# ---------------------------------------------------------------------------
# Letter reveal and remaining-day replanning
# ---------------------------------------------------------------------------


def _pins_by_class(db, order_id):
    pins = defaultdict(list)
    for reading in _readings(db, order_id):
        pins[reading["class_id"]].append(
            {"reading_date": reading["reading_date"], "location": reading["location"],
             "meaning": reading["meaning"]})
    return dict(pins)


def _compute_remaining(db, row, spec, decision, letter=None):
    prints = _prints(db, row["order_id"])
    printed = {p["day_index"]: p["package_id"] for p in prints}
    letter = letter or row["revealed_letter"]
    if letter not in LETTERS:
        raise ServiceError(409, "letter_not_revealed",
                           "Remaining days can only be planned once a correction letter is revealed")
    pins = _pins_by_class(db, row["order_id"])
    spec["lines_by_pkg"] = {pkg["package_id"]: _package_lines(db, spec, pkg)
                            for pkg in spec["packages"]}
    episode_map = episode_map_for(spec, db)

    models = {}
    for cls in spec["classes"]:
        spots = []
        for spot in cls["spots"]:
            eps = episode_map.get(spot["location"], [])
            spots.append({**spot, "episodes": eps,
                           "encounter_count": encounter_count(cls, spot, eps)})
        models[cls["class_id"]] = {**cls, "spots": spots}
    required_locs = sorted({s["location"] for c in spec["classes"] for s in c["spots"]})
    base_material = {r["id"]: r for r in projection.view(db, projection.head(db), spec["scope"])}

    signed_ids = _operative_ids(row, decision)

    def evaluate_sequence(sequence, class_ids):
        traj = trajectory(spec, base_material, sequence, required_locs)
        return {cid: evaluate_class(models[cid], traj, spec["days"], pins.get(cid, []))
                for cid in class_ids}

    candidates = []
    for sequence in enumerate_schedules(spec, letter):
        if any(sequence[d] != pid for d, pid in printed.items()):
            continue
        evals = evaluate_sequence(sequence, signed_ids)
        covered = [cid for cid in signed_ids if evals[cid]["eligible"]]
        students = sum(models[cid]["students"] for cid in covered)
        candidates.append((sequence, evals, covered, students))
    if not candidates:
        raise ServiceError(409, "no_remaining_schedule",
                           "No remaining schedule respects the printed days and reading pins")

    full_cover = next((candidate for candidate in candidates
                      if len(candidate[2]) == len(signed_ids)), None)
    if full_cover is not None:
        sequence, evals, covered, students = full_cover
        closed_early = []
    else:
        candidates.sort(key=lambda item: (-len(item[2]), -item[3],
                                          tuple(x or "" for x in item[0])))
        sequence, evals, covered, students = candidates[0]
        closed_early = []
        for cid in signed_ids:
            if cid not in covered:
                # The class is impossible under every consistent remainder;
                # aggregate the obstacles so the order shows why it is signed off.
                reason_union = sorted({reason for candidate in candidates
                                       for reason in candidate[1][cid]["reasons"]})
                closed_early.append({"class_id": cid,
                                     "reasons": reason_union,
                                     "best_effort_reasons": evals[cid]["reasons"],
                                     "spots": [spot for spot in evals[cid]["spots"]
                                               if not spot["tolerance_ok"]
                                               or not spot["unique_every_day"]
                                               or spot["pin_failures"]]})
    schedule_entries = day_entries(spec, sequence)
    printed_generations = {p["day_index"]: p.get("generation") for p in prints}
    for entry in schedule_entries:
        if entry["day_index"] in printed_generations:
            entry["printed"] = True
            entry["generation"] = printed_generations[entry["day_index"]]
    pin_checks = []
    for cid in signed_ids:
        for pin in pins.get(cid, []):
            spot_eval = next((s for s in evals[cid]["spots"] if s["location"] == pin["location"]), None)
            preserved = bool(spot_eval and not spot_eval["pin_failures"])
            pin_checks.append({"class_id": cid, "location": pin["location"],
                               "taught_meaning": pin["meaning"], "preserved": preserved})
    return {
        "letter": letter,
        "schedule": schedule_entries,
        "daily_packages": list(sequence),
        "continued_class_ids": covered,
        "continued_class_count": len(covered),
        "continued_student_count": students,
        "closed_early": closed_early,
        "pin_checks": pin_checks,
        "printed_days": sorted(printed.keys()),
        "rearranged_remaining_days": [e["date"] for e in schedule_entries
                                      if e["day_index"] not in printed and e["package_id"]],
    }


def reveal_letter(db, data):
    order_id = _order_id(_pick(data, ("order_id", "order", "id")))
    row = _load_order(db, order_id)
    raw_letter = str(_pick(data, ("letter", "revealed_letter", "arrived_letter", "choice"))).strip().upper()
    letter = {"A": "A", "B": "B", "FIRST": "A", "SECOND": "B", "ONE": "A", "TWO": "B"}.get(raw_letter)
    if letter not in LETTERS:
        raise ValueError("letter must be A or B")
    if row["revealed_letter"] is not None:
        if row["revealed_letter"] != letter:
            raise ServiceError(409, "letter_already_revealed",
                               f"Order {order_id} already received letter {row['revealed_letter']}")
        document = order_document(db, row=row)
        document["already_revealed"] = True
        return document
    spec = _spec_from_row(row)
    decision = json.loads(row["decision"])
    remaining = _compute_remaining(db, row, spec, decision, letter=letter)
    db.execute("UPDATE resumption_order SET revealed_letter=?, revealed_at=CURRENT_TIMESTAMP, remaining=? "
               "WHERE order_id=?", (letter, encode(remaining), order_id))
    fresh = _load_order(db, order_id)
    document = order_document(db, row=fresh)
    document["revealed"] = True
    return document


def replan(db, data):
    order_id = _order_id(_pick(data, ("order_id", "order", "id")))
    row = _load_order(db, order_id)
    if row["revealed_letter"] is None:
        raise ServiceError(409, "letter_not_revealed",
                           "Remaining days can only be rearranged after the correction letter is revealed")
    spec = _spec_from_row(row)
    decision = json.loads(row["decision"])
    remaining = _compute_remaining(db, row, spec, decision)
    db.execute("UPDATE resumption_order SET remaining=? WHERE order_id=?",
               (encode(remaining), order_id))
    return order_document(db, row=_load_order(db, order_id))


def select_combo(db, data):
    order_id = _order_id(_pick(data, ("order_id", "order", "id")))
    row = _load_order(db, order_id)
    if _prints(db, order_id):
        raise ServiceError(409, "order_already_printing",
                           "The signed arrangement cannot change after a package has been printed")
    decision = json.loads(row["decision"])
    key = _pick(data, ("key", "combo_key", "combination"))
    class_ids = _pick(data, ("class_ids", "classes", "choose", "selected"))
    if key is None and isinstance(class_ids, list):
        wanted = set(class_ids)
        match = next((combo for combo in decision["frontier"]
                      if set(combo["class_ids"]) == wanted), None)
        if match is None:
            raise ServiceError(409, "combination_not_on_frontier",
                               "The selected class group is not a non-dominated combination on the order")
        key = match["key"]
    if key is not None:
        key = str(key).replace(" ", "")
        if not any(combo["key"].replace(" ", "") == key for combo in decision["frontier"]):
            raise ServiceError(409, "combination_not_on_frontier", "Unknown combination key")
        db.execute("UPDATE resumption_order SET selected_key=? WHERE order_id=?",
                   (key, order_id))
    return order_document(db, row=_load_order(db, order_id))


# ---------------------------------------------------------------------------
# Teacher reading slips (pinned readings)
# ---------------------------------------------------------------------------


def record_reading(db, data):
    order_id = _order_id(_pick(data, ("order_id", "order", "id")))
    row = _load_order(db, order_id)
    spec = _spec_from_row(row)
    class_id = _code(_pick(data, ("class_id", "class", "id", "group_id")), "class_id")
    cls = next((c for c in spec["classes"] if c["class_id"] == class_id), None)
    if cls is None:
        raise ServiceError(404, "class_missing", f"Class {class_id} is not on order {order_id}")
    spot_raw = _pick(data, ("spot", "identity", "spot_ref"))
    location_raw = _pick(data, ("location", "doubt"))
    if spot_raw is None and location_raw is not None:
        spot_raw = {"location": location_raw}
    if spot_raw is None:
        # Allow the spot coordinates to be flat on the reading request.
        if any(key in data for key in ("cells", "braille", "token", "label", "word",
                                      "position", "context", "score_position", "symbol")):
            spot_raw = data
        else:
            raise ValueError("a spot (location or position plus cells/label) is required")
    identity = doubt.normalize_identity(spot_raw, spec["scope"])
    declared = {spot["location"] for spot in cls["spots"]}
    if identity["location"] not in declared:
        raise ValueError(f"Spot {identity['location']} is not one of class {class_id}'s required spots")
    reading_date = _pick(data, ("reading_date", "date", "day", "class_date"))
    reading_date = _date_value(reading_date, "reading date") if reading_date is not None else cls["start_date"]
    meaning = intake.text(_pick(data, ("meaning", "read_meaning", "observed_meaning",
                                       "actual_meaning", "read_as", "reading")), "read meaning", 140)
    recorded_by = intake.text(_pick(data, ("teacher", "recorded_by", "operator", "reader"))
                              or "teacher", "teacher", 80)
    former = db.execute('''SELECT meaning,recorded_by FROM class_reading
        WHERE order_id=? AND class_id=? AND reading_date=? AND location=?''',
        (order_id, class_id, reading_date, identity["location"])).fetchone()
    created = False
    if former is None:
        db.execute('''INSERT INTO class_reading
            (order_id,class_id,reading_date,location,meaning,recorded_by) VALUES(?,?,?,?,?,?)''',
            (order_id, class_id, reading_date, identity["location"], meaning, recorded_by))
        created = True
    elif former["meaning"] != meaning:
        raise ServiceError(409, "reading_conflict",
                           "The reading slip already records a different meaning for this spot/day")
    reading = dict(db.execute('''SELECT * FROM class_reading
        WHERE order_id=? AND class_id=? AND reading_date=? AND location=?''',
        (order_id, class_id, reading_date, identity["location"])).fetchone())
    decision = json.loads(row["decision"])
    preservation = _check_pin_preservation(db, spec, decision,
                                           class_id, identity["location"], reading_date, meaning)
    return {"order_id": order_id, "reading": reading, "created": created,
            "pin_preservation": preservation,
            "readings": _readings(db, order_id)}


def _check_pin_preservation(db, spec, decision, class_id, location, reading_date, meaning):
    """Check the taught reading against both signing-time branch schedules."""
    pins = {class_id: [{"reading_date": reading_date, "location": location, "meaning": meaning}]}
    result = {}
    spec["lines_by_pkg"] = {pkg["package_id"]: _package_lines(db, spec, pkg)
                            for pkg in spec["packages"]}
    episode_map = episode_map_for(spec, db)
    cls = next(c for c in spec["classes"] if c["class_id"] == class_id)
    model = {**cls, "spots": []}
    for spot in cls["spots"]:
        eps = episode_map.get(spot["location"], [])
        model["spots"].append({**spot, "episodes": eps,
                               "encounter_count": encounter_count(cls, spot, eps)})
    required = sorted({s["location"] for s in model["spots"]})
    base = {r["id"]: r for r in projection.view(db, projection.head(db), spec["scope"])}
    for letter in LETTERS:
        sequence = tuple(decision["daily_packages"][letter])
        traj = trajectory(spec, base, sequence, required)
        evaluation = evaluate_class(model, traj, spec["days"], pins[class_id])
        spot_eval = next(s for s in evaluation["spots"] if s["location"] == location)
        result[letter] = {"preserved": not spot_eval["pin_failures"],
                          "pin_failures": spot_eval["pin_failures"]}
    result["preserved_under_both"] = all(result[L]["preserved"] for L in LETTERS)
    return result


def read_readings(db, data):
    order_id = _order_id(_pick(data, ("order_id", "order", "id")))
    _load_order(db, order_id)
    return {"order_id": order_id, "readings": _readings(db, order_id)}

