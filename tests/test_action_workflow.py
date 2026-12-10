import re
from pathlib import Path

WF = (Path(__file__).parents[1] / ".github/workflows/action-integration.yml").read_text("utf-8")


def test_actions_are_commit_pinned():
    uses = re.findall(r"^\s*(?:- )?uses:\s*(\S+)", WF, re.M)
    assert uses and all(re.fullmatch(r"[\w./-]+@[0-9a-f]{40}", u) for u in uses)


def test_read_only_loopback_bounded_and_secretless():
    assert re.search(r"^permissions:\n  contents: read\n", WF, re.M)
    assert "timeout-minutes: 20" in WF and WF.count("timeout-minutes") >= 4
    assert "secrets." not in WF and "pull_request_target" not in WF
    assert "127.0.0.1:5432:5432" in WF and "0.0.0.0" not in WF
