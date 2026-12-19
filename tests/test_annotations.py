"""Failure annotations against real PostgreSQL. All labels here are FABRICATED test fixtures that
exercise mechanics only; they say nothing about any classifier's real accuracy."""

import threading

import httpx
import psycopg
import pytest
from conftest import requires_platform
from platform_helpers import make_run, run_server

from proving_ground import leases
from proving_ground.analysis.failures import TAXONOMY
from proving_ground.api import create_app

pytestmark = requires_platform
W, R = "write-token-123", "read-token-123"


@pytest.fixture
def api(pool):
    with run_server(create_app(pool, W, R)) as url:
        yield httpx.Client(base_url=url, headers={"Authorization": f"Bearer {W}"}, timeout=30)


def _ro(api):
    return httpx.Client(base_url=api.base_url, headers={"Authorization": f"Bearer {R}"}, timeout=30)


def _trials(pool, n, *, resolved=False, rid="r1", complete=True):
    with pool.connection() as c:
        make_run(c, request_id=rid, seeds=list(range(n)), task_ids=["syn-add"], concurrency=64)
    ids = []
    for _ in range(n):
        claim = None
        for _ in range(100):  # claim() skips a run another claimer holds
            with pool.connection() as c:
                claim = leases.claim(c, "w", 60)
            if claim:
                break
        assert claim
        ids.append(claim["trial_id"])
        if complete:
            with pool.connection() as c:
                leases.complete(
                    c, claim["trial_id"], claim["attempt_no"], claim["token"], "completed",
                    resolved, "ok", [], {"p": 1}, {"patch": b"x"}, 5,
                )  # fmt: skip
    return ids


def _plain_trials(pool, n, rid="p1", provenance=None, synthetic_result=False):
    """Trials whose suite/agent/result metadata is NOT marked synthetic. Deliberately non-synthetic
    TEST METADATA to exercise the claim path (a test of logic, not real human evidence)."""
    from proving_ground import registry
    from proving_ground import synthetic_suite as syn

    body = syn.import_body(f"plain-{rid}")
    body["source"] = body["source"] | {"kind": "inline-manifests", "name": "test metadata"}
    with pool.connection() as c:
        registry.import_suite(c, body)
        agent = registry.register_agent(c, {"name": f"a-{rid}", "version": "1", "adapter": "naive", "image": "python:3.12-slim", "model": "m", "source_revision": "t", "config": {}})  # fmt: skip
        registry.create_run(c, {"client_request_id": rid, "agent": {"agent_id": agent["agent_id"]}, "suite": {"suite_id": f"plain-{rid}", "version": "synthetic-v1"}, "seeds": list(range(n)), "task_ids": ["syn-add"], "scorer_version": "s", "analysis_version": "a", "concurrency": 64})  # fmt: skip
    prov = {"synthetic_or_observed": "synthetic"} if synthetic_result else {"p": 1}
    ids = []
    for _ in range(n):
        claim = None
        for _ in range(100):
            with pool.connection() as c:
                claim = leases.claim(c, "w", 60)
            if claim:
                break
        assert claim
        ids.append(claim["trial_id"])
        with pool.connection() as c:
            leases.complete(c, claim["trial_id"], claim["attempt_no"], claim["token"], "completed", False, "ok", [], prov, {"patch": b"x"}, 5)  # fmt: skip
    return ids


def _body(rid, items, source="heuristic", labeler="rules", version="1", synthetic=True):
    return {
        "request_id": rid,
        "labelset": {
            "source": source,
            "labeler": labeler,
            "version": version,
            "synthetic": synthetic,
        },
        "items": [{"trial_id": t, "label": lab} for t, lab in items],
    }


