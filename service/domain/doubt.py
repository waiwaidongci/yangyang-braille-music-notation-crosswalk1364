"""Episode-level doubt tracking for score notation ambiguities.

A doubt is identified by four coordinates:

* the score collection / edition scope (``scope``, 谱集),
* the table language (``language``, 语种),
* the score position / notation context (``context``, 谱位),
* the queried Braille cell or folded word name (``value``, 盲文或词名).

The legacy tracker counted every check report that mentioned a location, so a
single ambiguity that stayed unresolved across four editions was reported four
times.  Here consecutive edition generations on which the identity still maps
to several meanings are folded into one *episode*.  A generation on which the
symbol reads clearly closes the episode; a later collision starts a new
(recurrence) episode.  Editions without a recorded check report are rebuilt
from the durable publication history ("漏查的版也算"), so a missed check can
neither split an episode nor hide its span.
"""
from collections import OrderedDict

from ..errors import ServiceError
from . import intake, semantics

#: The legacy flat location encoding used inside integrity reports.
LOCATION_SEP = "/"


def make_location(language, context, key_kind, value):
    return f"{language}{LOCATION_SEP}{context}{LOCATION_SEP}{key_kind}{LOCATION_SEP}{value}"


def parse_location(location):
    """Parse ``language/context/key_kind/value`` back into identity parts."""
    if not isinstance(location, str):
        raise ValueError("doubt location must be a string")
    parts = location.split(LOCATION_SEP, 3)
    if len(parts) != 4 or not all(parts):
        raise ValueError(f"malformed doubt location: {location!r}")
    language, context, key_kind, value = parts
    if language not in semantics.LANGUAGES:
        raise ValueError(f"unknown doubt language in location: {location}")
    if context not in semantics.CONTEXTS:
        raise ValueError(f"unknown score position in location: {location}")
    if key_kind not in ("cells", "label"):
        raise ValueError(f"unknown key kind in location: {location}")
    return {"language": language, "context": context, "key_kind": key_kind, "value": value}


def _canonical_value(key_kind, value):
    if key_kind == "cells":
        return semantics.token(value)
    return semantics.label(value)


def _first_present(raw, keys):
    for key in keys:
        if key in raw and raw[key] is not None:
            return raw[key]
    return None


def normalize_identity(raw, scope=None, default_context="pitch"):
    """Normalize a spot/doubt reference into the canonical identity shape.

    Accepts either a flat location string or an object using the operator
    vocabulary (``position``/``context``, ``language``/``lang``,
    ``cells``/``braille``/``token`` or ``label``/``word``/``name``).
    """
    if isinstance(raw, str):
        identity = parse_location(raw)
    elif isinstance(raw, dict):
        nested = _first_present(raw, ("identity",))
        location = _first_present(raw, ("location", "key"))
        if isinstance(nested, dict):
            return normalize_identity(nested, scope, default_context)
        if isinstance(location, dict):
            return normalize_identity(location, scope, default_context)
        has_position = _first_present(raw, ("context", "position", "score_position", "score_position_name"))
        if isinstance(location, str) and LOCATION_SEP in location and has_position is None:
            identity = parse_location(location)
        else:
            language = _first_present(raw, ("language", "lang", "table_language")) or "es"
            context = has_position or default_context
            if context not in semantics.CONTEXTS:
                raise ValueError(f"unknown score position/context: {context}")
            key_kind = _first_present(raw, ("key_kind", "kind", "key_type"))
            cells = _first_present(raw, ("cells", "braille", "token", "braille_token"))
            label = _first_present(raw, ("label", "word", "word_name", "name", "local_label"))
            symbol = _first_present(raw, ("symbol", "value", "notation"))
            if key_kind is None:
                key_kind = "cells" if cells is not None or (
                    symbol is not None and isinstance(symbol, str) and _looks_like_cells(symbol)) else "label"
            if key_kind == "cells":
                value_raw = cells if cells is not None else symbol
                if value_raw is None:
                    raise ValueError("spot requires a Braille cell or a word name")
                value = _canonical_value("cells", value_raw)
            else:
                value_raw = label if label is not None else symbol
                if value_raw is None:
                    raise ValueError("spot requires a Braille cell or a word name")
                value = _canonical_value("label", value_raw)
            identity = {"language": semantics.language(language),
                        "context": context, "key_kind": key_kind, "value": value}
    else:
        raise ValueError("doubt identity must be a location string or object")
    identity["location"] = make_location(
        identity["language"], identity["context"], identity["key_kind"], identity["value"])
    identity["scope"] = scope
    return identity


def _looks_like_cells(value):
    return bool(value) and all(0x2800 <= ord(ch) <= 0x28ff for ch in value)


def identity_of_location(location, scope=None):
    identity = parse_location(location)
    identity["location"] = location
    identity["scope"] = scope
    return identity


def commit_map(db):
    """generation -> publication commit metadata (edition may be a restore)."""
    rows = db.execute("SELECT generation, edition, reason FROM import_commit ORDER BY generation").fetchall()
    return {row["generation"]: {"edition": row["edition"], "reason": row["reason"]} for row in rows}


def checked_generations(db, scope, rule=semantics.INVARIANT):
    rows = db.execute(
        "SELECT DISTINCT generation FROM integrity_report WHERE scope=? AND rule=?",
        (scope, rule)).fetchall()
    return {row["generation"] for row in rows}


