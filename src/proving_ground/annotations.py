"""Append-only per-trial failure labels with explicit provenance, plus label-set calibration.

A *labelset* is one labeler's identity: source (``human`` | ``heuristic`` | ``judge``), labeler id,
labeler/rubric version, taxonomy version and a ``synthetic`` flag. An *annotation* attaches one
taxonomy label to one real trial inside a labelset; each labelset labels a trial at most once, and
nothing is ever updated or deleted (a changed opinion is a new labelset version). Labels carry no
free text, so no reasoning or secrets can be stored. Provenance is self-asserted: with one shared
write token the database cannot verify that a ``human`` labelset was really produced by that person.
Calibration reuses ``analysis.failures.calibrate`` and never claims agreement from synthetic labels,
non-human references or fewer than 50 matched labels. See docs/ANNOTATIONS.md.
"""

import re
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from proving_ground.analysis.failures import TAXONOMY, calibrate
from proving_ground.contracts import fingerprint
from proving_ground.db import Conn

SOURCES = ("human", "heuristic", "judge")
TAXONOMY_VERSION = fingerprint(list(TAXONOMY))[:16]
ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
TRIAL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:@/-]{0,63}$")
MAX_ITEMS = 200
MAX_MATCHED = 5000
MIN_CLAIM_LABELS = 50  # the source brief's hand-label target; callers may only raise it


class AnnotationError(ValueError):
    """Invalid input (HTTP 422)."""


class Conflict(RuntimeError):
    """Conflicting or duplicate identity (HTTP 409)."""


def _exact(body: Any, keys: set[str], name: str, optional: frozenset[str] = frozenset()) -> None:
    if not isinstance(body, dict) or not keys <= set(body) <= keys | optional:
        raise AnnotationError(f"{name} takes {sorted(keys)} (optional {sorted(optional)})")


def _name(value: Any, field: str, pattern: re.Pattern[str] = NAME_RE) -> str:
    if not isinstance(value, str) or not pattern.match(value):
        raise AnnotationError(f"{field} must match {pattern.pattern}")
    return value


def _labelset_spec(raw: Any) -> dict[str, Any]:
    _exact(
        raw,
        {"source", "labeler", "version", "synthetic"},
        "labelset",
        frozenset({"taxonomy_version"}),
    )
    if raw["source"] not in SOURCES:
        raise AnnotationError(f"source must be one of {SOURCES}")
    if type(raw["synthetic"]) is not bool:
        raise AnnotationError("synthetic must be an explicit boolean")
    if raw.get("taxonomy_version", TAXONOMY_VERSION) != TAXONOMY_VERSION:
        raise AnnotationError(f"taxonomy_version must be {TAXONOMY_VERSION} (the current taxonomy)")
    return {
        "source": raw["source"],
        "labeler": _name(raw["labeler"], "labeler"),
        "version": _name(raw["version"], "version"),
        "taxonomy_version": TAXONOMY_VERSION,
        "synthetic": raw["synthetic"],
    }


def _labelset_view(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "labelset_id": row["labelset_id"],
        "source": row["source"],
        "labeler": row["labeler"],
        "version": row["version"],
        "taxonomy_version": row["taxonomy_version"],
        "synthetic": row["synthetic"],
        "provenance_verified": False,  # always: a shared write token cannot attest authorship
        "created_at": row["created_at"].isoformat(),
    }


def _annotation_view(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "annotation_id": row["annotation_id"],
        "request_id": row["request_id"],
        "labelset_id": row["labelset_id"],
        "trial_id": row["trial_id"],
        "label": row["label"],
        "created_at": row["created_at"].isoformat(),
    }


def get_labelset(conn: Conn, labelset_id: str) -> dict[str, Any]:
    row = conn.execute(
        "SELECT * FROM annotation_labelsets WHERE labelset_id=%s", (labelset_id,)
    ).fetchone()
    if row is None:
        raise KeyError("labelset")
    out = _labelset_view(row)
    count = conn.execute(
        "SELECT count(*) AS n FROM annotations WHERE labelset_id=%s", (labelset_id,)
    ).fetchone()
    assert count is not None
    out["n_annotations"] = count["n"]
    return out


def _request_view(conn: Conn, request_id: str, created: bool) -> dict[str, Any]:
    req = conn.execute(
        "SELECT labelset_id FROM annotation_requests WHERE request_id=%s", (request_id,)
    ).fetchone()
    assert req is not None
    rows = conn.execute(
        "SELECT * FROM annotations WHERE request_id=%s ORDER BY trial_id LIMIT %s",
        (request_id, MAX_ITEMS),
    ).fetchall()
    return {
        "schema_version": 1,
        "request_id": request_id,
        "created": created,
        "labelset": get_labelset(conn, req["labelset_id"]),
        "annotations": [_annotation_view(r) for r in rows],
    }


