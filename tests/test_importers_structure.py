# ruff: noqa: E501  (dense mutation tables)
"""verify_suite/load_suite must validate structure, not merely hash consistency: every malformed
mutation below is RE-SEALED (both hashes recomputed) and must still fail with ImportError_."""

import copy
import json
from collections.abc import Callable
from typing import Any

import pytest
from importer_helpers import LIMITS, SOURCE, blob, custom_blob, custom_task, rec

from proving_ground.importers import (
    ImportError_,
    SelectionSpec,
    agent_view,
    dump_suite,
    import_custom_suite,
    import_swebench,
    load_suite,
    verify_suite,
)
from proving_ground.importers._common import seal

Mut = Callable[[dict[str, Any]], Any]


def sw() -> dict[str, Any]:
    return import_swebench(
        blob([rec(i, difficulty="easy") for i in range(1, 7)]), suite_id="s", suite_version="v1",
        source=SOURCE, limits=LIMITS, fmt="json", extra_fields=("difficulty",),
        selection=SelectionSpec(seed=2, sample_size=4, exclusions={"example__synthetic-lib-1": "why"}),
    )  # fmt: skip


def cu() -> dict[str, Any]:
    return import_custom_suite(
        custom_blob([custom_task(1), custom_task(2), custom_task(3), custom_task(4)]), suite_id="c",
        suite_version="v1", source=SOURCE, limits=LIMITS,
        selection=SelectionSpec(include_ids=("custom-1", "custom-2")),
    )  # fmt: skip


def t0(x: dict[str, Any]) -> dict[str, Any]:
    return x["tasks"][0]  # type: ignore[no-any-return]


def _drop(key: str) -> Mut:
    return lambda x: t0(x).pop(key)


def _set(key: str, value: Any) -> Mut:
    return lambda x: t0(x).__setitem__(key, value)


def _sc(key: str, value: Any) -> Mut:
    return lambda x: t0(x)["scoring"].__setitem__(key, value)


def _prov(path: str, value: Any) -> Mut:
    def m(x: dict[str, Any]) -> None:
        node = x["provenance"]
        *head, last = path.split(".")
        for h in head:
            node = node[h]
        node[last] = value

    return m


