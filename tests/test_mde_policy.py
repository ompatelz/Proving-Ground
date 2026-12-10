"""F17: MDE assumptions are declared by the gate policy, versioned with it, and never guessed."""

import httpx
import pytest
from conftest import requires_platform
from platform_helpers import run_server
from test_api import POLICY, R, W, _agent, _finish, _run, _suite

from proving_ground.analysis import GatePolicy
from proving_ground.api import create_app

LEGACY = {k: v for k, v in POLICY.items()}


def test_policy_without_assumptions_keeps_its_serialisation_and_digest_inputs():
    p = GatePolicy.from_dict(LEGACY)
    assert p.mde_assumptions is None and "mde_assumptions" not in p.to_dict()
    with_a = GatePolicy.from_dict(LEGACY | {"mde_assumptions": {"discordance": 0.3}})
    assert with_a.to_dict()["mde_assumptions"] == {"discordance": 0.3}
    assert with_a.digest != p.digest  # assumptions are part of the policy version


@pytest.mark.parametrize(
    "bad",
    [
        {},
        {"alpha": 0.05},
        {"discordance": 0},
        {"discordance": 1.5},
        {"discordance": True},
        {"discordance": float("nan")},
        {"task_concentration": 0},
        {"effect_sd": -1},
        "0.3",
    ],
)
def test_invalid_mde_assumptions_are_rejected(bad):
    with pytest.raises(ValueError):
        GatePolicy.from_dict(LEGACY | {"mde_assumptions": bad})


@pytest.fixture
def api(pool):
    with run_server(create_app(pool, W, R)) as url:
        yield httpx.Client(base_url=url, headers={"Authorization": f"Bearer {W}"}, timeout=60)


@requires_platform
def test_gate_uses_the_policys_declared_assumptions_and_labels_them(api, pool):
    _suite(api)
    base, cand = _agent(api, sha="1" * 40), _agent(api, sha="2" * 40)
    rb, rc = _run(api, base, "b").json(), _run(api, cand, "c").json()
    _finish(
        pool,
        {
            rb["run_id"]: {f"t{i:02d}" for i in range(6)},
            rc["run_id"]: {f"t{i:02d}" for i in range(9)},
        },
    )
    comp = api.post(
        "/v1/comparisons",
        json={
            "client_request_id": "k",
            "base_run_id": rb["run_id"],
            "candidate_run_id": rc["run_id"],
        },
    ).json()
    assert comp["mde"]["status"] == "unavailable" and "discordance" in comp["mde"]["reason"]
    silent = api.post("/v1/policies", json=POLICY | {"name": "no-assumptions"}).json()
    declared = api.post(
        "/v1/policies",
        json=POLICY | {"name": "declared", "mde_assumptions": {"discordance": 0.3}},
    )
    assert declared.status_code == 201, declared.text
    assert (
        api.post(
            "/v1/policies",
            json=POLICY | {"name": "declared", "mde_assumptions": {"discordance": 0.4}},
        ).status_code
        == 409
    )
    plain = api.post(
        "/v1/gates/check",
        json={"comparison_id": comp["comparison_id"], "policy_id": silent["policy_id"]},
    ).json()
    assert plain["mde"]["status"] == "unavailable"  # nothing declared, nothing guessed
    got = api.post(
        "/v1/gates/check", json={"comparison_id": comp["comparison_id"], "policy_id": "declared"}
    ).json()
    assert (
        got["mde"]["status"] == "available"
    )  # value may be None: n=12 may detect nothing in the grid
    assert got["mde"]["assumptions"]["discordance"] == pytest.approx(0.3)
    assert got["policy"]["thresholds"]["mde_assumptions"] == {"discordance": 0.3}
    again = api.post(
        "/v1/gates/check", json={"comparison_id": comp["comparison_id"], "policy_id": "declared"}
    ).json()
    assert again["mde"] == got["mde"]  # the stored check pins its MDE
    view = api.get(f"/v1/comparisons/{comp['comparison_id']}").json()
    assert view["mde"]["assumption_source"].startswith("policy:declared@")
