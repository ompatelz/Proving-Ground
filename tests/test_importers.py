import copy
import json
import random
import socket
import subprocess
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from importer_helpers import (
    LIMITS,
    SOURCE,
    blob,
    custom_blob,
    custom_task,
    jsonl,
    rec,
)

from proving_ground.importers import (
    ImportError_,
    ReadLimits,
    SelectionSpec,
    TaskLimits,
    TermsReview,
    agent_view,
    decode_tests_field,
    dump_suite,
    import_custom_suite,
    import_swebench,
    load_suite,
    seeded_pick,
    verify_suite,
)

IDS = [f"example__synthetic-lib-{i}" for i in range(1, 11)]


def imp(records: list[dict[str, Any]] | bytes, **kw: Any) -> dict[str, Any]:
    data = records if isinstance(records, bytes) else blob(records)
    kw.setdefault("fmt", "json")
    return import_swebench(
        data, suite_id="syn", suite_version="v1", source=SOURCE, limits=LIMITS, **kw
    )


def test_import_normalises_and_records_provenance() -> None:
    s = imp([rec(i) for i in range(1, 4)])
    assert s["schema"] == "pg-suite/1" and s["kind"] == "swebench"
    t = s["tasks"][0]
    assert t["task_id"] == "example__synthetic-lib-1" and t["base_commit"] == f"{1:040x}"
    assert t["issue_text"] == "Synthetic issue 1"
    assert (
        t["environment"]["setup_commit"] == f"{101:040x}" and t["environment"]["version"] == "1.0"
    )
    assert t["scoring"]["fail_to_pass"] == ["tests/test_mod.py::test_fix_1"]
    assert t["scoring"]["pass_to_pass"] == ["tests/test_mod.py::test_keep"]
    assert t["scoring"]["trust"] == "dataset_input_unverified_not_a_scorer"
    assert t["scoring"]["command"] is None and t["environment"]["image"] is None
    assert t["limits"]["timeout_s"] == 600
    src = s["provenance"]["source"]
    assert src["sha256"] and src["bytes"] > 0 and src["record_count"] == 3
    assert src["terms_review"]["status"] == "reviewed_permitted" and src["revision"] == "rev-0001"
    sel = s["provenance"]["selection"]
    assert sel["included_ids"] == IDS[:3] and sel["excluded"] == []
    json.dumps(s)
    verify_suite(s)


def test_json_and_jsonl_share_tasks_hash() -> None:
    recs = [rec(i) for i in range(1, 4)]
    a, b = imp(recs), imp(jsonl(recs), fmt="jsonl")
    assert a["tasks_hash"] == b["tasks_hash"] and a["suite_hash"] != b["suite_hash"]  # raw differs


def test_test_list_representations() -> None:
    s = imp([rec(1), rec(2, FAIL_TO_PASS=["t::x"], PASS_TO_PASS=[])])
    assert s["tasks"][0]["scoring"]["source_representation"] == {
        "FAIL_TO_PASS": "json_string",
        "PASS_TO_PASS": "json_string",
    }
    assert s["tasks"][1]["scoring"]["source_representation"] == {
        "FAIL_TO_PASS": "list",
        "PASS_TO_PASS": "list",
    }
    assert s["tasks"][1]["scoring"]["pass_to_pass"] == []
    assert decode_tests_field('["a", "b"]') == decode_tests_field(["a", "b"]) == ["a", "b"]


