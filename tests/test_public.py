"""Public contract tests for reproducible build transcripts."""

from __future__ import annotations

import pytest

from reprobuild import (
    advance,
    canonical_env,
    compare_builds,
    normalize_path,
    normalize_record,
    parse_recipe,
    start_session,
)

HEX_A = "a" * 64
HEX_B = "b" * 64


def record(paths, size=10, digest=HEX_A, mode=0o644, mtime=None):
    entry = {
        "outputs": {
            path: {"sha256": digest, "size": size, "mode": mode} for path in paths
        }
    }
    if mtime is not None:
        entry["mtime"] = mtime
    return entry


def recipe(outputs=("bin/app",), env=None, epoch=42, steps=("make all",)):
    return {
        "name": "demo",
        "source_date_epoch": epoch,
        "env": dict(env or {}),
        "steps": list(steps),
        "outputs": list(outputs),
    }


def test_output_paths_are_relative_and_canonical() -> None:
    assert normalize_path("./lib///libc.so") == "lib/libc.so"
    with pytest.raises(ValueError):
        normalize_path("lib/../escape")
    with pytest.raises(ValueError):
        normalize_path("/absolute")


def test_environment_is_canonicalised_and_pinned() -> None:
    assert canonical_env({"Build_Host": "ci-7", "tz": "UTC"}) == {
        "LC_ALL": "C",
        "TZ": "UTC",
    }
    with pytest.raises(ValueError):
        canonical_env({"lc_all": "en_US.UTF-8"})


def test_records_are_pinned_to_the_source_epoch() -> None:
    pinned = normalize_record(record(["bin/app"], mtime=1700000000), 42)
    assert pinned["mtime"] == 42
    assert pinned["outputs"]["bin/app"]["mode"] == 0o644
    with pytest.raises(ValueError):
        normalize_record(record(["bin/app"], mode=0o2755), 42)


def test_stages_advance_one_step_at_a_time() -> None:
    session = start_session(recipe())
    with pytest.raises(ValueError):
        advance(session, "sealed")
    assert session["stage"] == "collected"
    step = advance(session, "normalized", record(["bin/app"]))
    assert step["stage"] == "normalized"
    assert step["record"]["mtime"] == 42
    with pytest.raises(ValueError):
        advance(step, "collected")


def test_comparison_reports_size_only_changes() -> None:
    left = normalize_record(record(["bin/app"], size=10), 42)
    right = normalize_record(record(["bin/app"], size=11), 42)
    diff = compare_builds(left, right)
    assert diff["equal"] is False
    assert diff["changed"] == [{"path": "bin/app", "fields": ["size"]}]