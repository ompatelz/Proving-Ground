#!/usr/bin/env python3
"""Optional local build of the Anvil adapter image from an EXPLICIT source path.

    python adapters/anvil/build_image.py --anvil-src "<path to Anvil repo>" --manifest build.json

Reads Anvil read-only (never writes to it), copies only git-tracked regular package files
(src/anvil, pyproject.toml, README.md) plus the wrapper into a temporary Docker context, builds,
and writes a new manifest file (refuses to overwrite) with the Anvil revision, source hash, model
mode and image id. Symlinks, reparse points and anything resolving outside the source root are
refused. Nothing is pushed anywhere. Anvil's source carries no license file, so the image is for
local use on this machine only: do not publish or redistribute it.
"""

import argparse
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
PACKAGE_PATHS = ("src/anvil", "pyproject.toml", "README.md")
SECRET_NAMES = (".env", ".sqlite", ".jsonl", ".key", ".pem")
CRLF = bytes([13, 10])
REPARSE_POINT = 0x400  # Windows junctions and other reparse points
BASE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/:@-]{0,199}")


class BuildError(Exception):
    pass


def git(src: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(src), *args], capture_output=True, text=True, check=False, timeout=60
    )
    if done.returncode != 0:
        raise BuildError(f"git {' '.join(args)} failed: {done.stderr.strip()[:200]}")
    return done.stdout


def _is_link(path: Path) -> bool:
    st = path.lstat()
    return stat.S_ISLNK(st.st_mode) or bool(getattr(st, "st_file_attributes", 0) & REPARSE_POINT)


def read_source(src: Path, name: str) -> bytes:
    """Read one selected file, refusing links anywhere on its path and anything outside src.

    Every component is checked (so a symlinked PARENT directory is caught), then the resolved
    location, then the file is opened with O_NOFOLLOW where available to narrow the window
    between check and read."""
    try:
        root = src.resolve(strict=True)
        current = src
        for part in Path(name).parts:
            current = current / part
            if _is_link(current):
                raise BuildError(f"refusing symlink or reparse point in source path: {name}")
        if not current.resolve(strict=True).is_relative_to(root):
            raise BuildError(f"source path resolves outside the Anvil checkout: {name}")
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
        fd = os.open(current, flags)
    except OSError as exc:
        raise BuildError(f"cannot read source file {name}: {exc.strerror}") from exc
    with os.fdopen(fd, "rb") as f:
        if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
            raise BuildError(f"not a regular file: {name}")
        return f.read()


def tracked_package_files(src: Path) -> list[str]:
    listing = git(src, "ls-files", "-s", "-z", "--", *PACKAGE_PATHS).split("\0")
    names = []
    for entry in filter(None, listing):
        meta, _, name = entry.partition("\t")
        if meta.split()[0] == "120000":  # a symlink stored in git, whatever this OS checked out
            raise BuildError(f"refusing git-tracked symlink: {name}")
        names.append(name)
    if "pyproject.toml" not in names or not any(n.startswith("src/anvil/") for n in names):
        raise BuildError("not an Anvil checkout: pyproject.toml or src/anvil missing from git")
    bad = [n for n in names if n.endswith(SECRET_NAMES) or "/." in n]
    if bad:
        raise BuildError(f"refusing to copy suspicious files: {bad[:3]}")
    for name in names:
        read_source(src, name)  # fail early on links and out-of-tree paths
    return sorted(names)


def snapshot(src: Path, names: list[str]) -> dict[str, bytes]:
    """Read every selected file exactly once. The hash and the copy both come from these bytes,
    so a concurrent edit of the working tree can never make them disagree."""
    return {name: read_source(src, name) for name in names}


def digest_of(files: dict[str, bytes]) -> str:
    h = hashlib.sha256()
    for name in sorted(files):
        h.update(name.encode() + b"\0" + hashlib.sha256(files[name]).digest())
    return h.hexdigest()


def source_sha256(src: Path, names: list[str]) -> str:
    return digest_of(snapshot(src, names))


def normalise_lf(data: bytes) -> bytes:
    return data.replace(CRLF, b"\n")


def assemble(
    src: Path,
    names: list[str],
    context: Path,
    provenance: dict[str, object],
    files: dict[str, bytes] | None = None,
) -> None:
    """Write the context. With `files` (a snapshot) the exact hashed bytes are copied; without it
    each file is read now, with the link and boundary checks."""
    for name in names:
        dest = context / "anvil-src" / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(files[name] if files is not None else read_source(src, name))
    for name in ("Dockerfile", ".dockerignore", "anvil_pg_adapter.py"):
        # LF only: with core.autocrlf a checkout has CRLF and the shebang would break in Linux.
        (context / name).write_bytes(normalise_lf((HERE / name).read_bytes()))
    (context / "provenance.json").write_text(
        json.dumps(provenance, sort_keys=True), encoding="utf-8"
    )


def verify_context(context: Path, names: list[str], digest: str) -> None:
    """The bytes Docker will see must hash to the reported source_sha256."""
    copied = {n: (context / "anvil-src" / n).read_bytes() for n in names}
    if digest_of(copied) != digest:
        raise BuildError("build context does not match the recorded source hash")


