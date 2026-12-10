"""Strict unified-diff submissions (``pg-unified-diff/1``), applied on the host.

An agent may return ``{"patch": {"format": "pg-unified-diff/1", "diff": "<text>"}, "trace": [...]}``
instead of full-file ``replacements``. The diff is applied here, in pure Python (no ``patch`` or
``git`` process), against the *immutable exported baseline* the agent was shown. The result is the
same normalized submission the scorers already understand (full-file replacements, plus explicit
deletions and creations for the image-bound runner). Any deviation raises :class:`PatchError`, which
the worker records as a deterministic ``agent_error``; nothing is guessed, offset or fuzzed.

Accepted grammar (anything else is rejected):

* optional ``diff --git a/P b/P`` plus ``index <hex>..<hex>[ 100644]``, ``new file mode 100644`` and
  ``deleted file mode 100644`` extended headers, consistent with the ``---``/``+++`` pair;
* ``--- a/P`` / ``+++ b/P`` (modify), ``--- /dev/null`` / ``+++ b/P`` (add) or
  ``--- a/P`` / ``+++ /dev/null`` (delete); the ``a/`` and ``b/`` prefixes are required;
* hunks ``@@ -l[,s] +l[,s] @@[ section]`` whose body line counts match the header, whose old and new
  line numbers are exact, and whose context and removed lines equal the baseline at that position;
* ``\\ No newline at end of file`` markers, which must agree with the baseline.

Error messages never echo diff content except complete (untruncated) paths, so a caller can redact
known secrets from them reliably.

Not supported (rejected): renames, copies, mode changes, symlinks, binary patches, adding or
deleting an empty file, paths with ``..``/absolute/Windows/``.git`` forms, case-insensitive
duplicate targets, and any edit to a protected (hidden test) path.
"""

import re
from collections.abc import Collection
from dataclasses import dataclass

FORMAT = "pg-unified-diff/1"
MAX_DIFF_BYTES = 400_000
MAX_FILES = 20  # same file budget as full-file replacements
MAX_HUNKS = 200
MAX_PATH = 512
MAX_FILE_BYTES = 256_000  # one resulting file (the exporter's per-file cap)
MAX_TOTAL_BYTES = 900_000  # all resulting content (stays under the 1 MB agent result line)
NO_EOL = "\\ No newline at end of file"
NULL = "/dev/null"
HUNK = re.compile(r"^@@ -(\d{1,9})(?:,(\d{1,9}))? \+(\d{1,9})(?:,(\d{1,9}))? @@(?: .*)?$")
INDEX = re.compile(r"^index [0-9a-f]{7,64}\.\.[0-9a-f]{7,64}(?: 100644)?$")
WINDOWS_ILLEGAL = re.compile(r"[\\:*?\"<>|\x00-\x1f\x7f]")


class PatchError(ValueError):
    """The submitted diff is invalid; the trial is an agent error, never a platform fault."""


@dataclass(frozen=True)
class FileChange:
    path: str
    kind: str  # modify | add | delete
    content: str | None  # new content; None for delete


@dataclass(frozen=True)
class AppliedPatch:
    changes: tuple[FileChange, ...]

    @property
    def replacements(self) -> list[list[str]]:
        """Modified and added files as ``[path, content]`` (the existing submission shape)."""
        return [[c.path, c.content] for c in self.changes if c.content is not None]

    @property
    def deletions(self) -> list[str]:
        return [c.path for c in self.changes if c.kind == "delete"]

    @property
    def creations(self) -> list[str]:
        """Paths that must not exist in the scoring repository before the submission is applied."""
        return [c.path for c in self.changes if c.kind == "add"]


def validate_path(path: str) -> str:
    if not isinstance(path, str) or not path or len(path) > MAX_PATH:
        raise PatchError("invalid path")
    if path.startswith("/") or WINDOWS_ILLEGAL.search(path) or "﻿" in path:
        raise PatchError(f"unsafe path {path!r}")
    for part in path.split("/"):
        if part in ("", ".", "..") or part.lower() == ".git" or part != part.rstrip(" ."):
            raise PatchError(f"unsafe path {path!r}")
    try:
        path.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise PatchError("path is not valid UTF-8") from exc
    return path


def _name(raw: str, prefix: str) -> str | None:
    """Path of a ``---``/``+++`` operand, or None for /dev/null."""
    if raw == NULL:
        return None
    if not raw.startswith(prefix):
        raise PatchError(f"file name must start with {prefix!r} or be {NULL}")
    return validate_path(raw[len(prefix) :])


@dataclass
class _Hunk:
    ostart: int
    olen: int
    nstart: int
    nlen: int
    body: list[tuple[str, str]]  # (' ' | '-' | '+', text)
    old_no_eol: bool = False
    new_no_eol: bool = False


@dataclass
class _FilePatch:
    path: str
    kind: str
    hunks: list[_Hunk]


