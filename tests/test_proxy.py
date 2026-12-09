"""Budget proxy against real PostgreSQL: caps hold under concurrency, keys stay in the proxy."""

import threading
import time

import httpx
import pytest
from conftest import requires_platform
from platform_helpers import make_run, run_server

from proving_ground import budget, leases
from proving_ground.proxy import ProxyConfig, create_proxy_app, load_config_from_env

pytestmark = requires_platform

CASSETTE = {
    "default": {"content": "pong", "prompt_tokens": 9, "completion_tokens": 2},
    "entries": {},
}


def _running_trial(pool, **run_kw):
    with pool.connection() as c:
        make_run(c, task_ids=["syn-add"], **run_kw)
        claim = leases.claim(c, "w", 60)
    with pool.connection() as c:
        token = budget.issue_credential(c, claim["trial_id"], claim["attempt_no"], 60)
    return claim, token


def _post(url, token, n=16):
    return httpx.post(
        url + "/v1/chat/completions",
        headers={"Authorization": f"Bearer {token}"},
        json={
            "model": "mock-model",
            "max_tokens": n,
            "messages": [{"role": "user", "content": "ping"}],
        },
        timeout=30,
    )


def _ledger(pool, trial_id):
    with pool.connection() as c:
        return c.execute("SELECT * FROM trial_budgets WHERE trial_id=%s", (trial_id,)).fetchone()


def test_cassette_replay_settles_actual_usage(pool):
    claim, token = _running_trial(pool)
    with run_server(create_proxy_app(pool, ProxyConfig(cassette=CASSETTE))) as url:
        r = _post(url, token)
    assert r.status_code == 200 and r.json()["choices"][0]["message"]["content"] == "pong"
    led = _ledger(pool, claim["trial_id"])
    assert (led["tokens_in"], led["tokens_out"], led["spent_micro"], led["reserved_micro"]) == (
        9,
        2,
        9 * 3 + 2 * 15,
        0,
    )


def test_trial_cap_is_a_hard_bound_under_concurrency(pool):
    # One call reserves ~(41 bytes*3 + 16*15)=363 micro-USD: a 1000 cap admits <=2 in flight.
    claim, token = _running_trial(pool, budgets={"per_trial_usd": 0.001, "per_run_usd": 5})
    peak, stop = [0], threading.Event()

    def watch():
        while not stop.is_set():
            led = _ledger(pool, claim["trial_id"])
            peak[0] = max(peak[0], led["spent_micro"] + led["reserved_micro"])

    cfg = ProxyConfig(cassette=CASSETTE)
    with run_server(create_proxy_app(pool, cfg)) as url:
        watcher = threading.Thread(target=watch)
        watcher.start()
        codes = []
        threads = [
            threading.Thread(target=lambda: codes.append(_post(url, token).status_code))
            for _ in range(40)
        ]
        [t.start() for t in threads]
        [t.join() for t in threads]
        stop.set()
        watcher.join()
    led = _ledger(pool, claim["trial_id"])
    assert peak[0] <= 1000 and led["spent_micro"] <= 1000 and led["reserved_micro"] == 0
    assert codes.count(200) * 57 == led["spent_micro"] and set(codes) <= {200, 402}
    assert codes.count(402) == led["denied_calls"] > 0  # some were refused: the cap really bound


def test_run_aggregate_cap_bounds_all_trials(pool):
    with pool.connection() as c:
        make_run(
            c,
            task_ids=["syn-add", "syn-clamp", "syn-even", "syn-reverse"],
            budgets={"per_trial_usd": 1, "per_run_usd": 0.0015},
            concurrency=4,
        )
        claims = [leases.claim(c, "w", 60) for _ in range(4)]
    with pool.connection() as c:
        tokens = [budget.issue_credential(c, k["trial_id"], 1, 60) for k in claims]
    with run_server(create_proxy_app(pool, ProxyConfig(cassette=CASSETTE))) as url:
        codes, threads = [], []
        for i in range(60):
            threads.append(
                threading.Thread(
                    target=lambda i=i: codes.append(_post(url, tokens[i % 4]).status_code)
                )
            )
        [t.start() for t in threads]
        [t.join() for t in threads]
    with pool.connection() as c:
        run = c.execute(
            "SELECT spent_micro, reserved_micro, run_cost_cap_micro FROM runs"
        ).fetchone()
    assert run["spent_micro"] <= run["run_cost_cap_micro"] == 1500 and run["reserved_micro"] == 0
    assert codes.count(200) * 57 == run["spent_micro"] and codes.count(402) > 0


def test_credentials_expire_revoke_and_reject(pool):
    claim, token = _running_trial(pool)
    with run_server(create_proxy_app(pool, ProxyConfig(cassette=CASSETTE))) as url:
        assert _post(url, "pgt_nonsense").status_code == 401
        assert _post(url, token).status_code == 200
        with pool.connection() as c:
            budget.close_attempt(c, claim["trial_id"], claim["attempt_no"])
        assert _post(url, token).status_code == 401  # revoked when the attempt ended
        with pool.connection() as c:
            expired = budget.issue_credential(c, claim["trial_id"], claim["attempt_no"], -1)
        assert _post(url, expired).status_code == 401