def test_validation_rejects_bad_taxonomy_provenance_trials_and_free_text(pool, api):
    t = _trials(pool, 1)[0]
    resolved = _trials(pool, 1, resolved=True, rid="r2")[0]
    queued = _trials(pool, 1, rid="r3", complete=False)[0]
    ok = _body("ok1", [(t, "timeout")])
    bad_cases = [
        _body("b1", [(t, "not_a_label")]),
        _body("b2", [(t, "Timeout")]),
        _body("b3", [(t, "timeout"), (t, "timeout")]),
        _body("b4", [("nope", "timeout")]),
        _body("b5", [(resolved, "timeout")]),
        _body("b6", [(queued, "timeout")]),
        _body("b7", []),
        _body("b8", [(t, "timeout")], source="oracle"),
        _body("b9", [(t, "timeout")], labeler="has space"),
        _body("b10", [(t, "timeout")], version=""),
        _body("bad id", [(t, "timeout")]),
        ok | {"note": "free text must not exist"},
        {
            **ok,
            "items": [{"trial_id": t, "label": "timeout", "note": "because the model thought..."}],
        },
        {**ok, "labelset": {**ok["labelset"], "synthetic": "yes"}},
        {**ok, "labelset": {**ok["labelset"], "taxonomy_version": "0" * 16}},
        {**ok, "labelset": {k: v for k, v in ok["labelset"].items() if k != "synthetic"}},
        {**ok, "items": [{"trial_id": f"t{i}", "label": "timeout"} for i in range(201)]},
    ]
    for case in bad_cases:
        r = api.post("/v1/annotations", json=case)
        assert r.status_code == 422, (case["request_id"], r.text)
    with pool.connection() as c:
        assert c.execute("SELECT count(*) n FROM annotations").fetchone()["n"] == 0
        assert c.execute("SELECT count(*) n FROM annotation_requests").fetchone()["n"] == 0
    assert api.post("/v1/annotations", json=ok).status_code == 201


def test_auth_matrix(pool, api):
    t = _trials(pool, 1)[0]
    body = _body("a1", [(t, "timeout")])
    anon = httpx.Client(base_url=api.base_url, timeout=30)
    assert anon.post("/v1/annotations", json=body).status_code == 401
    assert anon.get("/v1/annotations", params={"trial_id": t}).status_code == 401
    assert _ro(api).post("/v1/annotations", json=body).status_code == 403
    assert _ro(api).post("/v1/annotations/calibrations", json={}).status_code == 403
    assert api.post("/v1/annotations", json=body).status_code == 201
    assert _ro(api).get("/v1/annotations", params={"trial_id": t}).status_code == 200
    assert _ro(api).get("/v1/annotations/labelsets").status_code == 200


def test_idempotency_conflicts_and_labelset_versions(pool, api):
    a, b = _trials(pool, 2)
    first = api.post("/v1/annotations", json=_body("q1", [(a, "timeout"), (b, "unclassified")]))
    assert first.status_code == 201
    again = api.post("/v1/annotations", json=_body("q1", [(a, "timeout"), (b, "unclassified")]))
    assert again.status_code == 200 and again.json()["created"] is False
    assert [x["annotation_id"] for x in first.json()["annotations"]] == [x["annotation_id"] for x in again.json()["annotations"]]  # fmt: skip
    assert first.json()["labelset"]["provenance_verified"] is False
    # same request_id, different content
    assert (
        api.post("/v1/annotations", json=_body("q1", [(a, "budget_exhausted")])).status_code == 409
    )
    # same labelset, new request: duplicate content and conflicting label are both refused
    dup = api.post("/v1/annotations", json=_body("q2", [(a, "timeout")]))
    assert dup.status_code == 409 and "duplicate" in dup.json()["detail"]
    conf = api.post("/v1/annotations", json=_body("q3", [(a, "budget_exhausted")]))
    assert conf.status_code == 409 and "conflicting" in conf.json()["detail"]
    # a revised opinion is a new labelset version, not an edit
    rev = api.post("/v1/annotations", json=_body("q4", [(a, "budget_exhausted")], version="2"))
    assert rev.status_code == 201
    rows = api.get("/v1/annotations", params={"trial_id": a}).json()["annotations"]
    assert sorted(r["label"] for r in rows) == ["budget_exhausted", "timeout"]
    assert len({r["labelset_id"] for r in rows}) == 2
    with pool.connection() as c:  # failed attempts left nothing behind
        assert c.execute("SELECT count(*) n FROM annotation_requests").fetchone()["n"] == 2
        assert c.execute("SELECT count(*) n FROM annotations").fetchone()["n"] == 3