@pytest.mark.parametrize(
    "over",
    [
        {"FAIL_TO_PASS": "not json"},
        {"FAIL_TO_PASS": '{"a": 1}'},
        {"FAIL_TO_PASS": "[1, 2]"},
        {"FAIL_TO_PASS": "[]"},
        {"FAIL_TO_PASS": []},
        {"FAIL_TO_PASS": None},
        {"FAIL_TO_PASS": 5},
        {"FAIL_TO_PASS": '["a", "a"]'},
        {"FAIL_TO_PASS": '["a"]', "PASS_TO_PASS": '["a"]'},
        {"PASS_TO_PASS": "null"},
        {"PASS_TO_PASS": [1]},
        {"FAIL_TO_PASS": '[""]'},
        {"base_commit": "abc"},
        {"base_commit": "G" * 40},
        {"base_commit": "A" * 40},
        {"environment_setup_commit": 7},
        {"instance_id": "bad id"},
        {"instance_id": "../x"},
        {"instance_id": ""},
        {"repo": "nodash"},
        {"repo": "a/b/c"},
        {"repo": "a\\b"},
        {"problem_statement": ""},
        {"problem_statement": "   "},
        {"problem_statement": 5},
        {"problem_statement": "x" * 500_001},
        {"problem_statement": "a\x00b"},
        {"problem_statement": "bad\ud800"},
        {"version": ""},
        {"version": "v" * 33},
        {"created_at": "yesterday"},
        {"created_at": 5},
        {"hints_text": None},
        {"patch": ""},
        {"patch": "not a diff"},
        {"test_patch": "garbage"},
    ],
)
def test_malformed_records_rejected(over: dict[str, Any]) -> None:
    with pytest.raises(ImportError_):
        imp([rec(1, **over)])


def test_missing_and_unknown_fields() -> None:
    r = rec(1)
    del r["PASS_TO_PASS"]
    with pytest.raises(ImportError_, match="missing"):
        imp([r])
    with pytest.raises(ImportError_, match="unknown"):
        imp([rec(1, surprise="x")])
    s = imp([rec(1, difficulty="easy")], extra_fields=("difficulty",))
    assert s["tasks"][0]["extra"] == {"difficulty": "easy"}
    with pytest.raises(ImportError_, match="scalar"):
        imp([rec(1, difficulty=["x"])], extra_fields=("difficulty",))
    with pytest.raises(ImportError_, match="object"):
        imp([["not", "an", "object"]])


def test_duplicates_rejected() -> None:
    with pytest.raises(ImportError_, match="duplicate task id"):
        imp([rec(1), rec(2), rec(1)])
    with pytest.raises(ImportError_, match="duplicate JSON key"):
        imp(b'[{"instance_id": "a", "instance_id": "b"}]')


@pytest.mark.parametrize(
    "raw",
    [
        b"",
        b"{",
        b'{"a": 1}',
        b"[NaN]",
        b"[Infinity]",
        b'["\xff"]',
    ],
)
def test_malformed_documents_rejected(raw: bytes) -> None:
    with pytest.raises(ImportError_):
        imp(raw)


def test_oversize_text_and_deep_nesting_rejected() -> None:
    with pytest.raises(ImportError_, match="exceeds"):
        imp([rec(1, problem_statement="x" * 500_001)])
    with pytest.raises(ImportError_, match="nesting"):
        imp(b"[" * 100_000 + b"]" * 100_000)


def test_huge_inputs_bounded() -> None:
    big = blob([rec(1)])
    with pytest.raises(ImportError_, match="exceeds"):
        imp(big, read_limits=ReadLimits(max_bytes=len(big) - 1))
    with pytest.raises(ImportError_, match="more than"):
        imp([rec(i) for i in range(1, 4)], read_limits=ReadLimits(max_records=2))
    with pytest.raises(ImportError_, match="more than"):
        imp(
            jsonl([rec(i) for i in range(1, 4)]), fmt="jsonl", read_limits=ReadLimits(max_records=2)
        )
    with pytest.raises(ImportError_, match="line 1"):
        imp(jsonl([rec(1)]), fmt="jsonl", read_limits=ReadLimits(max_record_bytes=50))
    with pytest.raises(ImportError_, match="exceeds"):
        imp([rec(1, problem_statement="x" * 600_000)])


