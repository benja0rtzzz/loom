"""Capability registry — DESIGN.md §6 stages 1-2 (structural + semantic
validation).

The only path from a proposed method name to code: the model emits
`ActionProposal.method` (`contracts/action.py`) as a bare string; this module
resolves it to a registered handler and validates `params` against
`params_schema` with `inference.params.capability_params_errors` -- the same check the
emission's re-ask loop runs, so the gate never refuses what the
model was told was fine. `Registry` is built once per validated `Bundle` and
queried per proposal, never rebuilt per dispatch.

Out of scope: policy (`Capability.risk`/`approval`/`condition`, `safety/gate.py`)
and execution (`safety/executor.py`). This module never reads `condition`.
"""

from __future__ import annotations

import importlib
import inspect
from typing import Any, Callable, Mapping

from ..contracts.action import ActionProposal, ValidationResult
from ..contracts.bundle import Bundle, Capability
from ..delegated.context import push_adapter_for
from ..delegated.ir import refuse_engine_divergence
from ..errors import LoomError
from ..inference.params import capability_params_errors


class CapabilityRegistrationError(LoomError):
    """A capability's `handler` failed to resolve to a callable at registry
    build time. A config bug caught at startup, never at dispatch."""


def _resolve_handler(method: str, handler: str) -> Callable[..., Any]:
    """`'pkg.module:func'` -> the bound callable (dotted attribute path allowed
    after the colon, e.g. `'pkg.module:Class.method'`). Raises
    `CapabilityRegistrationError` on any malformed spec, import failure, missing
    attribute, or a resolved target that isn't callable."""
    if handler.count(":") != 1:
        raise CapabilityRegistrationError(
            f"capability {method!r} handler {handler!r} must be 'pkg.module:func' "
            "(exactly one ':')"
        )
    module_name, _, attr_path = handler.partition(":")
    if not module_name or not attr_path:
        raise CapabilityRegistrationError(
            f"capability {method!r} handler {handler!r} must be 'pkg.module:func' "
            "(module and attribute both required)"
        )
    try:
        obj: Any = importlib.import_module(module_name)
    except ImportError as e:
        raise CapabilityRegistrationError(
            f"capability {method!r} handler {handler!r}: module {module_name!r} "
            f"could not be imported: {e}"
        ) from e
    for attr in attr_path.split("."):
        try:
            obj = getattr(obj, attr)
        except AttributeError as e:
            raise CapabilityRegistrationError(
                f"capability {method!r} handler {handler!r}: {attr_path!r} not "
                f"found on module {module_name!r}"
            ) from e
    if not callable(obj):
        raise CapabilityRegistrationError(
            f"capability {method!r} handler {handler!r} resolved to a "
            f"non-callable ({type(obj).__name__})"
        )
    return obj


def _check_workspace_signature(
    method: str,
    handler: str,
    fn: Callable[..., Any],
    *,
    declared: bool,
    params_schema: Mapping[str, Any],
) -> None:
    """Hold the handler's signature to the capability's `workspace` flag, from one
    inspection. The executor calls a `workspace: true` capability's handler as
    `fn(**params, workspace=<Path>)` (`safety/executor.py`) and any other as
    `fn(**params)`, so a mismatch either way is a `TypeError` after a human approved the
    proposal, recorded as `handler_error`. Refused here, at build, as `_resolve_handler`
    refuses a dangling handler (ADR 0008 §1):

    - `workspace: true`: the handler must accept `workspace` by keyword -- a parameter of
      that name that is not positional-only, or `**kwargs`. A handler whose signature
      cannot be inspected is refused too: it cannot be shown to accept it.
    - otherwise: the handler must not *require* `workspace` (keyword-capable, no default)
      unless the model is made to supply it -- `workspace` in `params_schema.required`,
      which `Registry.validate` enforces before any call. An optional `workspace`,
      `**kwargs` and an uninspectable handler are allowed: Loom adds nothing to them.
      `workspace` in `properties` alone does not guarantee it (the model may omit it),
      and `workspace: true` is no fix there: the contract refuses a `workspace` param
      under it (`Capability._workspace_is_loom_supplied`).
    """
    try:
        parameters = inspect.signature(fn).parameters
    except (TypeError, ValueError) as e:
        if declared:
            raise CapabilityRegistrationError(
                f"capability {method!r} handler {handler!r}: `workspace: true` needs the "
                f"handler's signature to accept `workspace=`, but it cannot be inspected: {e}"
            ) from e
        return
    named = parameters.get("workspace")
    if declared:
        takes_it = named is not None and named.kind is not inspect.Parameter.POSITIONAL_ONLY
        takes_any = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in parameters.values())
        if not (takes_it or takes_any):
            raise CapabilityRegistrationError(
                f"capability {method!r} handler {handler!r}: `workspace: true` makes Loom call "
                "the handler with `workspace=<Path>`, but its signature takes no keyword "
                "`workspace` (add `workspace` or `**kwargs`)"
            )
        return
    requires_it = (
        named is not None
        and named.default is inspect.Parameter.empty
        and named.kind
        in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
    )
    if not requires_it or "workspace" in params_schema.get("required", ()):
        return
    properties = params_schema.get("properties")
    if isinstance(properties, Mapping) and "workspace" in properties:
        raise CapabilityRegistrationError(
            f"capability {method!r} handler {handler!r}: its signature requires `workspace` "
            "(no default) and params_schema declares a `workspace` param the model may omit, "
            "so the approved call could fail with a TypeError (add `workspace` to "
            "params_schema `required`, or give the handler's `workspace` a default)"
        )
    raise CapabilityRegistrationError(
        f"capability {method!r} handler {handler!r}: its signature requires `workspace` "
        "(no default), but the capability does not declare `workspace: true`, so Loom "
        "would never pass it and the approved call would fail with a TypeError "
        "(declare `workspace: true` on the capability)"
    )