def test_append_only_at_the_database(pool, api):
    t = _trials(pool, 1)[0]
    api.post("/v1/annotations", json=_body("p1", [(t, "timeout")]))
    for table in ("annotation_labelsets", "annotation_requests", "annotations"):
        for sql in (f"UPDATE {table} SET created_at=now()", f"DELETE FROM {table}"):
            with pool.connection() as c, pytest.raises(psycopg.errors.RaiseException):
                c.execute(sql)


def test_concurrent_writers_never_double_or_500(pool, api):
    ids = _trials(pool, 3)
    same = _body("c1", [(i, "timeout") for i in ids])
    out, barrier = [], threading.Barrier(8)

    def post(body):
        barrier.wait()
        out.append(api.post("/v1/annotations", json=body).status_code)

    ts = [threading.Thread(target=post, args=(same,)) for _ in range(8)]
    [t.start() for t in ts]
    [t.join(60) for t in ts]
    assert sorted(out) == [200] * 7 + [201]
    # competing different requests for the same (labelset, trial): exactly one wins, rest 409
    out.clear()
    barrier = threading.Barrier(6)
    labels = ["timeout", "unclassified", "budget_exhausted"] * 2
    ts = [threading.Thread(target=post, args=(_body(f"d{i}", [(ids[0], lab)], version="9"),)) for i, lab in enumerate(labels)]  # fmt: skip
    [t.start() for t in ts]
    [t.join(60) for t in ts]
    assert sorted(out) == [201, 409, 409, 409, 409, 409]
    with pool.connection() as c:
        assert c.execute("SELECT count(*) n FROM annotations WHERE labelset_id IN (SELECT labelset_id FROM annotation_labelsets WHERE version='9')").fetchone()["n"] == 1  # fmt: skip
        assert c.execute("SELECT count(*) n FROM annotation_labelsets").fetchone()["n"] == 2


def test_reads_are_bounded_and_filtered(pool, api):
    ids = _trials(pool, 3)
    api.post("/v1/annotations", json=_body("l1", [(i, "timeout") for i in ids]))
    ro = _ro(api)
    assert ro.get("/v1/annotations").status_code == 422  # a filter is required
    assert ro.get("/v1/annotations", params={"trial_id": ids[0], "limit": 201}).status_code == 422
    assert ro.get("/v1/annotations", params={"trial_id": ids[0], "limit": 0}).status_code == 422
    lid = ro.get("/v1/annotations/labelsets").json()["labelsets"][0]["labelset_id"]
    page = ro.get("/v1/annotations", params={"labelset_id": lid, "limit": 2}).json()["annotations"]
    rest = ro.get("/v1/annotations", params={"labelset_id": lid, "limit": 2, "offset": 2}).json()["annotations"]  # fmt: skip
    assert len(page) == 2 and len(rest) == 1
    assert ro.get(f"/v1/annotations/labelsets/{lid}").json()["n_annotations"] == 3
    assert ro.get("/v1/annotations/labelsets/nope").status_code == 404
    assert ro.get("/v1/annotations/calibrations/nope").status_code == 404


@pytest.fixture
def fifty_five(pool):
    return _plain_trials(pool, 55)


def _label(api, ids, rid, labels, **ls):
    r = api.post("/v1/annotations", json=_body(rid, list(zip(ids, labels, strict=True)), **ls))
    assert r.status_code == 201, r.text
    return r.json()["labelset"]["labelset_id"]


def _cal(api, ref, cand, **extra):
    return api.post("/v1/annotations/calibrations", json={"reference_labelset_id": ref, "candidate_labelset_id": cand, **extra})  # fmt: skip