def test_unsettled_reservation_is_charged_in_full_at_close(pool):
    claim, token = _running_trial(pool)
    with pool.connection() as c:
        assert isinstance(budget.reserve(c, token, 400, 100, "m", "h"), budget.Reservation)
    with pool.connection() as c:  # simulates a proxy that died between reserve and settle
        ledger = budget.close_attempt(c, claim["trial_id"], 1)
    assert ledger["cost"] == 400
    assert _ledger(pool, claim["trial_id"])["reserved_micro"] == 0


def test_stale_credential_cannot_reserve_after_close(pool):
    claim, token = _running_trial(pool)
    with pool.connection() as c:
        assert budget.authenticate(c, token)  # the proxy's cheap pre-check passed...
    with pool.connection() as c:
        budget.close_attempt(
            c, claim["trial_id"], claim["attempt_no"]
        )  # ...then the attempt closed
    with pool.connection() as c:
        denied = budget.reserve(c, token, 400, 100, "m", "h")
    assert denied == budget.Denied("credential")
    led = _ledger(pool, claim["trial_id"])
    assert led["reserved_micro"] == 0 and led["spent_micro"] == 0
    with pool.connection() as c:
        assert (
            c.execute("SELECT count(*) n FROM proxy_calls WHERE status='reserved'").fetchone()["n"]
            == 0
        )


def test_close_racing_reserve_never_strands_a_reservation(pool):
    claim, token = _running_trial(pool, budgets={"per_trial_usd": 5, "per_run_usd": 5})
    barrier, results = threading.Barrier(25), []

    def reserver():
        barrier.wait()
        with pool.connection() as c:
            results.append(budget.reserve(c, token, 100, 10, "m", "h"))

    def closer():
        barrier.wait()
        time.sleep(0.01)
        with pool.connection() as c:
            budget.close_attempt(c, claim["trial_id"], claim["attempt_no"])

    threads = [threading.Thread(target=reserver) for _ in range(24)] + [
        threading.Thread(target=closer)
    ]
    [t.start() for t in threads]
    [t.join() for t in threads]
    led = _ledger(pool, claim["trial_id"])
    granted = [r for r in results if isinstance(r, budget.Reservation)]
    assert led["reserved_micro"] == 0  # nothing left reserved whichever side won each race
    assert led["spent_micro"] == 100 * len(granted)  # every granted reservation was charged in full
    with pool.connection() as c:
        assert (
            c.execute("SELECT count(*) n FROM proxy_calls WHERE status='reserved'").fetchone()["n"]
            == 0
        )
        assert c.execute("SELECT reserved_micro n FROM runs").fetchone()["n"] == 0


@pytest.mark.parametrize(
    "payload",
    [
        {"choices": [], "usage": {"prompt_tokens": 1, "completion_tokens": 1}},
        {"choices": [{"message": {"content": "x"}}], "usage": None},
        {
            "choices": [{"message": {"content": None}}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1},
        },
        {
            "choices": [{"message": {"content": "x"}}],
            "usage": {"prompt_tokens": "9", "completion_tokens": 1},
        },
        {"choices": "oops", "usage": {}},
        [1, 2, 3],
    ],
)
def test_malformed_provider_response_releases_the_reservation(pool, payload):
    claim, token = _running_trial(pool)
    cfg = ProxyConfig(
        provider="openai_compatible",
        base_url="http://u.test/v1",
        api_key="k" * 12,
        global_cap_micro=10**9,
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json=payload)),
    )
    with run_server(create_proxy_app(pool, cfg)) as url:
        r = _post(url, token)
    assert r.status_code == 502 and r.json()["error"]["type"] == "upstream_error"
    led = _ledger(pool, claim["trial_id"])
    assert (led["reserved_micro"], led["spent_micro"]) == (0, 0)
    with pool.connection() as c:
        assert [x["status"] for x in c.execute("SELECT status FROM proxy_calls")] == ["released"]
        assert c.execute("SELECT reserved_micro n FROM runs").fetchone()["n"] == 0


def test_provider_json_not_parseable_and_proxy_bugs_also_release(pool, monkeypatch):
    claim, token = _running_trial(pool)
    cfg = ProxyConfig(
        provider="openai_compatible",
        base_url="http://u.test/v1",
        api_key="k" * 12,
        global_cap_micro=10**9,
        transport=httpx.MockTransport(lambda r: httpx.Response(200, content=b"<html>not json")),
    )
    with run_server(create_proxy_app(pool, cfg)) as url:
        assert _post(url, token).status_code == 502
        monkeypatch.setattr(
            budget, "settle", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("db down"))
        )
        cfg.transport = httpx.MockTransport(
            lambda r: httpx.Response(
                200,
                json={
                    "choices": [{"message": {"content": "x"}}],
                    "usage": {"prompt_tokens": 1, "completion_tokens": 1},
                },
            )
        )
        assert (
            _post(url, token).status_code == 500
        )  # unexpected failure: still no leaked reservation
    assert _ledger(pool, claim["trial_id"])["reserved_micro"] == 0


