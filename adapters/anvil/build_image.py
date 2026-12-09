#!/usr/bin/env python3
"""Optional local build of the Anvil adapter image from an EXPLICIT source path.

    python adapters/anvil/build_image.py --anvil-src "<path to Anvil repo>" --manifest build.json

Reads Anvil read-only (never writes to it), copies only git-tracked package files (src/anvil,
pyproject.toml, README.md) plus the wrapper into a temporary Docker context, builds, and writes a
new manifest file (refuses to overwrite) with the Anvil revision, source hash, model mode and image
id. Nothing is pushed anywhere. Anvil's source carries no license file, so the image is for local
use on this machine only: do not publish or redistribute it.
"""

import argparse
import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
PACKAGE_PATHS = ("src/anvil", "pyproject.toml", "README.md")
SECRET_NAMES = (".env", ".sqlite", ".jsonl", ".key", ".pem")


CRLF = bytes([13, 10])


class BuildError(Exception):
    pass


def git(src: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(src), *args], capture_output=True, text=True, check=False, timeout=60
    )
    if done.returncode != 0:
        raise BuildError(f"git {' '.join(args)} failed: {done.stderr.strip()[:200]}")
    return done.stdout


def tracked_package_files(src: Path) -> list[str]:
    names = [n for n in git(src, "ls-files", "-z", "--", *PACKAGE_PATHS).split("\0") if n]
    if "pyproject.toml" not in names or not any(n.startswith("src/anvil/") for n in names):
        raise BuildError("not an Anvil checkout: pyproject.toml or src/anvil missing from git")
    bad = [n for n in names if n.endswith(SECRET_NAMES) or "/." in n]
    if bad:
        raise BuildError(f"refusing to copy suspicious files: {bad[:3]}")
    return sorted(names)


def source_sha256(src: Path, names: list[str]) -> str:
    h = hashlib.sha256()
    for name in names:
        h.update(name.encode() + b"\0" + hashlib.sha256((src / name).read_bytes()).digest())
    return h.hexdigest()


def assemble(src: Path, names: list[str], context: Path, provenance: dict[str, object]) -> None:
    for name in names:
        dest = context / "anvil-src" / name
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src / name, dest)
    for name in ("Dockerfile", ".dockerignore", "anvil_pg_adapter.py"):
        # LF only: with core.autocrlf a checkout has CRLF and the shebang would break in Linux.
        data = normalise_lf((HERE / name).read_bytes())
        (context / name).write_bytes(data)
    (context / "provenance.json").write_text(
        json.dumps(provenance, sort_keys=True), encoding="utf-8"
    )


def normalise_lf(data: bytes) -> bytes:
    return data.replace(CRLF, b"\n")


def docker(*args: str) -> str:
    done = subprocess.run(["docker", *args], capture_output=True, text=True, check=False)
    if done.returncode != 0:
        raise BuildError(f"docker {args[0]} failed: {(done.stderr or done.stdout).strip()[-400:]}")
    return done.stdout.strip()


def build(src: Path, tag: str, allow_dirty: bool, base: str) -> dict[str, object]:
    src = src.resolve(strict=True)
    revision = git(src, "rev-parse", "HEAD").strip()
    dirty = bool(git(src, "status", "--porcelain", "--", *PACKAGE_PATHS).strip())
    if dirty and not allow_dirty:
        raise BuildError(
            "Anvil package files have uncommitted changes; commit or pass --allow-dirty"
        )
    names = tracked_package_files(src)
    digest = source_sha256(src, names)
    wrapper = hashlib.sha256(normalise_lf((HERE / "anvil_pg_adapter.py").read_bytes())).hexdigest()
    provenance = {
        "anvil_revision": revision,
        "source_sha256": digest,
        "source_dirty": dirty,
        "model_mode": "mock",
        "built_with": {"wrapper_sha256": wrapper, "files": len(names)},
    }
    with tempfile.TemporaryDirectory(prefix="pg-anvil-ctx-") as tmp:
        context = Path(tmp)
        assemble(src, names, context, provenance)
        docker(
            "build",
            "--pull=false",
            "--tag",
            tag,
            "--label",
            "org.opencontainers.image.licenses=NOASSERTION",
            "--label",
            f"pg.anvil.revision={revision}",
            "--label",
            f"pg.anvil.source_sha256={digest}",
            str(context),
        )
    return {
        **provenance,
        "image_tag": tag,
        "image_id": docker("image", "inspect", "--format", "{{.Id}}", tag),
        "base_image": base,
        "base_image_id": docker("image", "inspect", "--format", "{{.Id}}", base),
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
        "--base-image", default="python:3.12-slim", help="must match the Dockerfile FROM"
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