def docker(*args: str) -> str:
    done = subprocess.run(["docker", *args], capture_output=True, text=True, check=False)
    if done.returncode != 0:
        raise BuildError(f"docker {args[0]} failed: {(done.stderr or done.stdout).strip()[-400:]}")
    return done.stdout.strip()


def build_args(
    context: Path, tag: str, base_ref: str, base_id: str, revision: str, digest: str, iidfile: Path
) -> list[str]:
    return [
        "build",
        "--pull=false",
        "--build-arg",
        f"BASE_IMAGE={base_ref}",
        "--iidfile",
        str(iidfile),
        "--tag",
        tag,
        "--label",
        "org.opencontainers.image.licenses=NOASSERTION",
        "--label",
        f"pg.anvil.revision={revision}",
        "--label",
        f"pg.anvil.source_sha256={digest}",
        "--label",
        f"pg.anvil.base_image_id={base_id}",
        str(context),
    ]


def build(src: Path, tag: str, allow_dirty: bool, base: str) -> dict[str, object]:
    if not BASE_RE.fullmatch(base):
        raise BuildError("invalid --base-image reference")
    src = src.resolve(strict=True)
    revision = git(src, "rev-parse", "HEAD").strip()
    dirty = bool(git(src, "status", "--porcelain", "--", *PACKAGE_PATHS).strip())
    if dirty and not allow_dirty:
        raise BuildError(
            "Anvil package files have uncommitted changes; commit or pass --allow-dirty"
        )
    # Resolve the base to its immutable local id and build FROM that exact id (no pull), so the
    # recorded base is the one actually used.
    base_id = docker("image", "inspect", "--format", "{{.Id}}", base)
    base_layers = json.loads(
        docker("image", "inspect", "--format", "{{json .RootFS.Layers}}", base_id)
    )
    names = tracked_package_files(src)
    files = snapshot(src, names)
    digest = digest_of(files)
    if (
        git(src, "rev-parse", "HEAD").strip() != revision
        or bool(git(src, "status", "--porcelain", "--", *PACKAGE_PATHS).strip()) != dirty
    ):
        raise BuildError("Anvil checkout changed while it was being read; retry on a quiet tree")
    wrapper = hashlib.sha256(normalise_lf((HERE / "anvil_pg_adapter.py").read_bytes())).hexdigest()
    provenance = {
        "anvil_revision": revision,
        "source_sha256": digest,
        "source_dirty": dirty,
        "model_mode": "mock",
        "base_image_id": base_id,
        "built_with": {"wrapper_sha256": wrapper, "files": len(names)},
    }
    # BuildKit cannot FROM a bare image id, so give that exact id a private tag named after it.
    base_ref = f"pg-anvil-base:{base_id.removeprefix('sha256:')[:16]}"
    with tempfile.TemporaryDirectory(prefix="pg-anvil-ctx-") as tmp:
        context = Path(tmp) / "context"
        context.mkdir()
        iidfile = Path(tmp) / "image.iid"  # beside, not inside, the Docker context
        assemble(src, names, context, provenance, files)
        verify_context(context, names, digest)
        docker("tag", base_id, base_ref)
        try:
            docker(*build_args(context, tag, base_ref, base_id, revision, digest, iidfile))
            if docker("image", "inspect", "--format", "{{.Id}}", base_ref) != base_id:
                raise BuildError("base tag changed during the build")
        finally:
            try:
                docker("rmi", base_ref)  # only removes the private tag, never the base image
            except BuildError:
                pass
        image_id = iidfile.read_text(encoding="utf-8").strip()  # the image actually built
    built_layers = json.loads(
        docker("image", "inspect", "--format", "{{json .RootFS.Layers}}", image_id)
    )
    if built_layers[: len(base_layers)] != base_layers:
        raise BuildError("built image does not sit on the requested base image layers")
    return {
        **provenance,
        "image_tag": tag,
        "image_id": image_id,
        "base_image": base,
        "built_at": datetime.now(UTC).isoformat(),
        "license_note": "Anvil source has no license file; local-use image, do not publish",
    }


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument(
        "--anvil-src", required=True, type=Path, help="path to the Anvil git checkout (read-only)"
    )
    p.add_argument("--tag", default="pg-anvil-adapter:local")
    p.add_argument(
        "--manifest", required=True, type=Path, help="new JSON file to write (never overwritten)"
    )
    p.add_argument("--allow-dirty", action="store_true")
    p.add_argument(
        "--base-image",
        default="python:3.12-slim",
        help="local base image to build FROM (resolved to its id; never pulled)",
    )
    args = p.parse_args(argv)
    if args.manifest.exists() or args.manifest.is_symlink():
        print(f"error: {args.manifest} exists; not overwriting", file=sys.stderr)
        return 3
    try:
        manifest = build(args.anvil_src, args.tag, args.allow_dirty, args.base_image)
    except (BuildError, OSError, subprocess.TimeoutExpired) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 3
    with open(args.manifest, "x", encoding="utf-8") as f:
        f.write(json.dumps(manifest, indent=2, sort_keys=True) + "\n")
    print(json.dumps(manifest, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
