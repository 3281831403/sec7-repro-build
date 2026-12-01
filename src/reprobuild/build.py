"""Reproducible build transcripts: recipe validation, record normalisation,
staged replay and order independent comparison.

Every stage of a rebuild produces a record; the transcript walks the fixed
stage order ``collected -> normalized -> replayed -> compared -> sealed`` and
never mutates a session that failed a check.
"""

from __future__ import annotations

import copy
import hashlib
import json
import re

STAGES = ("collected", "normalized", "replayed", "compared", "sealed")

VOLATILE_ENV = frozenset(
    {"BUILD_HOST", "BUILD_TIME", "BUILD_USER", "PWD", "OLDPWD", "RANDOM", "HOSTNAME"}
)
PINNED_ENV = {"TZ": "UTC", "LC_ALL": "C"}
MAX_EPOCH = 2 ** 32 - 1
FIELD_ORDER = ("mode", "sha256", "size")

_NAME = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}\Z")
_ENV_KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}\Z")
_HEX64 = re.compile(r"[0-9a-f]{64}\Z")


def _text(value, what):
    if not isinstance(value, str) or not value or "\x00" in value:
        raise ValueError("%s must be a non-empty string" % what)
    return value


def _whole(value, what):
    if not isinstance(value, int) or isinstance(value, bool):
        raise ValueError("%s must be an integer" % what)
    return value


def _digest(value):
    payload = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def normalize_path(path, what="path"):
    """Return the canonical relative form of a build output path.

    Paths are forward-slash separated relative paths. Consecutive separators
    are folded before any other judgement, single-dot segments are ignored,
    and a double-dot segment anywhere in the path is rejected.
    """
    text = _text(path, what)
    if "\\" in text:
        raise ValueError("%s must use forward slashes" % what)
    # Fold consecutive separators first so the relative/absolute judgement and
    # every segment check below act on the canonical form.
    while "//" in text:
        text = text.replace("//", "/")
    if text.startswith("/"):
        raise ValueError("%s must be relative" % what)
    parts = []
    for segment in text.split("/"):
        if segment in ("", "."):
            continue
        if segment == "..":
            raise ValueError("%s may not contain parent segments" % what)
        parts.append(segment)
    if not parts:
        raise ValueError("%s must name a file" % what)
    return "/".join(parts)


def canonical_env(env=None):
    """Return the canonical environment mapping used for the replay."""
    if env is None:
        env = {}
    if not isinstance(env, dict):
        raise ValueError("environment must be a mapping")
    collected = {}
    for key, value in env.items():
        if not isinstance(key, str) or not _ENV_KEY.match(key):
            raise ValueError("invalid environment key")
        if not isinstance(value, str) or "\x00" in value:
            raise ValueError("environment values must be strings")
        upper = key.upper()
        if upper in VOLATILE_ENV:
            continue
        if upper in collected and collected[upper] != value:
            raise ValueError("conflicting environment key: %s" % upper)
        collected[upper] = value
    for key, pinned in PINNED_ENV.items():
        if key in collected and collected[key] != pinned:
            raise ValueError("%s must be %s" % (key, pinned))
        collected.setdefault(key, pinned)
    return {key: collected[key] for key in sorted(collected)}


def parse_recipe(recipe):
    """Validate a build recipe and return its canonical form."""
    if not isinstance(recipe, dict):
        raise ValueError("recipe must be a mapping")
    name = recipe.get("name")
    if not isinstance(name, str) or not _NAME.match(name):
        raise ValueError("invalid recipe name")
    epoch = _whole(recipe.get("source_date_epoch"), "source_date_epoch")
    if not 0 <= epoch <= MAX_EPOCH:
        raise ValueError("source_date_epoch out of range")
    steps = recipe.get("steps")
    if not isinstance(steps, (list, tuple)) or not steps:
        raise ValueError("recipe needs build steps")
    clean_steps = []
    for step in steps:
        if not isinstance(step, str) or not step.strip():
            raise ValueError("empty build step")
        if step != step.strip():
            raise ValueError("build step has surrounding whitespace")
        clean_steps.append(step)
    outputs = recipe.get("outputs")
    if not isinstance(outputs, (list, tuple)) or not outputs:
        raise ValueError("recipe needs outputs")
    clean_outputs = []
    seen = set()
    for item in outputs:
        path = normalize_path(item, "output")
        if path in seen:
            raise ValueError("duplicate output path: %s" % path)
        seen.add(path)
        clean_outputs.append(path)
    if len(clean_outputs) > 64:
        raise ValueError("too many output paths")
    clean_outputs.sort()
    return {
        "name": name,
        "source_date_epoch": epoch,
        "env": canonical_env(recipe.get("env")),
        "steps": clean_steps,
        "outputs": clean_outputs,
    }


