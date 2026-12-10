"""Strict unified-diff submissions (pg-unified-diff/1): exact application, hygiene, determinism."""

import json

import pytest

from proving_ground import patching, sandbox
from proving_ground.patching import PatchError, apply_diff

BASE = {
    "calc.py": "def add(a, b):\n    return a - b\n# end\n",
    "util.py": "def neg(x):\n    return -x\n",
    "tests/test_old.py": "import unittest\n",
    "nonl.txt": "one\ntwo",
    "crlf.txt": "a\r\nb\r\n",
}
FIX = (
    "diff --git a/calc.py b/calc.py\nindex 1111111..2222222 100644\n--- a/calc.py\n+++ b/calc.py\n"
    "@@ -1,3 +1,3 @@\n def add(a, b):\n-    return a - b\n+    return a + b\n # end\n"
)


def ok(diff, **kw):
    return apply_diff(diff, BASE, **kw)


def bad(diff, match, **kw):
    with pytest.raises(PatchError, match=match):
        apply_diff(diff, BASE, **kw)


# ---- normal operation -------------------------------------------------------------------------
def test_modify_with_git_headers_and_plain_headers_agree():
    git = ok(FIX)
    plain = ok(FIX.split("\n", 2)[2])  # drop the diff --git and index lines
    assert git == plain
    assert git.replacements == [["calc.py", "def add(a, b):\n    return a + b\n# end\n"]]
    assert git.deletions == [] and git.creations == []


def test_multi_hunk_multi_file_add_and_delete():
    diff = (
        "--- a/calc.py\n+++ b/calc.py\n@@ -1,1 +1,2 @@\n+# header\n def add(a, b):\n"
        "@@ -3,1 +4,1 @@\n-# end\n+# fin\n"
        "--- /dev/null\n+++ b/pkg/new.py\n@@ -0,0 +1,2 @@\n+x = 1\n+y = 2\n"
        "--- a/util.py\n+++ /dev/null\n@@ -1,2 +0,0 @@\n-def neg(x):\n-    return -x\n"
    )
    got = ok(diff)
    assert dict(map(tuple, got.replacements)) == {
        "calc.py": "# header\ndef add(a, b):\n    return a - b\n# fin\n",
        "pkg/new.py": "x = 1\ny = 2\n",
    }
    assert got.creations == ["pkg/new.py"] and got.deletions == ["util.py"]


def test_no_newline_markers_and_crlf_content_are_exact():
    nonl = (
        "--- a/nonl.txt\n+++ b/nonl.txt\n@@ -1,2 +1,2 @@\n one\n-two\n"
        "\\ No newline at end of file\n+TWO\n\\ No newline at end of file\n"
    )
    assert ok(nonl).replacements == [["nonl.txt", "one\nTWO"]]
    add_eol = (
        "--- a/nonl.txt\n+++ b/nonl.txt\n@@ -1,2 +1,2 @@\n one\n-two\n"
        "\\ No newline at end of file\n+two\n"
    )
    assert ok(add_eol).replacements == [["nonl.txt", "one\ntwo\n"]]
    crlf = "--- a/crlf.txt\n+++ b/crlf.txt\n@@ -1,2 +1,2 @@\n a\r\n-b\r\n+c\r\n"
    assert ok(crlf).replacements == [["crlf.txt", "a\r\nc\r\n"]]


def test_empty_diff_is_an_empty_submission_and_application_is_deterministic():
    assert ok("").changes == ()
    assert ok(FIX) == ok(FIX)


# ---- exactness: no fuzz, no offsets, no guessing ----------------------------------------------
def test_shifted_or_mismatched_context_is_rejected_not_searched():
    shifted = FIX.replace("@@ -1,3 +1,3 @@", "@@ -2,3 +2,3 @@")
    bad(shifted, "context mismatch|outside")
    wrong = FIX.replace("-    return a - b", "-    return a * b")
    bad(wrong, "context mismatch")
    bad(FIX.replace("+1,3 @@", "+2,3 @@"), "new-side line number")


def test_hunk_counts_must_match_the_body():
    bad(FIX.replace("-1,3 +1,3", "-1,4 +1,4"), "shorter")
    bad(FIX.replace("-1,3 +1,3", "-1,2 +1,2"), "longer|unexpected")
    bad(FIX + " extra context\n", "unexpected")


