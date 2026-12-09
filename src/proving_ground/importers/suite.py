"""Suite verification, (de)serialisation and the agent-visible projection.

Authenticity is NOT provided here. Hashes are unkeyed, so anyone can edit a suite and recompute
them; `verify_suite` checks that a suite is well-formed *and* self-consistent. The store must
compare `suite_hash` with the hash it registered from a trusted import before trusting a suite.
"""

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from proving_ground.contracts import fingerprint
from proving_ground.importers._common import (
    ImportError_,
    ReadLimits,
    parse_json,
    read_bounded,
)
from proving_ground.importers._validate import validate_suite_structure


def verify_suite(suite: Mapping[str, Any]) -> None:
    """Raise ImportError_ (never another exception type) unless the suite is structurally valid
    under the pg-suite/1 contract AND both hashes recompute.

    Structure is validated first and independently of the hashes, so a suite whose hashes were
    recomputed after tampering is still rejected if it is malformed or violates the contract.
    A passing suite is internally consistent; it is not proof of who produced it.
    """
    try:
        validate_suite_structure(suite)
        body = {k: v for k, v in suite.items() if k not in ("tasks_hash", "suite_hash")}
        if suite["tasks_hash"] != fingerprint(body["tasks"]) or suite["suite_hash"] != fingerprint(
            body
        ):
            raise ImportError_("suite hash mismatch: content was modified after import")
    except ImportError_:
        raise
    except (KeyError, TypeError, ValueError, AttributeError, RecursionError, OverflowError) as exc:
        raise ImportError_(f"malformed suite: {type(exc).__name__}: {exc}") from exc


def dump_suite(suite: Mapping[str, Any]) -> str:
    verify_suite(suite)
    return json.dumps(suite, indent=2, sort_keys=True, allow_nan=False) + "\n"


def load_suite(source: Path | bytes, limits: ReadLimits | None = None) -> dict[str, Any]:
    """Load an exported suite (bounded, duplicate-key safe) and verify structure and hashes.

    Compare the returned `suite_hash` with the trusted registered value before use."""
    suite = parse_json(read_bounded(source, limits or ReadLimits()))
    if not isinstance(suite, dict):
        raise ImportError_("suite must be a JSON object")
    verify_suite(suite)
    return suite


def agent_view(task: Mapping[str, Any]) -> dict[str, Any]:
    """The only task fields an agent may see: never gold patches, tests, scorer or hints."""
    return {k: task[k] for k in ("task_id", "repo", "base_commit", "issue_text")}