def test_file_inputs_and_format_detection(tmp_path: Path) -> None:
    recs = [rec(1), rec(2)]
    p, q = tmp_path / "a.json", tmp_path / "b.jsonl"
    p.write_bytes(blob(recs))
    q.write_bytes(jsonl(recs))
    kw = dict(suite_id="s", suite_version="v1", source=SOURCE, limits=LIMITS)
    assert import_swebench(p, **kw)["tasks_hash"] == import_swebench(q, **kw)["tasks_hash"]  # type: ignore[arg-type]
    (tmp_path / "c.txt").write_bytes(blob(recs))
    with pytest.raises(ImportError_, match="fmt"):
        import_swebench(tmp_path / "c.txt", **kw)  # type: ignore[arg-type]
    with pytest.raises(FileNotFoundError):
        import_swebench(tmp_path / "missing.json", **kw)  # type: ignore[arg-type]


def test_on_invalid_exclude_records_reason() -> None:
    s = imp([rec(1), rec(2, base_commit="bad"), rec(3)], on_invalid="exclude")
    sel = s["provenance"]["selection"]
    assert sel["included_ids"] == [IDS[0], IDS[2]]
    assert (
        sel["excluded"][0]["task_id"] == IDS[1] and sel["excluded"][0]["reason"] == "invalid_record"
    )
    with pytest.raises(ImportError_, match="no tasks"):
        imp([rec(1, base_commit="bad")], on_invalid="exclude")
    with pytest.raises(ImportError_, match="on_invalid"):
        imp([rec(1)], on_invalid="skip")


def test_seeded_selection_is_deterministic_and_order_independent() -> None:
    recs = [rec(i) for i in range(1, 11)]
    spec = SelectionSpec(seed=7, sample_size=4)
    a = imp(recs, selection=spec)
    shuffled = recs[:]
    random.Random(1).shuffle(shuffled)
    b = imp(shuffled, selection=spec)
    assert a["provenance"]["selection"]["included_ids"] == [
        "example__synthetic-lib-10",
        "example__synthetic-lib-6",
        "example__synthetic-lib-7",
        "example__synthetic-lib-8",
    ]  # pinned algorithm
    assert (
        a["tasks_hash"] == b["tasks_hash"]
        and a["provenance"]["selection"] == b["provenance"]["selection"]
    )
    c = imp(recs, selection=SelectionSpec(seed=8, sample_size=4))
    assert (
        c["provenance"]["selection"]["included_ids"] != a["provenance"]["selection"]["included_ids"]
    )
    assert seeded_pick(IDS, 4, 7) == a["provenance"]["selection"]["included_ids"]
    assert seeded_pick(IDS, 99, 7) == sorted(IDS)


def test_exact_included_and_excluded_accounting() -> None:
    recs = [rec(i) for i in range(1, 11)]
    spec = SelectionSpec(seed=7, sample_size=3, exclusions={IDS[0]: "known flaky tests"})
    s = imp(recs, selection=spec)
    sel = s["provenance"]["selection"]
    inc, exc = set(sel["included_ids"]), {e["task_id"]: e for e in sel["excluded"]}
    assert len(inc) == 3 and inc | set(exc) == set(IDS) and not inc & set(exc)  # partition
    assert exc[IDS[0]] == {
        "task_id": IDS[0],
        "reason": "explicit_exclusion",
        "detail": "known flaky tests",
    }
    assert {e["reason"] for t, e in exc.items() if t != IDS[0]} == {"not_selected_by_seeded_sample"}
    assert sel["method"] == "seeded_sample" and sel["seed"] == 7
    inc_only = imp(recs, selection=SelectionSpec(include_ids=(IDS[1], IDS[2])))
    assert inc_only["provenance"]["selection"]["included_ids"] == [IDS[1], IDS[2]]
    assert {e["reason"] for e in inc_only["provenance"]["selection"]["excluded"]} == {
        "not_in_include_list"
    }


def test_selection_validation() -> None:
    recs = [rec(1), rec(2)]
    with pytest.raises(ImportError_, match="unknown task id"):
        imp(recs, selection=SelectionSpec(exclusions={"nope": "typo"}))
    with pytest.raises(ImportError_, match="unknown task id"):
        imp(recs, selection=SelectionSpec(include_ids=("nope",)))
    with pytest.raises(ImportError_, match="no tasks"):
        imp(recs, selection=SelectionSpec(exclusions={IDS[0]: "x", IDS[1]: "y"}))
    for bad in (
        dict(seed=True),
        dict(sample_size=0),
        dict(sample_size=True),
        dict(exclusions={"a": " "}),
    ):
        with pytest.raises(ImportError_):
            SelectionSpec(**bad)  # type: ignore[arg-type]