def _parse_hunk(lines: list[str], i: int) -> tuple[_Hunk, int]:
    m = HUNK.match(lines[i])
    if not m:
        raise PatchError(f"malformed hunk header at line {i + 1}")
    ostart, olen = int(m.group(1)), int(m.group(2) if m.group(2) is not None else 1)
    nstart, nlen = int(m.group(3)), int(m.group(4) if m.group(4) is not None else 1)
    hunk = _Hunk(ostart, olen, nstart, nlen, [])
    i += 1
    o = n = 0

    def marker(line: str) -> None:
        if line != NO_EOL or not hunk.body:
            raise PatchError("unsupported backslash line")
        last = hunk.body[-1][0]
        if (last in " -" and hunk.old_no_eol) or (last in " +" and hunk.new_no_eol):
            raise PatchError("duplicate no-newline marker")
        hunk.old_no_eol |= last in " -"
        hunk.new_no_eol |= last in " +"

    while o < olen or n < nlen:
        if i >= len(lines):
            raise PatchError("hunk is shorter than its header says")
        line = lines[i]
        i += 1
        kind, text = line[:1], line[1:]
        if kind == "\\":
            marker(line)
            continue
        if kind == " ":
            o, n = o + 1, n + 1
        elif kind == "-":
            o += 1
        elif kind == "+":
            n += 1
        else:
            raise PatchError(f"malformed hunk body line {i}")
        if o > olen or n > nlen:
            raise PatchError("hunk is longer than its header says")
        hunk.body.append((kind, text))
    while i < len(lines) and lines[i].startswith("\\"):
        marker(lines[i])
        i += 1
    return hunk, i


def parse(diff: str) -> list[_FilePatch]:
    if not isinstance(diff, str):
        raise PatchError("diff must be a string")
    try:
        raw = diff.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise PatchError("diff is not valid UTF-8") from exc
    if len(raw) > MAX_DIFF_BYTES:
        raise PatchError(f"diff exceeds {MAX_DIFF_BYTES} bytes")
    if "\x00" in diff:
        raise PatchError("binary content (NUL) is not supported")
    if not diff:
        return []
    if not diff.endswith("\n"):
        raise PatchError("diff must end with a newline")
    lines = diff.split("\n")[:-1]
    out: list[_FilePatch] = []
    i, total_hunks = 0, 0
    while i < len(lines):
        header_path = None
        ext: set[str] = set()
        if lines[i].startswith("diff --git "):
            m = re.fullmatch(r"diff --git a/(\S.*) b/(\S.*)", lines[i])
            if not m or m.group(1) != m.group(2):
                raise PatchError("renames and copies are not supported")
            header_path = validate_path(m.group(1))
            i += 1
            while i < len(lines) and not lines[i].startswith(("--- ", "diff --git ")):
                line = lines[i]
                if line in ("new file mode 100644", "deleted file mode 100644"):
                    ext.add(line.split()[0])
                elif not INDEX.match(line):
                    raise PatchError(f"unsupported header at line {i + 1}")
                i += 1
        if i >= len(lines) or not lines[i].startswith("--- "):
            raise PatchError(f"unexpected line {min(i, len(lines) - 1) + 1}")
        old = _name(lines[i][4:], "a/")
        i += 1
        if i >= len(lines) or not lines[i].startswith("+++ "):
            raise PatchError("missing +++ line")
        new = _name(lines[i][4:], "b/")
        i += 1
        if old is None and new is None:
            raise PatchError("both sides are /dev/null")
        kind = "add" if old is None else "delete" if new is None else "modify"
        path = (new or old) or ""
        if kind == "modify" and old != new:
            raise PatchError("renames are not supported")
        if header_path is not None and header_path != path:
            raise PatchError("diff --git header disagrees with ---/+++ paths")
        if header_path is not None and (
            ("new" in ext) != (kind == "add") or ("deleted" in ext) != (kind == "delete")
        ):
            raise PatchError("file mode header disagrees with ---/+++ lines")
        hunks: list[_Hunk] = []
        while i < len(lines) and lines[i].startswith("@@"):
            hunk, i = _parse_hunk(lines, i)
            hunks.append(hunk)
            total_hunks += 1
            if total_hunks > MAX_HUNKS:
                raise PatchError(f"more than {MAX_HUNKS} hunks")
        if not hunks:
            raise PatchError(f"{path}: no hunks (empty-file add/delete is not supported)")
        if i < len(lines) and not lines[i].startswith(("diff --git ", "--- ")):
            raise PatchError(f"unexpected line after hunks: line {i + 1}")
        out.append(_FilePatch(path, kind, hunks))
        if len(out) > MAX_FILES:
            raise PatchError(f"more than {MAX_FILES} files")
    return out


def _split(content: str) -> tuple[list[str], bool]:
    """(lines, ends_with_newline); the empty file has no lines."""
    if content == "":
        return [], True
    if content.endswith("\n"):
        return content.split("\n")[:-1], True
    return content.split("\n"), False