def test_no_newline_marker_must_match_the_baseline():
    wrong = (
        "--- a/calc.py\n+++ b/calc.py\n@@ -3,1 +3,1 @@\n-# end\n\\ No newline at end of file\n"
        "+# fin\n"
    )
    bad(wrong, "no-newline marker")
    bad(
        "--- a/nonl.txt\n+++ b/nonl.txt\n@@ -2,1 +2,1 @@\n-two\n+TWO\n", "no final newline"
    )  # baseline lacks the newline but the diff claims it has one


# ---- path and content hygiene -----------------------------------------------------------------
@pytest.mark.parametrize(
    "path",
    [
        "../x.py", "a/../x.py", "/abs.py", "C:/x.py", "C:\\x.py", "a\\b.py", ".git/config",
        "sub/.git/hooks", "a//b.py", "./a.py", "a/./b.py", "name .", "dir /x.py", "a\x01b",
        "CON:x", "x" * 600,
    ],
)  # fmt: skip
def test_unsafe_paths_are_rejected(path):
    bad(f"--- /dev/null\n+++ b/{path}\n@@ -0,0 +1,1 @@\n+x\n", "unsafe|invalid")


def test_headers_and_features_outside_the_grammar_are_rejected():
    for diff, match in [
        ("diff --git a/calc.py b/other.py\n--- a/calc.py\n+++ b/other.py\n@@ -1 +1 @@\n-a\n+b\n", "renames"),
        ("rename from a\nrename to b\n", "unexpected"),
        ("diff --git a/calc.py b/calc.py\nold mode 100644\nnew mode 100755\n", "unsupported header"),
        ("diff --git a/calc.py b/calc.py\nnew file mode 120000\n--- /dev/null\n+++ b/calc.py\n", "unsupported header"),
        ("diff --git a/x b/x\nGIT binary patch\nliteral 3\n", "unsupported header"),
        ("Binary files a/x and b/x differ\n", "unexpected"),
        ("--- calc.py\n+++ calc.py\n@@ -1 +1 @@\n-a\n+b\n", "must start"),
        ("--- a/calc.py\t2020-01-01\n+++ b/calc.py\n@@ -1 +1 @@\n-a\n+b\n", "unsafe|invalid"),
        ("--- a/calc.py\n+++ b/util.py\n@@ -1 +1 @@\n-a\n+b\n", "renames"),
        ("--- /dev/null\n+++ /dev/null\n", "both sides"),
        ("--- a/calc.py\n+++ b/calc.py\n", "no hunks"),
        ("--- a/calc.py\n+++ b/calc.py\n@@ nonsense @@\n", "malformed hunk header"),
        ("--- a/calc.py\n+++ b/calc.py\n@@ -1 +1 @@\n-def add(a, b):\n+x\n\\ other\n", "backslash"),
        ("hello\n", "unexpected"),
    ]:  # fmt: skip
        bad(diff, match)


def test_binary_nul_encoding_and_size_bounds():
    bad("--- a/calc.py\n+++ b/calc.py\n@@ -1 +1 @@\n-x\n+a\x00b\n", "NUL|binary")
    bad(FIX.rstrip("\n"), "newline")
    bad("--- a/calc.py\n+++ b/calc.py\n@@ -1 +1 @@\n-x\n+\ud800\n", "UTF-8")
    bad(FIX + "#" * patching.MAX_DIFF_BYTES + "\n", "exceeds")
    many = "".join(f"--- /dev/null\n+++ b/f{i}.py\n@@ -0,0 +1 @@\n+x\n" for i in range(21))
    bad(many, "more than 20 files")
    hunks = "--- a/crlf.txt\n+++ b/crlf.txt\n" + "@@ -1,0 +1,0 @@\n" * 201
    bad(hunks, "hunks")
    big = "".join(f"+{'x' * 99}\n" for i in range(2600))  # 260 KB resulting file
    bad(f"--- /dev/null\n+++ b/big.txt\n@@ -0,0 +1,2600 @@\n{big}", "size limits")


def test_duplicate_conflicting_and_existing_targets():
    one = "--- a/util.py\n+++ b/util.py\n@@ -1 +1 @@\n-def neg(x):\n+def neg(y):\n"
    bad(one + one, "duplicate")
    bad(one + one.replace("util.py", "UTIL.py"), "duplicate|not in the exported")
    bad("--- /dev/null\n+++ b/calc.py\n@@ -0,0 +1 @@\n+x\n", "already exists")
    bad("--- /dev/null\n+++ b/Calc.py\n@@ -0,0 +1 @@\n+x\n", "already exists")
    bad("--- /dev/null\n+++ b/calc.py/inner.py\n@@ -0,0 +1 @@\n+x\n", "parent is an existing file")
    bad("--- /dev/null\n+++ b/tests\n@@ -0,0 +1 @@\n+x\n", "existing directory")
    bad("--- a/missing.py\n+++ b/missing.py\n@@ -1 +1 @@\n-a\n+b\n", "not in the exported baseline")
    # a symlink / binary / oversized repo file is never exported, so it can never be modified
    bad("--- a/link\n+++ b/link\n@@ -1 +1 @@\n-a\n+b\n", "not in the exported baseline")