BOTH: dict[str, Mut] = {
    "missing repo": _drop("repo"), "missing scoring": _drop("scoring"),
    "missing limits": _drop("limits"), "missing controls": _drop("controls"),
    "missing environment": _drop("environment"), "missing issue": _drop("issue_text"),
    "unknown task field": _set("surprise", 1), "repo int": _set("repo", 5),
    "repo no slash": _set("repo", "nodash"), "scoring list": _set("scoring", []),
    "limits none": _set("limits", None), "limits missing key": lambda x: t0(x)["limits"].pop("pids"),
    "limit zero": lambda x: t0(x)["limits"].__setitem__("timeout_s", 0),
    "limit bool": lambda x: t0(x)["limits"].__setitem__("cpu_count", True),
    "limit nan": lambda x: t0(x)["limits"].__setitem__("max_cost_usd", float("nan")),
    "limit str": lambda x: t0(x)["limits"].__setitem__("memory_mb", "4096"),
    "short commit": _set("base_commit", "abc"), "upper commit": _set("base_commit", "A" * 40),
    "unsafe id": _set("task_id", "../evil"), "id with space": _set("task_id", "a b"),
    "id int": _set("task_id", 7), "wrong schema": _set("schema", "pg-suite-task/2"),
    "wrong source_kind": _set("source_kind", "other"), "empty issue": _set("issue_text", " "),
    "nul issue": _set("issue_text", "a\x00b"), "controls extra": lambda x: t0(x)["controls"].update(k=1),
    "unsafe gold patch": lambda x: t0(x)["controls"].__setitem__(
        "gold_patch", "diff --git a/../x b/../x\n"),
    "gold not diff": lambda x: t0(x)["controls"].__setitem__("gold_patch", "nope"),
    "empty f2p": _sc("fail_to_pass", []), "f2p not list": _sc("fail_to_pass", "t"),
    "f2p dup": _sc("fail_to_pass", ["a", "a"]),
    "f2p p2p overlap": lambda x: t0(x)["scoring"].update(fail_to_pass=["z"], pass_to_pass=["z"]),
    "bad kind": _sc("kind", "other"), "bad trust": _sc("trust", "trusted"),
    "bad representation": _sc("source_representation", {"FAIL_TO_PASS": "x", "PASS_TO_PASS": "list"}),
    "representation keys": _sc("source_representation", {}),
    "unsafe test file path": _sc("test_files", {"../evil.py": "x"}),
    "abs test file path": _sc("test_files", {"/etc/x": "x"}),
    "too many test files": _sc("test_files", {f"t{i}.py": "" for i in range(201)}),
    "scoring unknown field": _sc("extra", 1), "scoring missing field": lambda x: t0(x)["scoring"].pop("trust"),
    "tags not list": _set("tags", "a"), "tags huge": _set("tags", [str(i) for i in range(51)]),
    "extra not dict": _set("extra", []), "task not object": lambda x: x["tasks"].__setitem__(0, 5),
    "duplicate ids": lambda x: x["tasks"].append(copy.deepcopy(x["tasks"][0])),
    "unsorted tasks": lambda x: x["tasks"].reverse(),
    "no tasks": lambda x: x["tasks"].clear(), "tasks none": lambda x: x.__setitem__("tasks", None),
    "tasks dict": lambda x: x.__setitem__("tasks", {}),
    "included_ids mismatch": _prov("selection.included_ids", ["x"]),
    "bad importer_version": lambda x: x.__setitem__("importer_version", "pg-importers/0"),
    "bad kind field": lambda x: x.__setitem__("kind", "other"),
    "bad suite_id": lambda x: x.__setitem__("suite_id", "bad id"),
    "unknown top key": lambda x: x.__setitem__("signature", "x"),
    "provenance list": lambda x: x.__setitem__("provenance", []),
    "provenance unknown": _prov("surprise", 1),
    "source revision main": _prov("source.revision", "main"),
    "source bad date": _prov("source.acquired_on", "2026-02-30"),
    "source bad sha": _prov("source.sha256", "xyz"),
    "source bytes bool": _prov("source.bytes", True),
    "record_count low": _prov("source.record_count", 0),
    "record_count high": lambda x: x["provenance"]["source"].__setitem__(
        "record_count", x["provenance"]["source"]["record_count"] + 5),
    "terms bad status": _prov("source.terms_review.status", "maybe"),
    "terms reviewed no reviewer": lambda x: x["provenance"]["source"]["terms_review"].update(
        reviewer=None),
    "terms missing": lambda x: x["provenance"]["source"].pop("terms_review"),
    "terms wrong type": _prov("source.terms_review", "ok"),
    "method inconsistent": lambda x: x["provenance"]["selection"].update(
        method="all_remaining" if x["provenance"]["selection"]["method"] == "seeded_sample" else "seeded_sample"),
    "seed bool": _prov("selection.seed", True), "seed str": _prov("selection.seed", "1"),
    "sample_size zero": _prov("selection.sample_size", 0),
    "excluded not list": _prov("selection.excluded", {}),
    "excluded entry int": lambda x: x["provenance"]["selection"]["excluded"].append(3),
    "excluded bad reason": lambda x: x["provenance"]["selection"]["excluded"][0].__setitem__(
        "reason", "because"),
    "excluded duplicate": lambda x: x["provenance"]["selection"]["excluded"].append(
        copy.deepcopy(x["provenance"]["selection"]["excluded"][0])),
    "excluded overlaps included": lambda x: x["provenance"]["selection"]["excluded"].append(
        {"task_id": x["tasks"][0]["task_id"], "reason": "explicit_exclusion", "detail": "x"}),
    "excluded unsafe id": lambda x: x["provenance"]["selection"]["excluded"].append(
        {"task_id": "../x", "reason": "explicit_exclusion", "detail": "x"}),
    "excluded unsorted": lambda x: x["provenance"]["selection"]["excluded"].reverse(),
    "excluded detail empty": lambda x: x["provenance"]["selection"]["excluded"][0].__setitem__(
        "detail", "") if x["provenance"]["selection"]["excluded"][0]["reason"] == "explicit_exclusion"
    else (_ for _ in ()).throw(ImportError_("n/a")),
}  # fmt: skip