def _apply(path: str, content: str, hunks: list[_Hunk], kind: str) -> str:
    lines, eol = _split(content)
    result: list[str] = []
    pos = 0
    new_eol = eol
    for h in hunks:
        start = h.ostart if h.olen == 0 else h.ostart - 1
        if start < pos or start + h.olen > len(lines):
            raise PatchError(f"{path}: hunk out of order or outside the file")
        result.extend(lines[pos:start])
        expect_new = len(result) + (1 if h.nlen else 0)
        if h.nstart != expect_new:
            raise PatchError(f"{path}: hunk new-side line number is wrong")
        reaches_end = start + h.olen == len(lines)
        if h.olen == 0 and reaches_end and lines and not eol:
            raise PatchError(f"{path}: cannot append after a line without a final newline")
        k = start
        for sign, text in h.body:
            if sign in " -":
                if lines[k] != text:
                    raise PatchError(f"{path}: context mismatch at line {k + 1}")
                k += 1
            if sign in " +":
                result.append(text)
        pos = k
        if h.old_no_eol and not (reaches_end and not eol):
            raise PatchError(f"{path}: no-newline marker does not match the baseline")
        if reaches_end and h.olen and not eol and not h.old_no_eol:
            raise PatchError(f"{path}: baseline has no final newline but the diff says it does")
        if reaches_end:
            new_eol = not h.new_no_eol
        elif h.new_no_eol:
            raise PatchError(f"{path}: no-newline marker outside the end of the file")
    result.extend(lines[pos:])
    if kind == "delete" and result:
        raise PatchError(f"{path}: a delete diff must remove every line")
    if kind == "add" and (len(hunks) != 1 or hunks[0].olen or hunks[0].ostart):
        raise PatchError(f"{path}: an add diff is one '@@ -0,0 +1,N @@' hunk")
    return "\n".join(result) + ("\n" if result and new_eol else "")


def apply_diff(
    diff: str,
    baseline: dict[str, str],
    *,
    protected: Collection[str] = (),
    allowed: Collection[str] | None = None,
    allow_add_delete: bool = True,
) -> AppliedPatch:
    """Apply ``diff`` to ``baseline`` ({path: text} as exported to the agent).

    ``protected`` paths (hidden tests) may not be touched. ``allowed``, when given, restricts every
    target to those paths (synthetic tasks' writable files). ``allow_add_delete=False`` limits the
    diff to modifications (synthetic scoring has no add/delete path)."""
    patches = parse(diff)
    seen: set[str] = set()
    guarded = {p.casefold() for p in protected}
    base_fold = {p.casefold(): p for p in baseline}
    changes: list[FileChange] = []
    total = 0
    for fp in patches:
        key = fp.path.casefold()
        if key in seen:
            raise PatchError(f"duplicate or conflicting target {fp.path!r}")
        seen.add(key)
        if key in guarded:
            raise PatchError(f"{fp.path}: protected path")
        if allowed is not None and fp.path not in allowed:
            raise PatchError(f"{fp.path}: not a writable path")
        if fp.kind != "modify" and not allow_add_delete:
            raise PatchError(f"{fp.path}: this task kind accepts modifications only")
        if fp.kind == "add":
            if key in base_fold:
                raise PatchError(f"{fp.path}: add of a path that already exists")
            parts = fp.path.split("/")
            for n in range(1, len(parts)):  # a file may not stand where a directory is needed
                if "/".join(parts[:n]).casefold() in base_fold:
                    raise PatchError(f"{fp.path}: parent is an existing file")
            if any(b.casefold().startswith(key + "/") for b in baseline):
                raise PatchError(f"{fp.path}: path is an existing directory")
            original = ""
        else:
            if fp.path not in baseline:
                raise PatchError(f"{fp.path}: not in the exported baseline")
            original = baseline[fp.path]
        content = _apply(fp.path, original, fp.hunks, fp.kind)
        if fp.kind == "delete":
            changes.append(FileChange(fp.path, "delete", None))
            continue
        size = len(content.encode("utf-8"))
        total += size
        if size > MAX_FILE_BYTES or total > MAX_TOTAL_BYTES:
            raise PatchError("resulting files exceed the size limits")
        changes.append(FileChange(fp.path, fp.kind, content))
    return AppliedPatch(tuple(sorted(changes, key=lambda c: c.path)))


def diff_targets(diff: str) -> list[str]:
    """Paths named by a trusted git-style diff (the hidden test_patch); lenient on purpose."""
    found: list[str] = []
    for line in diff.split("\n"):
        if line.startswith(("--- ", "+++ ")):
            name = line[4:].split("\t")[0].strip()
            if name != NULL:
                found.append(name[2:] if name[:2] in ("a/", "b/") else name)
    return sorted(set(found))


def protected_paths(hidden: dict[str, object]) -> set[str]:
    """Repository paths the hidden scoring material writes (test_files keys and test_patch)."""
    out: set[str] = set(hidden.get("test_files") or {})  # type: ignore[call-overload]
    if hidden.get("test_patch"):
        out |= set(diff_targets(str(hidden["test_patch"])))
    return out