def test_delete_must_remove_every_line_and_add_must_be_one_zero_start_hunk():
    bad("--- a/util.py\n+++ /dev/null\n@@ -1,1 +0,0 @@\n-def neg(x):\n", "every line")
    bad("--- /dev/null\n+++ b/n.py\n@@ -0,0 +1 @@\n+a\n@@ -0,0 +2 @@\n+b\n", "one '@@")


def test_protected_allowed_and_modify_only_policies():
    test_diff = (
        "--- a/tests/test_old.py\n+++ b/tests/test_old.py\n@@ -1 +1 @@\n-import unittest\n+pass\n"
    )
    bad(test_diff, "protected", protected={"tests/test_old.py"})
    bad(test_diff, "protected", protected={"TESTS/test_old.py"})  # case-insensitive
    assert ok(test_diff).replacements  # not protected -> an ordinary edit
    bad(FIX, "not a writable path", allowed={"util.py"})
    bad(
        "--- /dev/null\n+++ b/n.py\n@@ -0,0 +1 @@\n+x\n",
        "modifications only",
        allow_add_delete=False,
    )


def test_protected_paths_come_from_hidden_files_and_test_patch():
    hidden = {
        "test_files": {"tests/test_calc.py": "x"},
        "test_patch": "diff --git a/t/a.py b/t/a.py\n--- a/t/a.py\n+++ b/t/a.py\n@@ -1 +1 @@\n-a\n+b\n",
    }
    assert patching.protected_paths(hidden) == {"tests/test_calc.py", "t/a.py"}
    assert patching.protected_paths({}) == set()


# ---- protocol line ----------------------------------------------------------------------------
M = "PG_AGENT:abc:"


def line(obj):
    return M + json.dumps(obj)


def test_parse_submission_accepts_exactly_the_two_forms():
    trace = [{"kind": "note", "summary": "s"}]
    assert sandbox.parse_submission(line({"replacements": [["a", "b"]], "trace": trace}), M, ())[
        0
    ] == [["a", "b"]]
    got = sandbox.parse_submission(
        line({"patch": {"format": patching.FORMAT, "diff": FIX}, "trace": trace}), M, ()
    )
    assert got == (FIX, trace)
    for obj in [
        {"patch": {"format": "pg-unified-diff/2", "diff": FIX}, "trace": trace},
        {"patch": {"format": patching.FORMAT}, "trace": trace},
        {"patch": {"format": patching.FORMAT, "diff": 5}, "trace": trace},
        {"patch": {"format": patching.FORMAT, "diff": FIX, "x": 1}, "trace": trace},
        {"patch": FIX, "trace": trace},
        {"patch": {"format": patching.FORMAT, "diff": FIX}, "replacements": [], "trace": trace},
        {"patch": {"format": patching.FORMAT, "diff": FIX}, "trace": "no"},
    ]:
        with pytest.raises(ValueError):
            sandbox.parse_submission(line(obj), M, ())
    # the legacy parser is unchanged and refuses the new form
    with pytest.raises(ValueError):
        sandbox.parse_result(
            line({"patch": {"format": patching.FORMAT, "diff": FIX}, "trace": trace}), M, ()
        )


def test_trace_is_redacted_before_truncation_and_keeps_only_public_fields():
    token = "pgt_" + "Ab3_-" * 6
    event = {
        "kind": "k" * 20 + token, "summary": "x" * 1985 + token, "tokens": 7,
        "reasoning": "PRIVATE", "thought": {"n": "PRIVATE"}, "analysis": ["PRIVATE"],
    }  # fmt: skip
    for form in ({"replacements": [], "trace": [event]},
                 {"patch": {"format": patching.FORMAT, "diff": ""}, "trace": [event]}):  # fmt: skip
        _, trace = sandbox.parse_submission(line(form), M, (token,))
        (clean,) = trace
        assert set(clean) == {"kind", "summary", "tokens"}
        assert "PRIVATE" not in json.dumps(trace)
        assert token[:6] not in clean["kind"] and token[:6] not in clean["summary"]
        assert len(clean["kind"]) <= 32 and len(clean["summary"]) <= 2000