SW_ONLY: dict[str, Mut] = {
    "created_at bad": _set("created_at", "yesterday"), "created_at none": _set("created_at", None),
    "setup_commit bad": lambda x: t0(x)["environment"].__setitem__("setup_commit", "bad"),
    "image set": lambda x: t0(x)["environment"].__setitem__("image", "x@sha256:" + "a" * 64),
    "setup steps set": lambda x: t0(x)["environment"].__setitem__("setup_steps", ["rm -rf /"]),
    "image_status": lambda x: t0(x)["environment"].__setitem__("image_status", "pinned_digest"),
    "test_patch unsafe": _sc("test_patch", "diff --git a/../x b/../x\n"),
    "test_patch none": _sc("test_patch", None), "command set": _sc("command", "rm -rf /"),
    "test_files set": _sc("test_files", {"a.py": "x"}),
    "undeclared extra": lambda x: t0(x)["extra"].__setitem__("surprise", "x"),
    "extra non-scalar": lambda x: t0(x)["extra"].__setitem__("difficulty", {"a": [[]]}),
    "no gold patch": lambda x: t0(x)["controls"].clear(),
    "extra_fields type": _prov("extra_fields", "difficulty"),
    "swebench input_schema": lambda x: x["provenance"].__setitem__("input_schema", "x"),
}  # fmt: skip

CU_ONLY: dict[str, Mut] = {
    "image unpinned": lambda x: t0(x)["environment"].__setitem__("image", "python:3.12"),
    "image none": lambda x: t0(x)["environment"].__setitem__("image", None),
    "steps not list": lambda x: t0(x)["environment"].__setitem__("setup_steps", "make"),
    "steps huge": lambda x: t0(x)["environment"].__setitem__("setup_steps", ["s"] * 51),
    "setup_commit set": lambda x: t0(x)["environment"].__setitem__("setup_commit", "a" * 40),
    "empty command": _sc("command", ""), "command none": _sc("command", None),
    "test_patch set": _sc("test_patch", "diff --git a/x b/x\n"),
    "hints set": _set("hints_text", "hint"), "created_at set": _set("created_at", "2020-01-01"),
    "extra set": lambda x: t0(x)["extra"].__setitem__("k", 1),
    "representation json_string": _sc(
        "source_representation", {"FAIL_TO_PASS": "json_string", "PASS_TO_PASS": "list"}),
    "wrong input_schema": _prov("input_schema", "pg-custom-suite/2"),
}  # fmt: skip

CASES = (
    [("swebench", n, m) for n, m in {**BOTH, **SW_ONLY}.items()]
    + [("custom", n, m) for n, m in {**BOTH, **CU_ONLY}.items()]
)  # fmt: skip


@pytest.mark.parametrize(("kind", "name", "mutate"), CASES, ids=[f"{k}:{n}" for k, n, _ in CASES])
def test_resealed_malformed_suite_is_rejected(kind: str, name: str, mutate: Mut) -> None:
    base = sw() if kind == "swebench" else cu()
    verify_suite(base)
    suite = copy.deepcopy(base)
    resealed = False
    try:
        mutate(suite)
    except (IndexError, KeyError, ImportError_):
        pytest.skip("mutation not applicable to this fixture")
    if (
        "tasks_hash" in suite
        and "suite_hash" in suite
        and isinstance(suite.get("provenance"), dict)
    ):
        try:
            seal(suite)  # attacker recomputes BOTH hashes
            resealed = True
        except (TypeError, KeyError, ValueError):
            pass
    assert suite != base
    with pytest.raises(ImportError_) as err:
        verify_suite(suite)
    # the rejection must come from structure validation, not from a stale hash
    assert not resealed or "hash mismatch" not in str(err.value)
    try:
        payload = json.dumps(suite).encode()
    except (TypeError, ValueError):
        return
    with pytest.raises(ImportError_):
        load_suite(payload)
    with pytest.raises(ImportError_):
        dump_suite(suite)