def test_calibration_matches_labelsets_and_gates_claims(pool, api, fifty_five):
    ids = fifty_five
    cycle = [t for t in TAXONOMY if t != "misread_test"]
    ref_labels = [cycle[i % len(cycle)] for i in range(55)]
    cand_labels = [lab if i % 5 else "unclassified" for i, lab in enumerate(ref_labels)]
    # fabricated, non-synthetic human reference: exercises the claim path mechanically only
    human = _label(api, ids, "h1", ref_labels, source="human", labeler="reviewer-a", version="rubric-1", synthetic=False)  # fmt: skip
    heur = _label(api, ids, "e1", cand_labels, labeler="rules", version="failure-heuristics/1", synthetic=False)  # fmt: skip
    r = _cal(api, human, heur)
    assert r.status_code == 201, r.text
    cal = r.json()
    assert cal["agreement_claim_allowed"] is True and cal["n_matched"] == 55
    rep = cal["report"]
    assert rep["reference"]["labelset_id"] == human and rep["candidate"]["labelset_id"] == heur
    assert rep["reference"]["provenance_verified"] is False and rep["provenance_verified"] is False
    assert rep["calibration"]["n_labels"] == 55 and rep["calibration"]["observed_agreement"] == pytest.approx(sum(x == y for x, y in zip(ref_labels, cand_labels, strict=True)) / 55)  # fmt: skip
    assert rep["calibration"]["cohens_kappa"] is not None and rep["blockers"] == []
    again = _cal(api, human, heur)
    assert again.status_code == 200 and again.json()["calibration_id"] == cal["calibration_id"]
    assert _ro(api).get(f"/v1/annotations/calibrations/{cal['calibration_id']}").json() == again.json()  # fmt: skip
    # the same pair on a different matched subset is a different, stored calibration
    sub = _label(api, ids[:30], "e2", cand_labels[:30], labeler="rules", version="partial", synthetic=False)  # fmt: skip
    small = _cal(api, human, sub).json()
    assert small["n_matched"] == 30 and small["agreement_claim_allowed"] is False
    assert any("only 30 matched" in b for b in small["report"]["blockers"])
    # synthetic labelsets never produce a claim, even with enough matches
    synth = _label(api, ids, "e3", cand_labels, labeler="rules", version="synth", synthetic=True)
    blocked = _cal(api, human, synth).json()
    assert blocked["agreement_claim_allowed"] is False
    assert "a synthetic labelset is involved" in blocked["report"]["blockers"]
    # a non-human reference is not a human-reference agreement
    nonhuman = _cal(api, heur, human).json()
    assert nonhuman["agreement_claim_allowed"] is False
    assert "reference labelset is not human-sourced" in nonhuman["report"]["blockers"]
    # no overlap: stored, no statistics, no claim
    other = _label(api, ids[:3], "e4", ref_labels[:3], source="judge", labeler="judge-x", version="1", synthetic=False)  # fmt: skip
    empty_ref = _label(api, ids[10:13], "h2", ref_labels[10:13], source="human", labeler="reviewer-b", version="rubric-1", synthetic=False)  # fmt: skip
    none = _cal(api, empty_ref, other).json()
    assert none["n_matched"] == 0 and "calibration" not in none["report"] and none["agreement_claim_allowed"] is False  # fmt: skip
    with pool.connection() as c:
        assert c.execute("SELECT count(*) n FROM annotation_calibrations WHERE agreement_claim_allowed").fetchone()["n"] == 1  # fmt: skip


def test_calibration_input_validation(pool, api):
    ids = _trials(pool, 2)
    a = _label(api, ids, "v1", ["timeout", "timeout"], source="human", labeler="rev", version="1")
    b = _label(api, ids, "v2", ["timeout", "unclassified"], labeler="rules", version="1")
    for bad in (
        {"reference_labelset_id": a},
        {"reference_labelset_id": a, "candidate_labelset_id": a},
        {"reference_labelset_id": a, "candidate_labelset_id": b, "min_labels": 10},  # cannot weaken
        {"reference_labelset_id": a, "candidate_labelset_id": b, "min_labels": True},
        {"reference_labelset_id": a, "candidate_labelset_id": b, "min_labels": 50.0},
        {"reference_labelset_id": a, "candidate_labelset_id": b, "extra": 1},
        {"reference_labelset_id": "xyz", "candidate_labelset_id": b},
    ):
        assert api.post("/v1/annotations/calibrations", json=bad).status_code == 422, bad
    assert api.post("/v1/annotations/calibrations", json={"reference_labelset_id": a, "candidate_labelset_id": "f" * 64}).status_code == 404  # fmt: skip
    assert _cal(api, a, b, min_labels=50).status_code == 201
    assert (
        _cal(api, a, b, min_labels=51).status_code == 201
    )  # stricter threshold = distinct stored report
    with pool.connection() as c, pytest.raises(psycopg.errors.RaiseException):
        c.execute("UPDATE annotation_calibrations SET n_matched=0")
    listing = _ro(api).get("/v1/annotations/calibrations").json()["calibrations"]
    assert len(listing) == 2 and all(x["agreement_claim_allowed"] is False for x in listing)


