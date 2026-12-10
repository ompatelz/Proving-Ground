import re
from pathlib import Path

WF = (Path(__file__).parents[1] / ".github/workflows/action-integration.yml").read_text("utf-8")


def test_actions_are_commit_pinned():
    uses = re.findall(r"^\s*(?:- )?uses:\s*(\S+)", WF, re.M)
    uses = [u for u in uses if u != "./action"]  # the repo's own composite action
    assert uses and all(re.fullmatch(r"[\w./-]+@[0-9a-f]{40}", u) for u in uses)


def test_read_only_loopback_bounded_and_secretless():
    assert re.search(r"^permissions:\n  contents: read\n", WF, re.M)
    assert "timeout-minutes: 20" in WF and WF.count("timeout-minutes") >= 4
    assert "secrets." not in WF and "pull_request_target" not in WF
    assert "127.0.0.1:5432:5432" in WF and "0.0.0.0" not in WF


def test_composite_runs_over_verified_https_only():
    assert "uses: ./action" in WF and "https://localhost:8443" in WF
    assert (
        "continue-on-error: true" in WF
        and "inconclusive: neutral" in WF
        and "post-comment: 'false'" in WF
    )
    assert "SSL_CERT_FILE" in WF and "--host 127.0.0.1" in WF
    assert not re.search(r"--insecure|curl -k|verify\s*=\s*False|NODE_TLS_REJECT", WF)
    assert "key.pem" not in WF.split("upload-artifact")[1]  # the private key is never uploaded