def test_mutation_matrix_is_not_vacuous() -> None:
    """Guard against the matrix silently skipping: most mutations must apply to each kind."""
    applied = 0
    for kind, _name, mutate in CASES:
        suite = sw() if kind == "swebench" else cu()
        try:
            mutate(suite)
            applied += 1
        except (IndexError, KeyError, ImportError_):
            pass
    assert applied >= len(CASES) - 6


def test_resealed_valid_edit_still_passes_but_hash_changes() -> None:
    """A *well-formed* edit with recomputed hashes verifies: hashes give consistency, not
    authenticity. The store must compare suite_hash to the hash it registered."""
    base = sw()
    edited = copy.deepcopy(base)
    edited["tasks"][0]["issue_text"] = "A different but well-formed issue"
    seal(edited)
    verify_suite(edited)
    assert edited["suite_hash"] != base["suite_hash"]


@pytest.mark.parametrize("bad", [None, [], "suite", 5, 1.5, True, b"{}", {}, set(), object()])
def test_non_mapping_and_empty_inputs_give_clean_errors(bad: Any) -> None:
    with pytest.raises(ImportError_):
        verify_suite(bad)


def test_nested_wrong_types_and_hostile_values_give_clean_errors() -> None:
    base = sw()
    hostile: list[Mut] = [
        lambda x: x["tasks"][0]["scoring"].__setitem__("fail_to_pass", {1, 2}),
        lambda x: x["tasks"][0].__setitem__("extra", {"difficulty": object()}),
        lambda x: x["tasks"][0].__setitem__("limits", {"timeout_s": object()}),
        lambda x: x["provenance"]["source"].__setitem__("name", {"a": 1}),
        lambda x: x["provenance"]["selection"].__setitem__("included_ids", 7),
        lambda x: x.__setitem__("tasks", [[[]]]),
        lambda x: x["tasks"][0].__setitem__("issue_text", b"bytes"),
        lambda x: x["tasks"][0]["scoring"].__setitem__("test_files", {1: "x"}),
    ]
    deep: list[Any] = []
    cur = deep
    for _ in range(5000):
        nxt: list[Any] = []
        cur.append(nxt)
        cur = nxt
    hostile.append(lambda x: x["tasks"][0]["extra"].__setitem__("difficulty", deep))
    hostile.append(lambda x: x["tasks"][0].__setitem__("tags", deep))
    for m in hostile:
        s = copy.deepcopy(base)
        m(s)
        with pytest.raises(ImportError_):
            verify_suite(s)


def test_load_suite_rejects_resealed_malformed_file(tmp_path: Any) -> None:
    s = copy.deepcopy(sw())
    del s["tasks"][0]["scoring"]
    seal(s)
    p = tmp_path / "evil.json"
    p.write_text(json.dumps(s))
    with pytest.raises(ImportError_, match="scoring"):
        load_suite(p)


def test_importers_emit_only_contract_valid_suites_and_roundtrip() -> None:
    for s in (sw(), cu()):
        verify_suite(s)
        assert load_suite(dump_suite(s).encode()) == s


def test_agent_view_still_excludes_scorer_inputs_for_both_kinds() -> None:
    for s in (sw(), cu()):
        v = agent_view(s["tasks"][0])
        assert set(v) == {"task_id", "repo", "base_commit", "issue_text"}
        text = json.dumps(v)
        assert "diff --git" not in text and "gold_patch" not in text and "test_files" not in text
        assert "fail_to_pass" not in text and "command" not in text


@pytest.mark.parametrize("bad", [5, None, "xyz", "A" * 64, "a" * 63, ["a" * 64], True])
@pytest.mark.parametrize("field", ["tasks_hash", "suite_hash"])
def test_bad_hash_fields_give_clean_errors(field: str, bad: Any) -> None:
    s = sw()
    s[field] = bad
    with pytest.raises(ImportError_):
        verify_suite(s)
