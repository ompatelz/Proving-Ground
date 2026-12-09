"""Spend accounting shared by the worker (issues credentials) and the proxy (enforces caps).

Every provider call first *reserves* its worst case against three counters, atomically, in one
transaction: the trial, the run, and (for real providers) a global cap. Postgres row locks
serialize concurrent reservations, so the sum of reserved + spent can never exceed a cap even
with many concurrent callers. Settlement replaces the reservation with the provider-reported
usage; an unsettled reservation (crashed proxy, killed agent) is charged in full at attempt close.
"""

import hashlib
import secrets
from dataclasses import dataclass
from typing import Any

from proving_ground.db import Conn

GLOBAL_LOCK = 727002


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def issue_credential(conn: Conn, trial_id: str, attempt_no: int, ttl_s: int) -> str:
    """Short-lived, single-trial bearer token. Only its hash is stored."""
    token = "pgt_" + secrets.token_urlsafe(24)
    conn.execute(
        "INSERT INTO credentials (token_hash, trial_id, attempt_no, expires_at)"
        " VALUES (%s,%s,%s, now()+make_interval(secs => %s))",
        (hash_token(token), trial_id, attempt_no, ttl_s),
    )
    return token


@dataclass(frozen=True)
class Denied:
    reason: str


@dataclass(frozen=True)
class Reservation:
    call_id: str
    trial_id: str
    run_id: str
    attempt_no: int


def authenticate(conn: Conn, token: str) -> dict[str, Any] | None:
    """Return the credential's trial only if it is unexpired, unrevoked and the attempt is live."""
    return conn.execute(
        "SELECT c.trial_id, c.attempt_no, t.run_id FROM credentials c JOIN trials t USING (trial_id)"
        " WHERE c.token_hash=%s AND NOT c.revoked AND c.expires_at > now() AND t.status='running'"
        " AND t.attempt_count=c.attempt_no",
        (hash_token(token),),
    ).fetchone()


def reserve(
    conn: Conn,
    token: str,
    micro: int,
    tokens: int,
    model: str,
    request_hash: str,
    global_cap_micro: int | None = None,
) -> Reservation | Denied:
    """Atomically reserve; the denial is itself logged (and flagged) so the worker can classify.

    The credential is re-verified *inside this transaction under a row lock* (FOR SHARE), so it
    cannot be revoked between the proxy's authentication and the reservation: ``close_attempt``
    updates the same row first and therefore either waits for this reservation (and charges it)
    or runs first (and this call is refused). No reservation can outlive a closed attempt."""
    cred = conn.execute(
        "SELECT c.trial_id, c.attempt_no, t.run_id FROM credentials c JOIN trials t USING (trial_id)"
        " WHERE c.token_hash=%s AND NOT c.revoked AND c.expires_at > now() AND t.status='running'"
        " AND t.attempt_count=c.attempt_no FOR SHARE OF c",
        (hash_token(token),),
    ).fetchone()
    if cred is None:
        return Denied("credential")
    if global_cap_micro is not None:
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (GLOBAL_LOCK,))
        total = conn.execute(
            "SELECT coalesce(sum(spent_micro + reserved_micro),0) AS t FROM runs"
        ).fetchone()
        if total and total["t"] + micro > global_cap_micro:
            return _deny(conn, cred, "global_cap", model, request_hash)
    # Lock order is credential -> trial -> run, the same as close_attempt, so no deadlock.
    ok = conn.execute(
        "UPDATE trial_budgets SET reserved_micro=reserved_micro+%s, reserved_tokens=reserved_tokens+%s"
        " WHERE trial_id=%s AND spent_micro+reserved_micro+%s <= cost_cap_micro"
        " AND used_tokens+reserved_tokens+%s <= token_cap RETURNING 1",
        (micro, tokens, cred["trial_id"], micro, tokens),
    ).fetchone()
    if not ok:
        return _deny(conn, cred, "trial_cap", model, request_hash)
    ok = conn.execute(
        "UPDATE runs SET reserved_micro=reserved_micro+%s WHERE run_id=%s"
        " AND spent_micro+reserved_micro+%s <= run_cost_cap_micro RETURNING 1",
        (micro, cred["run_id"], micro),
    ).fetchone()
    if not ok:
        conn.rollback()  # undo the trial-level reservation made above (and the credential lock)
        return _deny(conn, cred, "run_cap", model, request_hash)
    row = conn.execute(
        "INSERT INTO proxy_calls (trial_id, attempt_no, status, reserved_micro, reserved_tokens, model,"
        " request_hash) VALUES (%s,%s,'reserved',%s,%s,%s,%s) RETURNING call_id::text AS call_id",
        (cred["trial_id"], cred["attempt_no"], micro, tokens, model, request_hash),
    ).fetchone()
    assert row is not None
    return Reservation(row["call_id"], cred["trial_id"], cred["run_id"], cred["attempt_no"])