def test_actual_overspend_is_recorded_not_clamped(pool):
    claim, token = _running_trial(pool)
    big = {
        "choices": [{"message": {"content": "x"}}],
        "usage": {"prompt_tokens": 100_000, "completion_tokens": 5},
    }
    cfg = ProxyConfig(
        provider="openai_compatible",
        base_url="http://u.test/v1",
        api_key="k" * 12,
        global_cap_micro=10**9,
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json=big)),
    )
    with run_server(create_proxy_app(pool, cfg)) as url:
        assert _post(url, token).status_code == 200
    led = _ledger(pool, claim["trial_id"])
    assert led["spent_micro"] == 100_000 * 3 + 5 * 15  # what the provider really billed
    assert led["overspend_micro"] > 0 and led["reserved_micro"] == 0
    with pool.connection() as c:
        row = c.execute(
            "SELECT overspend_micro, actual_micro, reserved_micro FROM proxy_calls"
        ).fetchone()
    assert row["overspend_micro"] == row["actual_micro"] - row["reserved_micro"] > 0


def test_malformed_content_length_is_a_client_error_not_a_crash(pool):
    import socket
    from urllib.parse import urlparse

    claim, token = _running_trial(pool)
    with run_server(create_proxy_app(pool, ProxyConfig(cassette=CASSETTE))) as url:
        host = urlparse(url)
        with socket.create_connection((host.hostname, host.port), timeout=5) as sock:
            sock.sendall(
                b"POST /v1/chat/completions HTTP/1.1\r\nHost: x\r\nContent-Length: abc\r\nConnection: close\r\n\r\n"
            )
            reply = sock.recv(200)
        assert _post(url, token).status_code == 200  # the server is still healthy
    assert reply.startswith(b"HTTP/1.1 400")


def test_bad_requests_and_cassette_miss_do_not_spend(pool):
    claim, token = _running_trial(pool)
    cfg = ProxyConfig(cassette={"entries": {}})  # no default: any unknown prompt is a miss
    with run_server(create_proxy_app(pool, cfg)) as url:
        assert _post(url, token).status_code == 404
        bad = httpx.post(
            url + "/v1/chat/completions",
            headers={"Authorization": f"Bearer {token}"},
            json={"model": "other-model", "messages": [{"role": "user", "content": "x"}]},
        )
        assert bad.status_code == 400
        huge = httpx.post(
            url + "/v1/chat/completions",
            headers={"Authorization": f"Bearer {token}"},
            content=b"x" * 300_000,
        )
        assert huge.status_code == 413
    led = _ledger(pool, claim["trial_id"])
    assert led["spent_micro"] == 0 and led["reserved_micro"] == 0


def test_real_provider_key_stays_in_proxy_and_cap_is_mandatory(pool, monkeypatch):
    seen = {}

    def upstream(request: httpx.Request) -> httpx.Response:
        seen["auth"], seen["body"] = request.headers["authorization"], request.content.decode()
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "hi"}}],
                "usage": {"prompt_tokens": 7, "completion_tokens": 1},
            },
        )

    claim, token = _running_trial(pool)
    cfg = ProxyConfig(
        provider="openai_compatible",
        base_url="http://upstream.test/v1",
        api_key="sk-REALKEY123456789",
        global_cap_micro=1_000_000,
        transport=httpx.MockTransport(upstream),
    )
    with run_server(create_proxy_app(pool, cfg)) as url:
        r = _post(url, token)
    assert r.status_code == 200 and seen["auth"] == "Bearer sk-REALKEY123456789"
    assert (
        "sk-REALKEY" not in r.text and token not in seen["body"]
    )  # key never goes back to the agent
    for var in ("PG_PROVIDER_BASE_URL", "PG_PROVIDER_API_KEY", "PG_REAL_SPEND_CAP_MICRO_USD"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("PG_PROVIDER", "openai_compatible")
    with pytest.raises(SystemExit):
        load_config_from_env()


def test_global_cap_applies_across_runs(pool):
    claim, token = _running_trial(pool)
    cfg = ProxyConfig(
        provider="openai_compatible",
        base_url="http://u.test/v1",
        api_key="k" * 12,
        global_cap_micro=100,
        transport=httpx.MockTransport(lambda r: httpx.Response(500)),
    )
    with run_server(create_proxy_app(pool, cfg)) as url:
        r = _post(url, token)
    assert r.status_code == 402 and r.json()["error"]["reason"] == "global_cap"