def test_known_synthetic_trials_cannot_authorize_a_claim_even_if_labelsets_say_otherwise(pool, api):
    ids = _trials(pool, 55, rid="syn")  # make_run: synthetic suite + mock agent
    cycle = [t for t in TAXONOMY if t != "misread_test"]
    labels = [cycle[i % len(cycle)] for i in range(55)]
    # the caller LIES: labelsets say synthetic=false, human reference, 55 >= 50 matched trials
    human = _label(api, ids, "sh", labels, source="human", labeler="rev", version="1", synthetic=False)  # fmt: skip
    cand = _label(api, ids, "sc", labels, labeler="rules", version="1", synthetic=False)
    cal = _cal(api, human, cand).json()
    assert cal["n_matched"] == 55 and cal["agreement_claim_allowed"] is False
    assert cal["report"]["trial_evidence"]["n_synthetic_trials"] == 55
    assert cal["report"]["trial_evidence"]["suite_synthetic"] == 55
    assert cal["report"]["trial_evidence"]["mock_agent"] == 55
    assert any("55 matched trials come from synthetic" in b for b in cal["report"]["blockers"])
    with pool.connection() as c:  # nothing ever authorized a claim
        assert c.execute("SELECT count(*) n FROM annotation_calibrations WHERE agreement_claim_allowed").fetchone()["n"] == 0  # fmt: skip


def test_a_single_synthetic_or_result_marked_trial_blocks_the_claim(pool, api):
    plain = _plain_trials(pool, 52, rid="mix")
    marked = _plain_trials(pool, 2, rid="mk", synthetic_result=True)
    syn = _trials(pool, 1, rid="one")
    ok_ids = plain
    labels = lambda n: ["timeout"] * n  # noqa: E731
    h = _label(api, ok_ids, "mh", labels(52), source="human", labeler="rev", version="1", synthetic=False)  # fmt: skip
    c = _label(api, ok_ids, "mc", labels(52), labeler="rules", version="1", synthetic=False)
    assert _cal(api, h, c).json()["agreement_claim_allowed"] is True  # 52 plain trials: logic test
    allm = plain + marked + syn
    h2 = _label(api, allm, "mh2", labels(55), source="human", labeler="rev2", version="1", synthetic=False)  # fmt: skip
    c2 = _label(api, allm, "mc2", labels(55), labeler="rules2", version="1", synthetic=False)
    cal = _cal(api, h2, c2).json()
    assert cal["agreement_claim_allowed"] is False
    ev = cal["report"]["trial_evidence"]
    assert ev["n_synthetic_trials"] == 3 and ev["result_marked_synthetic"] == 2 and ev["suite_synthetic"] == 1  # fmt: skip