def _deny(conn: Conn, cred: dict[str, Any], reason: str, model: str, request_hash: str) -> Denied:
    conn.execute(
        "UPDATE trial_budgets SET denied_calls=denied_calls+1 WHERE trial_id=%s",
        (cred["trial_id"],),
    )
    conn.execute(
        "INSERT INTO proxy_calls (trial_id, attempt_no, status, model, request_hash, detail)"
        " VALUES (%s,%s,'denied',%s,%s,%s)",
        (cred["trial_id"], cred["attempt_no"], model, request_hash, reason),
    )
    return Denied(reason)


def settle(conn: Conn, res: Reservation, actual_micro: int, tin: int, tout: int) -> None:
    """Replace the reservation by the provider-reported usage. Usage above the reservation is
    charged in full and recorded as overspend (the ledger is truthful; it is not clamped)."""
    conn.execute("SELECT 1 FROM trial_budgets WHERE trial_id=%s FOR UPDATE", (res.trial_id,))
    # (trial lock first: same order as reserve and close_attempt, so no lock-order deadlock)
    call = conn.execute(
        "SELECT reserved_micro, reserved_tokens FROM proxy_calls WHERE call_id=%s AND status='reserved'"
        " FOR UPDATE",
        (res.call_id,),
    ).fetchone()
    if call is None:
        return  # already charged by attempt close; nothing to do
    actual = actual_micro
    over = max(
        0, actual_micro - call["reserved_micro"]
    )  # estimate was too low: record, do not hide
    used = tin + tout
    conn.execute(
        "UPDATE trial_budgets SET reserved_micro=reserved_micro-%s, reserved_tokens=reserved_tokens-%s,"
        " spent_micro=spent_micro+%s, used_tokens=used_tokens+%s, tokens_in=tokens_in+%s,"
        " tokens_out=tokens_out+%s, overspend_micro=overspend_micro+%s WHERE trial_id=%s",
        (
            call["reserved_micro"],
            call["reserved_tokens"],
            actual,
            used,
            tin,
            tout,
            over,
            res.trial_id,
        ),
    )
    conn.execute(
        "UPDATE runs SET reserved_micro=reserved_micro-%s, spent_micro=spent_micro+%s WHERE run_id=%s",
        (call["reserved_micro"], actual, res.run_id),
    )
    conn.execute(
        "UPDATE proxy_calls SET status='settled', actual_micro=%s, tokens_in=%s, tokens_out=%s,"
        " overspend_micro=%s WHERE call_id=%s",
        (actual, tin, tout, over, res.call_id),
    )


def release(conn: Conn, res: Reservation, detail: str) -> None:
    """Provider failed before producing usage: give the reservation back."""
    conn.execute("SELECT 1 FROM trial_budgets WHERE trial_id=%s FOR UPDATE", (res.trial_id,))
    # (trial lock first: same order as reserve and close_attempt, so no lock-order deadlock)
    call = conn.execute(
        "SELECT reserved_micro, reserved_tokens FROM proxy_calls WHERE call_id=%s AND status='reserved'"
        " FOR UPDATE",
        (res.call_id,),
    ).fetchone()
    if call is None:
        return
    conn.execute(
        "UPDATE trial_budgets SET reserved_micro=reserved_micro-%s, reserved_tokens=reserved_tokens-%s"
        " WHERE trial_id=%s",
        (call["reserved_micro"], call["reserved_tokens"], res.trial_id),
    )
    conn.execute(
        "UPDATE runs SET reserved_micro=reserved_micro-%s WHERE run_id=%s",
        (call["reserved_micro"], res.run_id),
    )
    conn.execute(
        "UPDATE proxy_calls SET status='released', detail=%s WHERE call_id=%s",
        (detail[:200], res.call_id),
    )