def _check_secret_signature(
    method: str, handler: str, fn: Callable[..., Any], *, params_schema: Mapping[str, Any]
) -> None:
    """A `secret_ref` capability's handler is called with `secret=<material>`
    (`safety/executor.py`): refused here, at build, when its signature takes no keyword
    `secret` (a parameter of that name that is not positional-only, or `**kwargs`) or
    when the model could supply a `secret` param of its own."""
    properties = params_schema.get("properties")
    if "secret" in params_schema.get("required", ()) or (
        isinstance(properties, Mapping) and "secret" in properties
    ):
        raise CapabilityRegistrationError(
            f"capability {method!r}: `secret_ref` makes `secret` Loom's keyword, so "
            "params_schema must not declare a `secret` param"
        )
    try:
        parameters = inspect.signature(fn).parameters
    except (TypeError, ValueError) as e:
        raise CapabilityRegistrationError(
            f"capability {method!r} handler {handler!r}: `secret_ref` needs the handler's "
            f"signature to accept `secret=`, but it cannot be inspected: {e}"
        ) from e
    named = parameters.get("secret")
    takes_it = named is not None and named.kind is not inspect.Parameter.POSITIONAL_ONLY
    takes_any = any(p.kind is inspect.Parameter.VAR_KEYWORD for p in parameters.values())
    if not (takes_it or takes_any):
        raise CapabilityRegistrationError(
            f"capability {method!r} handler {handler!r}: `secret_ref` makes Loom call the "
            "handler with `secret=<material>`, but its signature takes no keyword `secret` "
            "(add `secret` or `**kwargs`)"
        )


class Registry:
    """The per-bundle capability surface. Build once (`Registry(bundle)`), then
    call `.validate(proposal)` per `ActionProposal`; `.capability(method)` and
    `.handler(method)` are the read accessors the gate/executor need downstream."""

    def __init__(self, bundle: Bundle) -> None:
        self._capabilities: dict[str, Capability] = {c.method: c for c in bundle.capabilities}
        delegating = sorted(m for m, c in self._capabilities.items() if c.tools is not None)
        if delegating and push_adapter_for(bundle) is None:
            # A delegated run's observations are handed to this adapter, keyed so a resend lands once (ADR 0016).
            raise CapabilityRegistrationError(
                f"capabilities {delegating} delegate to a runtime, but bundle {bundle.name!r} has no "
                "`trigger: push` adapter whose `normalize.identity` is natural_key on `$.key`, "
                "so their observations would have nowhere to go"
            )
        for method, cap in self._capabilities.items():
            for rules in (cap.tools or {}).values():
                for rule in rules:
                    try:
                        refuse_engine_divergence(rule)
                    except ValueError as exc:
                        raise CapabilityRegistrationError(f"capability {method!r}: {exc}") from exc
        self._handlers: dict[str, Callable[..., Any]] = {}
        for method, cap in self._capabilities.items():
            if cap.handler is not None:
                self._handlers[method] = _resolve_handler(method, cap.handler)
                _check_workspace_signature(
                    method,
                    cap.handler,
                    self._handlers[method],
                    declared=cap.workspace,
                    params_schema=cap.params_schema,
                )
                if cap.secret_ref is not None:
                    _check_secret_signature(
                        method, cap.handler, self._handlers[method], params_schema=cap.params_schema
                    )

    @property
    def workspace_methods(self) -> frozenset[str]:
        """The methods declared `workspace: true`: what the executor must be able to
        resolve a folder for (it refuses to be built without a way to)."""
        return frozenset(m for m, c in self._capabilities.items() if c.workspace)

    @property
    def secret_methods(self) -> frozenset[str]:
        """The methods with a `secret_ref`: what the executor must be able to resolve."""
        return frozenset(m for m, c in self._capabilities.items() if c.secret_ref is not None)

    def capability(self, method: str) -> Capability | None:
        """The declared `Capability`, or `None` if `method` isn't registered."""
        return self._capabilities.get(method)

    def handler(self, method: str) -> Callable[..., Any] | None:
        """The resolved callable, or `None` if `method` isn't registered or has
        no `handler` bound."""
        return self._handlers.get(method)

    def validate(self, proposal: ActionProposal) -> ValidationResult:
        """Structural (`method` registered) + semantic (`handler` resolvable,
        `params` typecheck against `params_schema`) validation. Never touches
        `Capability.condition` — policy is the gate's job, downstream of this."""
        cap = self._capabilities.get(proposal.method)
        if cap is None:
            return ValidationResult(
                ok=False,
                errors=[
                    f"unknown capability method {proposal.method!r} "
                    f"(registered: {sorted(self._capabilities)})"
                ],
            )
        if cap.handler is None:
            return ValidationResult(
                ok=False,
                errors=[
                    f"capability {proposal.method!r} has no handler bound (v1 has "
                    "no built-in registry) and cannot be invoked"
                ],
            )
        errors = capability_params_errors(cap, proposal.params)
        return ValidationResult(ok=not errors, errors=errors)