def test_hash_covers_tasks_provenance_and_selection() -> None:
    s = imp([rec(i) for i in range(1, 4)], selection=SelectionSpec(seed=1, sample_size=2))
    verify_suite(s)
    mutations: list[Any] = [
        lambda x: x["tasks"][0].__setitem__("issue_text", "changed"),
        lambda x: x["tasks"][0]["scoring"]["fail_to_pass"].append("t::new"),
        lambda x: x["tasks"][0]["scoring"].__setitem__("test_patch", "diff --git a/x b/x\n"),
        lambda x: x["tasks"][0]["controls"].__setitem__("gold_patch", "diff --git a/y b/y\n"),
        lambda x: x["tasks"][0]["limits"].__setitem__("timeout_s", 1),
        lambda x: x["tasks"][0].__setitem__("base_commit", "f" * 40),
        lambda x: x["provenance"]["source"].__setitem__("sha256", "0" * 64),
        lambda x: x["provenance"]["source"].__setitem__("revision", "rev-9"),
        lambda x: x["provenance"]["source"].__setitem__("acquired_on", "2020-01-01"),
        lambda x: x["provenance"]["source"]["terms_review"].__setitem__("status", "unreviewed"),
        lambda x: x["provenance"]["selection"]["excluded"].pop(),
        lambda x: x["provenance"]["selection"].__setitem__("seed", 99),
        lambda x: x.__setitem__("suite_version", "v2"),
        lambda x: x["tasks"].pop(),
        lambda x: x.__setitem__("tasks", list(reversed(x["tasks"]))),
        lambda x: x.__setitem__("suite_hash", "0" * 64),
        lambda x: x.pop("tasks_hash"),
    ]
    for m in mutations:
        t = copy.deepcopy(s)
        m(t)
        with pytest.raises(ImportError_):
            verify_suite(t)
    verify_suite(s)  # original untouched


def test_dump_load_roundtrip_and_tamper(tmp_path: Path) -> None:
    s = imp([rec(1), rec(2)])
    text = dump_suite(s)
    assert load_suite(text.encode()) == s and dump_suite(load_suite(text.encode())) == text
    p = tmp_path / "suite.json"
    p.write_text(text)
    assert load_suite(p) == s
    with pytest.raises(ImportError_, match="mismatch"):
        load_suite(text.replace("Synthetic issue 1", "Synthetic issue X").encode())
    with pytest.raises(ImportError_):
        load_suite(b'{"schema": "pg-suite/1", "schema": "pg-suite/1"}')
    with pytest.raises(ImportError_, match="unsupported"):
        load_suite(b'{"schema": "pg-suite/2"}')
    with pytest.raises(ImportError_, match="object"):
        load_suite(b"[]")
    with pytest.raises(ImportError_, match="exceeds"):
        load_suite(text.encode(), ReadLimits(max_bytes=10))


def test_imports_are_reproducible_and_independent() -> None:
    a, b = imp([rec(1), rec(2)]), imp([rec(1), rec(2)])
    assert a == b and a is not b
    a["tasks"][0]["issue_text"] = "mutated"
    assert imp([rec(1), rec(2)]) == b  # no shared state between imports


@pytest.mark.parametrize(
    "patch",
    [
        "diff --git a/../etc/passwd b/../etc/passwd\n",
        "diff --git a//abs b//abs\n",
        "diff --git a/x\\y b/x\\y\n",
        "diff --git a/a:b b/a:b\n",
        "diff --git a/ok b/ok\n--- a/ok\n+++ b/../../evil\n",
        "diff --git a/ok b/ok\nrename to ../evil\n",
        "diff --git a/./x b/./x\n",
    ],
)
def test_patch_path_safety(patch: str) -> None:
    for field in ("patch", "test_patch"):
        with pytest.raises(ImportError_, match="unsafe path"):
            imp([rec(1, **{field: patch})])
    imp([rec(1, patch="diff --git a/new.py b/new.py\n--- /dev/null\n+++ b/new.py\n")])  # ok