def annotate(conn: Conn, body: dict[str, Any]) -> dict[str, Any]:
    """Record one batch (all or nothing). Replaying the same body is idempotent; reusing the
    request_id with a different body, labelling a trial twice in one labelset, or giving a
    conflicting label raises ``Conflict``. Only failed trials that have a result can be labelled."""
    # Validate EVERYTHING before fingerprinting or touching the database: every value is then a
    # plain str/bool inside pattern-checked containers, so canonicalization cannot fail.
    _exact(body, {"request_id", "labelset", "items"}, "annotation request")
    request_id = _name(body["request_id"], "request_id", ID_RE)
    items = body["items"]
    if not isinstance(items, list) or not 1 <= len(items) <= MAX_ITEMS:
        raise AnnotationError(f"items must be a list of 1..{MAX_ITEMS}")
    spec = _labelset_spec(body["labelset"])
    seen: set[str] = set()
    for item in items:
        _exact(item, {"trial_id", "label"}, "item")
        _name(item["trial_id"], "trial_id", TRIAL_RE)
        if not isinstance(item["label"], str) or item["label"] not in TAXONOMY:
            raise AnnotationError(f"label must be one of {list(TAXONOMY)}")
        if item["trial_id"] in seen:
            raise AnnotationError(f"duplicate trial_id in request: {item['trial_id']}")
        seen.add(item["trial_id"])
    try:
        request_hash = fingerprint(body)
    except (ValueError, TypeError, RecursionError):
        raise AnnotationError("request body is not canonical JSON") from None
    if replay := _replay(conn, request_id, request_hash):
        return replay
    _check_trials(conn, sorted(seen))
    labelset_id = fingerprint(spec)
    prior = conn.execute(
        "SELECT trial_id, label FROM annotations WHERE labelset_id=%s AND trial_id = ANY(%s)",
        (labelset_id, sorted(seen)),
    ).fetchall()
    if prior:
        if replay := _replay(conn, request_id, request_hash):  # a concurrent identical request won
            return replay
        first = prior[0]
        wants = {i["trial_id"]: i["label"] for i in items}
        kind = "duplicate" if wants[first["trial_id"]] == first["label"] else "conflicting"
        raise Conflict(
            f"{kind} annotation: trial {first['trial_id']} is already labelled in this labelset"
        )
    try:
        with conn.transaction():  # savepoint: a lost race must not poison the caller's transaction
            conn.execute(
                "INSERT INTO annotation_labelsets (labelset_id, source, labeler, version,"
                " taxonomy_version, synthetic) VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING",
                (
                    labelset_id,
                    spec["source"],
                    spec["labeler"],
                    spec["version"],
                    spec["taxonomy_version"],
                    spec["synthetic"],
                ),
            )
            conn.execute(
                "INSERT INTO annotation_requests (request_id, request_hash, labelset_id)"
                " VALUES (%s,%s,%s)",
                (request_id, request_hash, labelset_id),
            )
            for item in items:
                conn.execute(
                    "INSERT INTO annotations (annotation_id, request_id, labelset_id, trial_id,"
                    " label)"
                    " VALUES (%s,%s,%s,%s,%s)",
                    (
                        fingerprint(
                            {
                                "labelset": labelset_id,
                                "trial": item["trial_id"],
                                "label": item["label"],
                            }
                        ),
                        request_id,
                        labelset_id,
                        item["trial_id"],
                        item["label"],
                    ),
                )
    except psycopg.errors.UniqueViolation:
        again = conn.execute(
            "SELECT request_hash FROM annotation_requests WHERE request_id=%s", (request_id,)
        ).fetchone()
        if again and again["request_hash"] == request_hash:
            return _request_view(conn, request_id, False)  # identical concurrent replay
        raise Conflict(
            "concurrent request conflicts with an existing annotation or request_id"
        ) from None
    return _request_view(conn, request_id, True)


def _replay(conn: Conn, request_id: str, request_hash: str) -> dict[str, Any] | None:
    """Stored result of an identical earlier request; Conflict if the id was reused differently."""
    existing = conn.execute(
        "SELECT request_hash FROM annotation_requests WHERE request_id=%s", (request_id,)
    ).fetchone()
    if existing is None:
        return None
    if existing["request_hash"] != request_hash:
        raise Conflict("request_id was already used with different content")
    return _request_view(conn, request_id, False)


def _check_trials(conn: Conn, trial_ids: list[str]) -> None:
    rows = {
        r["trial_id"]: r
        for r in conn.execute(
            "SELECT t.trial_id, r.resolved, r.trial_id IS NOT NULL AS has_result FROM trials t"
            " LEFT JOIN results r USING (trial_id) WHERE t.trial_id = ANY(%s)",
            (trial_ids,),
        )
    }
    for tid in trial_ids:
        row = rows.get(tid)
        if row is None:
            raise AnnotationError(f"unknown trial {tid}")
        if not row["has_result"]:
            raise AnnotationError(f"trial {tid} has no result yet")
        if row["resolved"] is True:
            raise AnnotationError(f"trial {tid} is resolved; failure labels apply to failed trials")