def charge_uncertain(conn: Conn, res: Reservation, reason: str) -> None:
    """The provider may have processed (and billed) the call but we cannot know the usage:
    keep the worst case as spend and remember why. Never release in this situation."""
    conn.execute("SELECT 1 FROM trial_budgets WHERE trial_id=%s FOR UPDATE", (res.trial_id,))
    call = conn.execute(
        "SELECT reserved_micro, reserved_tokens FROM proxy_calls WHERE call_id=%s AND status='reserved'"
        " FOR UPDATE",
        (res.call_id,),
    ).fetchone()
    if call is None:
        return
    conn.execute(
        "UPDATE trial_budgets SET reserved_micro=reserved_micro-%s, reserved_tokens=reserved_tokens-%s,"
        " spent_micro=spent_micro+%s, used_tokens=used_tokens+%s WHERE trial_id=%s",
        (
            call["reserved_micro"],
            call["reserved_tokens"],
            call["reserved_micro"],
            call["reserved_tokens"],
            res.trial_id,
        ),
    )
    conn.execute(
        "UPDATE runs SET reserved_micro=reserved_micro-%s, spent_micro=spent_micro+%s WHERE run_id=%s",
        (call["reserved_micro"], call["reserved_micro"], res.run_id),
    )
    conn.execute(
        "UPDATE proxy_calls SET status='charged_unsettled', actual_micro=reserved_micro, detail=%s"
        " WHERE call_id=%s",
        ("uncertain: " + reason[:150], res.call_id),
    )


def close_attempt(conn: Conn, trial_id: str, attempt_no: int) -> dict[str, int]:
    """Revoke the attempt's credentials, conservatively charge unsettled calls, return the ledger."""
    conn.execute(
        "UPDATE credentials SET revoked=true WHERE trial_id=%s AND attempt_no=%s",
        (trial_id, attempt_no),
    )
    run_id = conn.execute("SELECT run_id FROM trials WHERE trial_id=%s", (trial_id,)).fetchone()
    assert run_id is not None
    # Lock order trial -> run matches reserve(); an in-flight proxy settle holds these locks first.
    conn.execute("SELECT 1 FROM trial_budgets WHERE trial_id=%s FOR UPDATE", (trial_id,))
    for call in conn.execute(
        "SELECT call_id::text AS call_id, reserved_micro, reserved_tokens FROM proxy_calls"
        " WHERE trial_id=%s AND attempt_no=%s AND status='reserved' FOR UPDATE",
        (trial_id, attempt_no),
    ).fetchall():
        conn.execute(
            "UPDATE trial_budgets SET reserved_micro=reserved_micro-%s, reserved_tokens=reserved_tokens-%s,"
            " spent_micro=spent_micro+%s, used_tokens=used_tokens+%s WHERE trial_id=%s",
            (
                call["reserved_micro"],
                call["reserved_tokens"],
                call["reserved_micro"],
                call["reserved_tokens"],
                trial_id,
            ),
        )
        conn.execute(
            "UPDATE runs SET reserved_micro=reserved_micro-%s, spent_micro=spent_micro+%s WHERE run_id=%s",
            (call["reserved_micro"], call["reserved_micro"], run_id["run_id"]),
        )
        conn.execute(
            "UPDATE proxy_calls SET status='charged_unsettled', actual_micro=reserved_micro WHERE call_id=%s::uuid",
            (call["call_id"],),
        )
    ledger = conn.execute(
        "SELECT spent_micro AS cost, tokens_in, tokens_out, denied_calls AS denied,"
        " overspend_micro AS overspend FROM trial_budgets"
        " WHERE trial_id=%s",
        (trial_id,),
    ).fetchone()
    assert ledger is not None
    return dict(ledger)