MALFORMED = [
    '{"request_id":"m","labelset":{"source":"human","labeler":"a","version":"1","synthetic":NaN},"items":[]}',
    '{"request_id":"m","labelset":{"source":"human","labeler":"a","version":"1","synthetic":true},"items":[{"trial_id":"t","label":NaN}]}',
    '{"request_id":"m","labelset":{"source":"human","labeler":"a","version":"1","synthetic":true},"items":[{"trial_id":"\ud800","label":"timeout"}]}',
    '{"request_id":"\ud800","labelset":{"source":"human","labeler":"a","version":"1","synthetic":true},"items":[{"trial_id":"t","label":"timeout"}]}',
    '{"request_id":"m","labelset":{"source":"human","labeler":"\udfff","version":"1","synthetic":true},"items":[{"trial_id":"t","label":"timeout"}]}',
    '{"request_id":"m","labelset":{"source":["human"],"labeler":"a","version":"1","synthetic":true},"items":[{"trial_id":"t","label":"timeout"}]}',
    '{"request_id":"m","labelset":{"source":"human","labeler":{"x":1},"version":[1],"synthetic":true},"items":[{"trial_id":"t","label":"timeout"}]}',
    '{"request_id":"m","labelset":{"source":"human","labeler":"a","version":"1","synthetic":true,"taxonomy_version":["x"]},"items":[{"trial_id":"t","label":"timeout"}]}',
    '{"request_id":"m","labelset":{"source":"human","labeler":"a","version":"1","synthetic":true},"items":[{"trial_id":"t","label":["timeout"]}]}',
    '{"request_id":"m","labelset":{"source":"human","labeler":"a","version":"1","synthetic":true},"items":[{"trial_id":{"a":1},"label":"timeout"}]}',
    '{"request_id":"m","labelset":{"source":"human","labeler":"a","version":"1","synthetic":true},"items":[["t","timeout"]]}',
    '{"request_id":"m","labelset":{"source":"human","labeler":"a","version":"1","synthetic":true},"items":{"t":"timeout"}}',
    '{"request_id":["m"],"labelset":[],"items":[]}',
    '{"request_id":"m","labelset":"human","items":null}',
    '{"request_id":"m","labelset":{"source":"human","labeler":"a","version":"1","synthetic":true},"items":[{"trial_id":"t","label":"timeout","x":[[[[1]]]]}]}',
    '{"request_id":"m","labelset":{"source":"human","labeler":"a","version":"1","synthetic":true},"items":' + "[" * 30000 + "]" * 30000 + "}",
    "[" * 60000,
    "null",
    "[]",
    '{"request_id":"m","labelset":{"source":"human","labeler":"a","version":"1","synthetic":true},"items":[{"trial_id":"t","label":"timeout"}],"extra":NaN}',
]  # fmt: skip


def _counts(pool):
    with pool.connection() as c:
        return [
            c.execute(f"SELECT count(*) n FROM {t}").fetchone()["n"]
            for t in (
                "annotation_labelsets",
                "annotation_requests",
                "annotations",
                "annotation_calibrations",
            )  # fmt: skip
        ]


def test_malformed_input_is_a_clean_4xx_and_changes_nothing(pool, api):
    _trials(pool, 1)
    before = _counts(pool)
    hdr = {"content-type": "application/json"}
    for raw in MALFORMED:
        r = api.post("/v1/annotations", content=raw.encode("utf-8", "surrogatepass"), headers=hdr)
        assert 400 <= r.status_code < 500, (raw[:80], r.status_code, r.text[:200])
        c = api.post("/v1/annotations/calibrations", content=raw.encode("utf-8", "surrogatepass"), headers=hdr)  # fmt: skip
        assert 400 <= c.status_code < 500, (raw[:80], c.status_code)
    cal_bad = [
        '{"reference_labelset_id":NaN,"candidate_labelset_id":"x"}',
        '{"reference_labelset_id":["a"],"candidate_labelset_id":{"b":1}}',
        '{"reference_labelset_id":"'
        + "a" * 64
        + '","candidate_labelset_id":"'
        + "b" * 64
        + '","min_labels":NaN}',  # fmt: skip
        '{"reference_labelset_id":"'
        + "a" * 64
        + '","candidate_labelset_id":"'
        + "b" * 64
        + '","min_labels":1e999}',  # fmt: skip
        '{"reference_labelset_id":"'
        + "a" * 64
        + '","candidate_labelset_id":"'
        + "b" * 64
        + '","min_labels":'
        + "9" * 5000
        + "}",  # fmt: skip
    ]
    for raw in cal_bad:
        r = api.post("/v1/annotations/calibrations", content=raw.encode(), headers=hdr)
        assert 400 <= r.status_code < 500, (raw[:80], r.status_code, r.text[:200])
    assert _counts(pool) == before
    assert api.get("/healthz").status_code == 200  # the server survived all of it


def test_list_endpoints_reject_out_of_range_paging(pool, api):
    ro = _ro(api)
    too_big = {"limit": 10**6}
    for path in ("/v1/annotations", "/v1/annotations/labelsets", "/v1/annotations/calibrations"):
        for params in ({"limit": 0}, too_big, {"offset": -1}, {"limit": "x"}):
            assert ro.get(path, params=params).status_code == 422, (path, params)
        # the annotation list requires a filter by design; the others do not
        want = 422 if path == "/v1/annotations" else 200
        assert ro.get(path).status_code == want