def list_annotations(
    conn: Conn,
    *,
    trial_id: str | None = None,
    labelset_id: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> list[dict[str, Any]]:
    if (
        type(limit) is not int
        or not 1 <= limit <= MAX_ITEMS
        or type(offset) is not int
        or offset < 0
    ):
        raise AnnotationError(f"limit must be 1..{MAX_ITEMS} and offset >= 0")
    if trial_id is None and labelset_id is None:
        raise AnnotationError("filter by trial_id and/or labelset_id")
    where, params = [], []
    for col, val in (("trial_id", trial_id), ("labelset_id", labelset_id)):
        if val is not None:
            where.append(f"{col}=%s")
            params.append(val)
    rows = conn.execute(
        f"SELECT * FROM annotations WHERE {' AND '.join(where)}"
        " ORDER BY created_at, annotation_id LIMIT %s OFFSET %s",
        (*params, limit, offset),
    ).fetchall()
    return [_annotation_view(r) for r in rows]


def list_labelsets(conn: Conn, limit: int = 50, offset: int = 0) -> list[dict[str, Any]]:
    if (
        type(limit) is not int
        or not 1 <= limit <= MAX_ITEMS
        or type(offset) is not int
        or offset < 0
    ):
        raise AnnotationError(f"limit must be 1..{MAX_ITEMS} and offset >= 0")
    rows = conn.execute(
        "SELECT * FROM annotation_labelsets ORDER BY created_at, labelset_id LIMIT %s OFFSET %s",
        (limit, offset),
    ).fetchall()
    return [_labelset_view(r) for r in rows]


# -- calibration ----------------------------------------------------------------------------------
def create_calibration(conn: Conn, body: dict[str, Any]) -> dict[str, Any]:
    """Compare a candidate labelset with a reference labelset on the trials both labelled and store
    the exact labelset ids, matched-trial hash and sample size. Idempotent for the same inputs.
    ``agreement_claim_allowed`` needs a non-synthetic ``human`` reference and a non-synthetic
    candidate with at least ``min_labels`` (>= 50) matched trials; otherwise the stored report says
    why not and must not be quoted as agreement."""
    _exact(
        body,
        {"reference_labelset_id", "candidate_labelset_id"},
        "calibration",
        frozenset({"min_labels"}),
    )
    min_labels = body.get("min_labels", MIN_CLAIM_LABELS)
    if type(min_labels) is not int or not MIN_CLAIM_LABELS <= min_labels <= 100_000:
        raise AnnotationError(f"min_labels must be an integer in [{MIN_CLAIM_LABELS}, 100000]")
    ref = get_labelset(
        conn,
        _name(
            body["reference_labelset_id"], "reference_labelset_id", re.compile(r"^[0-9a-f]{64}$")
        ),
    )
    cand = get_labelset(
        conn,
        _name(
            body["candidate_labelset_id"], "candidate_labelset_id", re.compile(r"^[0-9a-f]{64}$")
        ),
    )
    if ref["labelset_id"] == cand["labelset_id"]:
        raise AnnotationError("reference and candidate must be different labelsets")
    if ref["taxonomy_version"] != cand["taxonomy_version"]:
        raise AnnotationError("labelsets use different taxonomy versions and cannot be matched")
    rows = conn.execute(
        "SELECT a.trial_id, a.label AS ref, b.label AS cand,"
        " coalesce(s.provenance->>'kind' = 'synthetic', false) AS suite_synthetic,"
        " coalesce(res.provenance->>'synthetic_or_observed' = 'synthetic', false)"
        " AS result_synthetic,"
        " ag.adapter = 'mock' AS mock_agent"
        " FROM annotations a JOIN annotations b ON a.trial_id=b.trial_id"
        " JOIN trials t ON t.trial_id=a.trial_id JOIN runs r ON r.run_id=t.run_id"
        " JOIN suites s ON s.suite_id=r.suite_id AND s.version=r.suite_version"
        " JOIN agents ag ON ag.agent_id=r.agent_id"
        " LEFT JOIN results res ON res.trial_id=t.trial_id"
        " WHERE a.labelset_id=%s AND b.labelset_id=%s ORDER BY a.trial_id LIMIT %s",
        (ref["labelset_id"], cand["labelset_id"], MAX_MATCHED + 1),
    ).fetchall()
    if len(rows) > MAX_MATCHED:
        raise AnnotationError(
            f"more than {MAX_MATCHED} matched trials; calibrate a subset run first"
        )
    matched_hash = fingerprint([[r["trial_id"], r["ref"], r["cand"]] for r in rows])
    # Synthetic-ness is also derived from the immutable evidence behind each trial (its suite's
    # provenance, its result's provenance, a mock agent), never only from the caller's flag.
    evidence = {
        "n_synthetic_trials": sum(
            r["suite_synthetic"] or r["result_synthetic"] or r["mock_agent"] for r in rows
        ),
        "suite_synthetic": sum(r["suite_synthetic"] for r in rows),
        "result_marked_synthetic": sum(r["result_synthetic"] for r in rows),
        "mock_agent": sum(r["mock_agent"] for r in rows),
    }
    evidence_hash = fingerprint(
        [
            [r["trial_id"], r["suite_synthetic"], r["result_synthetic"], r["mock_agent"]]
            for r in rows
        ]
    )
    calibration_id = fingerprint(
        {
            "ref": ref["labelset_id"],
            "cand": cand["labelset_id"],
            "matched": matched_hash,
            "evidence": evidence_hash,
            "min": min_labels,
        }
    )
    prior = conn.execute(
        "SELECT * FROM annotation_calibrations WHERE calibration_id=%s", (calibration_id,)
    ).fetchone()
    if prior:
        return _calibration_view(prior) | {"created": False}
    blockers = []
    if ref["source"] != "human":
        blockers.append("reference labelset is not human-sourced")
    if ref["synthetic"] or cand["synthetic"]:
        blockers.append("a synthetic labelset is involved")
    if evidence["n_synthetic_trials"]:
        blockers.append(
            f"{evidence['n_synthetic_trials']} matched trials come from synthetic suites, "
            "results or mock agents"
        )
    if len(rows) < min_labels:
        blockers.append(f"only {len(rows)} matched labels; need >= {min_labels}")
    report: dict[str, Any] = {
        "schema": "pg-annotation-calibration/1",
        "reference": ref | {"n_annotations": ref["n_annotations"]},
        "candidate": cand,
        "n_matched": len(rows),
        "matched_trials_hash": matched_hash,
        "trial_evidence": evidence | {"evidence_hash": evidence_hash},
        "min_labels": min_labels,
        "provenance_verified": False,
        "bootstrap": "percentile, seed 0, 2000 resamples (descriptive; see docs/ANNOTATIONS.md)",
    }
    if rows:
        stats = calibrate(
            f"{cand['source']}:{cand['labeler']}@{cand['version']}",
            [r["cand"] for r in rows],
            [r["ref"] for r in rows],
            min_labels=min_labels,
        )
        report["calibration"] = stats
    allowed = not blockers
    report["agreement_claim_allowed"] = allowed
    report["blockers"] = blockers
    conn.execute(
        "INSERT INTO annotation_calibrations (calibration_id, reference_labelset_id,"
        " candidate_labelset_id, matched_trials_hash, n_matched, min_labels,"
        " agreement_claim_allowed,"
        " report) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)",
        (
            calibration_id,
            ref["labelset_id"],
            cand["labelset_id"],
            matched_hash,
            len(rows),
            min_labels,
            allowed,
            Jsonb(report),
        ),
    )
    row = conn.execute(
        "SELECT * FROM annotation_calibrations WHERE calibration_id=%s", (calibration_id,)
    ).fetchone()
    assert row is not None
    return _calibration_view(row) | {"created": True}


def _calibration_view(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "calibration_id": row["calibration_id"],
        "reference_labelset_id": row["reference_labelset_id"],
        "candidate_labelset_id": row["candidate_labelset_id"],
        "matched_trials_hash": row["matched_trials_hash"],
        "n_matched": row["n_matched"],
        "min_labels": row["min_labels"],
        "agreement_claim_allowed": row["agreement_claim_allowed"],
        "report": row["report"],
        "created_at": row["created_at"].isoformat(),
    }


def get_calibration(conn: Conn, calibration_id: str) -> dict[str, Any]:
    row = conn.execute(
        "SELECT * FROM annotation_calibrations WHERE calibration_id=%s", (calibration_id,)
    ).fetchone()
    if row is None:
        raise KeyError("calibration")
    return _calibration_view(row)


def list_calibrations(conn: Conn, limit: int = 50, offset: int = 0) -> list[dict[str, Any]]:
    if (
        type(limit) is not int
        or not 1 <= limit <= MAX_ITEMS
        or type(offset) is not int
        or offset < 0
    ):
        raise AnnotationError(f"limit must be 1..{MAX_ITEMS} and offset >= 0")
    rows = conn.execute(
        "SELECT * FROM annotation_calibrations ORDER BY created_at, calibration_id"
        " LIMIT %s OFFSET %s",
        (limit, offset),
    ).fetchall()
    return [_calibration_view(r) for r in rows]