def ambiguity_states(db, scope, first_generation=1, last_generation=None):
    """Diagnose every published generation in [first, last].

    Returns an ordered mapping ``generation -> {location: finding}``.  This is
    the durable readback used to close episodes across editions that no
    proofreader report covers.
    """
    from . import projection  # local import: projection depends on semantics only

    head = projection.head(db)
    if head == 0:
        return OrderedDict()
    if last_generation is None:
        last_generation = head
    first_generation = intake.integer(first_generation, "from_generation", 1)
    last_generation = intake.integer(last_generation, "to_generation", 1)
    if first_generation > last_generation or last_generation > head:
        raise ServiceError(404, "generation_missing", "Requested edition range is not published")
    states = OrderedDict()
    for generation in range(first_generation, last_generation + 1):
        rows = projection.view(db, generation, scope)
        _, findings = semantics.diagnose(rows)
        states[generation] = {finding["location"]: finding for finding in findings}
    return states


def build_episodes(states, commits=None, checked=None):
    """Fold per-generation ambiguity sets into episodes per identity.

    ``states`` maps generation -> ``{location: finding}`` over a contiguous
    edition window.  Returns ``{location: [episode, ...]}`` ordered by start.
    """
    commits = commits or {}
    checked = checked or set()
    generations = list(states.keys())
    window_last = generations[-1] if generations else None
    episodes_by_location = {}
    locations = set()
    for state in states.values():
        locations.update(state.keys())
    for location in sorted(locations):
        episodes = []
        run_start = None
        run_last = None
        for generation in generations:
            ambiguous = location in states[generation]
            if ambiguous and run_start is None:
                run_start = generation
                run_last = generation
            elif ambiguous:
                run_last = generation
            elif run_start is not None:
                episodes.append(_episode(location, len(episodes) + 1, run_start, run_last,
                                        window_last, commits, checked, closed=True))
                run_start = run_last = None
        if run_start is not None:
            episodes.append(_episode(location, len(episodes) + 1, run_start, run_last,
                                    window_last, commits, checked,
                                    closed=(run_last != window_last)))
        episodes_by_location[location] = episodes
    return episodes_by_location


def _episode(location, index, start, end, window_last, commits, checked, closed):
    generations = list(range(start, end + 1))
    in_run_checked = [g for g in generations if g in checked]
    in_run_missed = [g for g in generations if g not in checked]
    start_commit = commits.get(start, {})
    end_commit = commits.get(end, {})
    is_open = not closed and end == window_last
    return {
        "index": index,
        "identity": identity_of_location(location),
        "location": location,
        "start_generation": start,
        "end_generation": end,
        "start_edition": start_commit.get("edition"),
        "end_edition": end_commit.get("edition"),
        "generations": generations,
        "length_generations": len(generations),
        "checked_generations": in_run_checked,
        "missed_generations": in_run_missed,
        "checked_count": len(in_run_checked),
        "missed_count": len(in_run_missed),
        "open": is_open,
        "status": "ongoing" if is_open else "resolved",
        "recurrence": index > 1,
    }


def episode_map(db, scope, first_generation=1, last_generation=None):
    """Convenience: full episode map plus supporting edition metadata."""
    states = ambiguity_states(db, scope, first_generation, last_generation)
    commits = commit_map(db)
    checked = checked_generations(db, scope)
    return build_episodes(states, commits, checked), states, commits, checked


def read_episodes(db, data):
    """Read back every episode (and edition-by-edition state) for a scope."""
    scope = intake.identifier(data.get("scope"), "scope")
    from . import projection

    head = projection.head(db)
    first = intake.integer(data.get("from_generation", 1), "from_generation", 1)
    to_value = data.get("to_generation")
    last = head if to_value is None else intake.integer(to_value, "to_generation", 1)
    if head == 0:
        return {"scope": scope, "from_generation": first, "to_generation": last,
                "head_generation": 0, "checked_generations": [], "missed_generations": [],
                "identities": [], "entry_action": "issue-resumption-order"}
    if first > last:
        raise ValueError("from_generation must not be later than to_generation")
    if last > head:
        raise ServiceError(404, "generation_missing", "Requested edition was not published")
    wanted = None
    raw_identity = data.get("identity", data.get("location"))
    if raw_identity is not None:
        wanted = normalize_identity(raw_identity, scope)["location"]
    states = ambiguity_states(db, scope, first, last)
    commits = commit_map(db)
    checked = checked_generations(db, scope)
    episodes_map = build_episodes(states, commits, checked)
    identities = []
    locations = [wanted] if wanted else sorted(set(episodes_map) | {
        loc for state in states.values() for loc in state})
    for location in locations:
        episodes = episodes_map.get(location, [])
        edition_states = []
        for generation in range(first, last + 1):
            finding = states.get(generation, {}).get(location)
            commit = commits.get(generation, {})
            edition_states.append({
                "generation": generation,
                "edition": commit.get("edition"),
                "checked": generation in checked,
                "ambiguous": finding is not None,
                "meanings": list(finding["meanings"]) if finding else [],
            })
        last_episode = episodes[-1] if episodes else None
        identities.append({
            "identity": identity_of_location(location, scope),
            "location": location,
            "episodes": episodes,
            "episode_count": len(episodes),
            "edition_span": [first, last],
            "still_unresolved": bool(last_episode and last_episode["open"]),
            "recurred": len(episodes) > 1,
            "edition_states": edition_states,
        })
    return {
        "scope": scope,
        "from_generation": first,
        "to_generation": last,
        "head_generation": head,
        "checked_generations": sorted(checked & set(range(first, last + 1))),
        "missed_generations": sorted(g for g in range(first, last + 1) if g not in checked),
        "identities": identities,
        "entry_action": "issue-resumption-order",
    }
