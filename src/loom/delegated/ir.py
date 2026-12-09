"""Compile a bundle's coding capability into the policy IR (goal #17).

Loom compiles the policy and stays the reference: the IR is what a delegated runtime
enforces, stamped with the bundle's revision and the hash of its canonical JSON, so a
stale IR can be told from the bundle it came from. A tool rule only tightens: a child's
rules are the parent's plus its own, never fewer (`tighten_only`).

The children block is `translate_children`'s output, which refuses a child field the
runtime cannot honor.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from typing import Any

from ..contracts.bundle import Bundle, ToolRule

IR_VERSION = 1


def canonical_bundle_json(bundle: Bundle) -> str:
    """The bundle as sorted, compact JSON: the text its `hash` is taken over."""
    return json.dumps(bundle.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))


def _tools(tools: Mapping[str, list[ToolRule]] | None) -> dict[str, list[dict[str, Any]]]:
    return {
        tool: [rule.model_dump(mode="json") for rule in rules]
        for tool, rules in (tools or {}).items()
    }


def _children(bundle: Bundle, method: str) -> dict[str, Any]:
    from .children import translate_children

    return translate_children(bundle, method=method)


def tighten_only(parent: Mapping[str, list[ToolRule]] | None, child: Mapping[str, list[ToolRule]] | None) -> None:
    """Refuse a child whose tool rules drop any of the parent's (goal #17: tighten-only).

    Raises `ValueError` naming the tool and how many parent rules the child dropped. A child
    may add rules; the child's effective rules are the parent's plus its own.
    """
    for tool, parent_rules in (parent or {}).items():
        child_rules = (child or {}).get(tool, [])
        dropped = [rule for rule in parent_rules if rule not in child_rules]
        if dropped:
            raise ValueError(
                f"child drops {len(dropped)} parent rule(s) on tool {tool!r}: a child's tool "
                "rules must contain the parent's"
            )


def compile_ir(bundle: Bundle, method: str, *, lease: dict[str, Any], loom: dict[str, Any]) -> dict[str, Any]:
    """The policy IR for the capability `method` of `bundle`.

    `lease` is `{"id", "epoch", "expires_at"}`, `loom` is `{"url", "adapter", "token_env"}`;
    both are the runtime's to hold and are copied as given.
    """
    capability = next((c for c in bundle.capabilities if c.method == method), None)
    if capability is None:
        raise ValueError(f"bundle {bundle.name!r} declares no capability {method!r}")
    canonical = canonical_bundle_json(bundle)
    return {
        "ir_version": IR_VERSION,
        "bundle": {
            "name": bundle.name,
            "revision": bundle.revision,
            "hash": "sha256:" + hashlib.sha256(canonical.encode()).hexdigest(),
        },
        "capability": {"method": capability.method, "approval": capability.approval.value},
        "tools": _tools(capability.tools),
        "children": _children(bundle, method),
        "budget": {
            "max_calls": bundle.limits.max_calls,
            "max_tokens": bundle.limits.max_tokens,
        },
        "lease": dict(lease),
        "loom": dict(loom),
        "inference": {"provider": bundle.inference.provider, "model": bundle.inference.model},
    }