def test_terms_and_source_validation() -> None:
    with pytest.raises(ImportError_, match="unreviewed"):
        import_swebench(
            blob([rec(1)]),
            suite_id="s",
            suite_version="v1",
            fmt="json",
            limits=LIMITS,
            source=replace(SOURCE, terms_review=TermsReview("unreviewed", "licence unclear")),
        )
    s = import_swebench(
        blob([rec(1)]),
        suite_id="s",
        suite_version="v1",
        fmt="json",
        limits=LIMITS,
        allow_unreviewed_terms=True,
        source=replace(SOURCE, terms_review=TermsReview("unreviewed", "licence unclear")),
    )
    assert s["provenance"]["source"]["terms_review"]["status"] == "unreviewed"  # still recorded
    for bad in (
        lambda: TermsReview("maybe", "n"),
        lambda: TermsReview("reviewed_permitted", "n"),
        lambda: TermsReview("unreviewed", " "),
        lambda: TermsReview("unreviewed", "n", None, "2026-13-01"),
        lambda: replace(SOURCE, revision="main"),
        lambda: replace(SOURCE, revision=" "),
        lambda: replace(SOURCE, acquired_on="12/09/2026"),
        lambda: replace(SOURCE, acquired_on="2026-02-30"),
        lambda: replace(SOURCE, expected_sha256="XYZ"),
    ):
        with pytest.raises(ImportError_):
            bad()
    raw = blob([rec(1)])
    import hashlib

    good = replace(SOURCE, expected_sha256=hashlib.sha256(raw).hexdigest())
    import_swebench(raw, suite_id="s", suite_version="v1", fmt="json", limits=LIMITS, source=good)
    with pytest.raises(ImportError_, match="pin violated"):
        import_swebench(
            raw + b" ", suite_id="s", suite_version="v1", fmt="json", limits=LIMITS, source=good
        )
    with pytest.raises(ImportError_, match="suite_id"):
        import_swebench(
            raw, suite_id="bad id", suite_version="v1", fmt="json", limits=LIMITS, source=SOURCE
        )


@pytest.mark.parametrize(
    "bad",
    [
        dict(timeout_s=0),
        dict(cpu_count=True),
        dict(memory_mb=1.5),
        dict(max_cost_usd=float("inf")),
        dict(max_cost_usd=float("nan")),
        dict(max_tokens=-1),
        dict(pids="9"),
    ],
)
def test_task_limits_validation(bad: dict[str, Any]) -> None:
    with pytest.raises(ImportError_):
        TaskLimits(**{**vars(LIMITS), **bad})


def test_agent_view_hides_scorer_inputs() -> None:
    t = imp([rec(1, hints_text="secret hint")])["tasks"][0]
    v = agent_view(t)
    assert set(v) == {"task_id", "repo", "base_commit", "issue_text"}
    blob_text = json.dumps(v)
    assert (
        "diff --git" not in blob_text
        and "test_fix" not in blob_text
        and "secret hint" not in blob_text
    )


def test_importers_never_execute_or_use_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*a: object, **k: object) -> None:
        raise AssertionError("importer must not execute processes or open sockets")

    monkeypatch.setattr(subprocess, "Popen", boom)
    monkeypatch.setattr(subprocess, "run", boom)
    monkeypatch.setattr(socket.socket, "connect", boom)
    imp([rec(1)])
    import_custom_suite(
        custom_blob([custom_task(1)]),
        suite_id="c",
        suite_version="v1",
        source=SOURCE,
        limits=LIMITS,
    )


# ---- custom suite importer ----------------------------------------------------------------


def cimp(tasks: list[dict[str, Any]] | bytes, **kw: Any) -> dict[str, Any]:
    data = tasks if isinstance(tasks, bytes) else custom_blob(tasks)
    return import_custom_suite(
        data, suite_id="custom", suite_version="v1", source=SOURCE, limits=LIMITS, **kw
    )