def normalize_record(record, epoch):
    """Return a canonical build record pinned to ``epoch``."""
    if not isinstance(record, dict):
        raise ValueError("record must be a mapping")
    epoch = _whole(epoch, "source_date_epoch")
    if not 0 <= epoch <= MAX_EPOCH:
        raise ValueError("source_date_epoch out of range")
    outputs = record.get("outputs")
    if not isinstance(outputs, dict) or not outputs:
        raise ValueError("record needs outputs")
    clean = {}
    for raw_path, entry in outputs.items():
        path = normalize_path(raw_path, "output")
        if path in clean:
            raise ValueError("duplicate output path: %s" % path)
        if not isinstance(entry, dict):
            raise ValueError("output entry must be a mapping")
        digest = entry.get("sha256")
        if not isinstance(digest, str) or not _HEX64.match(digest):
            raise ValueError("sha256 must be 64 lowercase hex digits")
        size = _whole(entry.get("size"), "size")
        if size < 0:
            raise ValueError("size must be non-negative")
        mode = _whole(entry.get("mode"), "mode")
        if not 0 <= mode <= 0o7777:
            raise ValueError("mode out of range")
        if mode & 0o7000:
            raise ValueError("mode may not set setuid, setgid or sticky bits")
        clean[path] = {"sha256": digest, "size": size, "mode": mode & 0o777}
    return {
        "source_date_epoch": epoch,
        "outputs": {key: clean[key] for key in sorted(clean)},
        "mtime": epoch,
    }


def _normalized_record(value, what):
    if not isinstance(value, dict) or not isinstance(value.get("outputs"), dict):
        raise ValueError("%s record must be a mapping" % what)
    epoch = _whole(value.get("source_date_epoch"), "%s source_date_epoch" % what)
    if not 0 <= epoch <= MAX_EPOCH:
        raise ValueError("%s source_date_epoch out of range" % what)
    if value.get("mtime") != epoch:
        raise ValueError("%s record is not normalized" % what)
    if value != normalize_record(value, epoch):
        raise ValueError("%s record is not normalized" % what)
    return value


def compare_builds(left, right):
    """Compare two normalized records by path and by field."""
    first = _normalized_record(left, "left")
    second = _normalized_record(right, "right")
    lout = first["outputs"]
    rout = second["outputs"]
    added = sorted(set(rout) - set(lout))
    removed = sorted(set(lout) - set(rout))
    changed = []
    for path in sorted(set(lout) & set(rout)):
        fields = [f for f in FIELD_ORDER if lout[path][f] != rout[path][f]]
        if fields:
            changed.append({"path": path, "fields": fields})
    return {
        "equal": not added and not removed and not changed,
        "added": added,
        "removed": removed,
        "changed": changed,
    }


def start_session(recipe):
    """Open a transcript for ``recipe`` at the collected stage."""
    data = parse_recipe(recipe)
    return {
        "stage": "collected",
        "recipe": data,
        "recipe_digest": _digest(data),
        "entries": [],
        "record": None,
        "replay": None,
        "diff": None,
        "seal_digest": None,
    }


def transcript_digest(session):
    """Digest the ordered stage entries of a session."""
    if not isinstance(session, dict) or not isinstance(session.get("entries"), list):
        raise ValueError("session must carry a transcript")
    return _digest([{"stage": item["stage"], "digest": item["digest"]} for item in session["entries"]])


def advance(session, stage, payload=None):
    """Return a new session moved exactly one stage forward."""
    if not isinstance(session, dict) or session.get("stage") not in STAGES:
        raise ValueError("session must be a live transcript")
    if not isinstance(stage, str) or stage not in STAGES:
        raise ValueError("unknown stage")
    current = session["stage"]
    current_index = STAGES.index(current)
    target_index = STAGES.index(stage)
    if target_index != current_index + 1:
        raise ValueError("stages must advance exactly one step at a time")
    state = copy.deepcopy(session)
    if stage == "normalized":
        state["record"] = normalize_record(payload, state["recipe"]["source_date_epoch"])
    elif stage == "replayed":
        replay = _normalized_record(payload, "replay")
        if set(replay["outputs"]) != set(state["record"]["outputs"]):
            raise ValueError("replay must cover the recipe outputs")
        state["replay"] = copy.deepcopy(replay)
    elif stage == "compared":
        if state["replay"] is None:
            raise ValueError("compare needs a replay record")
        state["diff"] = compare_builds(state["replay"], _normalized_record(payload, "peer"))
    else:
        if payload is not None:
            raise ValueError("sealing takes no payload")
        state["seal_digest"] = transcript_digest(state)
    if stage != "sealed":
        state["entries"].append(
            {
                "stage": stage,
                "digest": _digest(
                    {key: state[key] for key in ("record", "replay", "diff", "seal_digest")}
                ),
            }
        )
    state["stage"] = stage
    return state
