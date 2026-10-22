"""The one check of a proposal's ``params`` against a capability (its ``params_schema``).

Two callers must agree on it: :func:`loom.inference.structured.parse_emission`
(a failure is re-asked with the error) and
:meth:`loom.safety.registry.Registry.validate` (the gate's own re-check, which
never trusts the retry). Same draft, same message text -- what the model is
told is what the gate would have refused with.

Lives here because ``structured`` imports ``contracts/`` only and must stay a
leaf of the model seam (importing ``safety`` would pull storage and the gate
into it), while ``safety`` importing one pure function from ``inference`` is a
one-way edge: nothing under ``inference/`` imports ``safety/``.
"""

from __future__ import annotations

from typing import Any, Mapping

import jsonschema

from ..contracts.bundle import Capability

__all__ = ["capability_params_errors", "declares_param", "params_errors"]


def params_errors(schema: Mapping[str, Any], params: Mapping[str, Any]) -> list[str]:
    """Every way ``params`` fails ``schema``, in path order; ``[]`` when it validates.

    Each is ``params[.path]: <jsonschema's own message>`` -- e.g. ``params.alert_file:
    '~/.loom/demo-budget-alert' was expected`` -- so the model is told which param
    and what the schema wanted, not just that the proposal failed."""
    validator = jsonschema.Draft202012Validator(schema)
    return [
        f"params{'.' + '.'.join(str(p) for p in e.path) if e.path else ''}: {e.message}"
        for e in sorted(validator.iter_errors(params), key=lambda e: list(e.path))
    ]


def declares_param(schema: Mapping[str, Any], name: str) -> bool:
    """Whether ``schema`` makes ``name`` one of the model's own params (a property, or required)."""
    properties = schema.get("properties")
    return (isinstance(properties, Mapping) and name in properties) or name in schema.get("required", ())


def capability_params_errors(capability: Capability, params: Mapping[str, Any]) -> list[str]:
    """:func:`params_errors` against ``capability``'s schema, plus the rules a schema
    cannot state: Loom-owned keywords are passed by Loom, so a proposal naming one is refused
    even when the schema leaves its properties open (ADR 0008 §1). They are a ``workspace: true``
    capability's ``workspace`` and a ``parent`` the schema does not declare (a handler that takes
    ``parent`` is passed the parent its child reports to, ``core.children.ParentedRegistry``).
    The gate and the retry both call this, never ``params_errors`` alone."""
    errors = params_errors(capability.params_schema, params)
    if capability.workspace and "workspace" in params:
        errors.append(
            "params.workspace: this capability's workspace is supplied by Loom, never proposed"
        )
    if "parent" in params and not declares_param(capability.params_schema, "parent"):
        errors.append(
            "params.parent: the parent this agent reports to is supplied by Loom, never proposed"
        )
    return errors