def test_custom_import_happy_path() -> None:
    s = cimp([custom_task(2), custom_task(1, tags=["b", "a"])])
    assert s["kind"] == "custom" and [t["task_id"] for t in s["tasks"]] == ["custom-1", "custom-2"]
    t = s["tasks"][0]
    assert t["tags"] == ["a", "b"] and t["environment"]["image_status"] == "pinned_digest"
    assert t["environment"]["setup_steps"] == ["pip install -e ."]
    assert t["scoring"]["trust"] == "author_supplied_unexecuted" and t["scoring"]["command"]
    assert t["scoring"]["test_files"] == {"tests/test_a.py": "def test_a(): ..."}
    assert t["controls"]["gold_patch"].startswith("diff --git")
    verify_suite(s)
    assert agent_view(t).keys() == {"task_id", "repo", "base_commit", "issue_text"}
    assert cimp([custom_task(1)], selection=SelectionSpec(seed=3)) == cimp(
        [custom_task(1)], selection=SelectionSpec(seed=3)
    )


@pytest.mark.parametrize(
    "over",
    [
        {"environment": {"image": "python:3.12", "setup_steps": []}},
        {"environment": {"image": "x@sha256:abc", "setup_steps": []}},
        {"environment": {"image": "x@sha256:" + "a" * 64}},
        {"environment": {"image": "x@sha256:" + "a" * 64, "setup_steps": [1]}},
        {"scoring": {"command": "", "fail_to_pass": ["a"], "pass_to_pass": [], "test_files": {}}},
        {"scoring": {"command": "c", "fail_to_pass": [], "pass_to_pass": [], "test_files": {}}},
        {
            "scoring": {
                "command": "c",
                "fail_to_pass": ["a"],
                "pass_to_pass": ["a"],
                "test_files": {},
            }
        },
        {
            "scoring": {
                "command": "c",
                "fail_to_pass": ["a"],
                "pass_to_pass": [],
                "test_files": {"../x.py": ""},
            }
        },
        {
            "scoring": {
                "command": "c",
                "fail_to_pass": ["a"],
                "pass_to_pass": [],
                "test_files": {"/abs.py": ""},
            }
        },
        {"scoring": {"command": "c", "fail_to_pass": ["a"], "pass_to_pass": []}},
        {"gold_patch": "diff --git a/../x b/../x\n"},
        {"base_commit": "short"},
        {"repo": "nope"},
        {"task_id": "bad id"},
        {"issue_text": " "},
        {"tags": "unit"},
        {"unknown": 1},
    ],
)
def test_custom_malformed_rejected(over: dict[str, Any]) -> None:
    with pytest.raises(ImportError_):
        cimp([custom_task(1, **over)])


def test_custom_document_level_errors() -> None:
    with pytest.raises(ImportError_, match="duplicate task id"):
        cimp([custom_task(1), custom_task(1)])
    for raw in (
        b"[]",
        b'{"schema": "other", "tasks": []}',
        b'{"schema": "pg-custom-suite/1"}',
        b'{"schema": "pg-custom-suite/1", "tasks": {}}',
        b"{",
        b'{"schema": 1, "schema": 2}',
    ):
        with pytest.raises(ImportError_):
            cimp(raw)
    t = custom_task(1)
    del t["gold_patch"]
    assert cimp([t])["tasks"][0]["controls"] == {}  # gold patch is optional
    s = cimp([custom_task(1), custom_task(2, base_commit="bad")], on_invalid="exclude")
    assert s["provenance"]["selection"]["excluded"][0]["reason"] == "invalid_record"
    with pytest.raises(ImportError_, match="unreviewed"):
        import_custom_suite(
            custom_blob([custom_task(1)]),
            suite_id="c",
            suite_version="v1",
            limits=LIMITS,
            source=replace(SOURCE, terms_review=TermsReview("unreviewed", "n")),
        )
    with pytest.raises(ImportError_, match="exceeds"):
        cimp(custom_blob([custom_task(1)]), read_limits=ReadLimits(max_bytes=20))
