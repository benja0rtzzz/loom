"""Structured output — "the model proposes, code disposes" at the inference seam.

One entry point, :func:`request_emission`: ask the model for the per-cycle
``{proposals, output}`` object, validate it **mandatorily** against the
bundle's ``output_schema`` (plus ``ActionProposal`` for each proposal), and
re-ask with the validation errors up to ``output_schema.max_retries``. On
exhaustion :class:`EmissionInvalid` is raised so the caller (the core loop)
can park the cycle ``errored`` — never coerce.

Only ``prompt_fallback`` is implemented here; ``grammar``/``native`` are retry
*reducers*, not validation replacements (DESIGN.md §5).

Scope note: a proposal is checked for shape, a declared method and its ``params``
(the gate's own :func:`.params.capability_params_errors`, so a misquoted param
is re-asked); policy and approval/execution stay the safety pipeline's.
"""

from __future__ import annotations

import json
import re
from typing import Any, Sequence

import jsonschema

from ..contracts.action import ActionProposal
from ..contracts.bundle import Capability, Choices, OutputSchema, StructuredOutputMode
from .params import capability_params_errors
from .schema import emission_json_schema, output_json_schema, turn_output_json_schema
from .transport import ChatTransport
from .types import Completion, InferenceError, Message, Role, SessionRef

from pydantic import BaseModel, Field, ValidationError


class CycleEmission(BaseModel):
    """The validated per-cycle object. ``proposals`` head to the safety
    pipeline; ``output`` conforms to the bundle's ``output_schema``, or for a chat turn to its
    own contract (``reply``)."""

    proposals: list[ActionProposal] = Field(default_factory=list)
    output: dict[str, Any]


class EmissionInvalid(InferenceError):
    """Every attempt failed validation. Carries the last attempt's errors so the
    core loop can ledger them when it parks the cycle ``errored``."""

    def __init__(self, errors: list[str], attempts: int) -> None:
        super().__init__(
            f"emission still invalid after {attempts} attempt(s): " + "; ".join(errors)
        )
        self.errors = errors
        self.attempts = attempts


class UnsupportedStructuredOutputMode(InferenceError):
    """Requested mode has no implementation at this seam yet."""


_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL)


def _extract_json(text: str) -> Any:
    """Best-effort location of the JSON object in a model reply: bare JSON,
    then a fenced block, then the outermost ``{...}`` span. Extraction is
    tolerant; *validation* is not — a model's reply is the boundary (CLAUDE.md
    "tolerate at the boundary, assert in the interior"); the validated
    ``CycleEmission`` this feeds is the interior."""
    for candidate in (text, *(m.strip() for m in _FENCE_RE.findall(text))):
        try:
            return json.loads(candidate)
        except ValueError:
            continue
    start, end = text.find("{"), text.rfind("}")
    if 0 <= start < end:
        try:
            return json.loads(text[start : end + 1])
        except ValueError:
            pass
    raise ValueError("no parseable JSON object found in the reply")


_TURN_FRAMING = (
    "You are answering a person in a conversation. Put your answer in `output.reply`, in plain words "
    "to the customer. Any action you want taken goes in `proposals`, never in the reply. "
)


def format_instruction(
    output_schema: OutputSchema,
    capabilities: Sequence[Capability] = (),
    *,
    turn: bool = False,
    choices: Choices | None = None,
) -> str:
    """The prompt_fallback contract, handed to the model as a system message.
    ``capabilities`` threads to :func:`emission_json_schema`'s own per-capability
    projection (method and typed params) — empty (the default) is byte-identical
    to today. ``turn`` (chosen by the caller, govlog 710) gives a chat turn's contract: ``reply``
    plus ``proposals``, framed as answering a person. ``choices`` is the bundle's declared options,
    shown to a turn with each id and its label."""
    return (
        (_TURN_FRAMING if turn else "")
        + "Respond with a single JSON object and nothing else — no prose outside it. "
        "It must validate against this JSON Schema (`proposals` may be an empty list; "
        "`output` must not contain undeclared keys):\n"
        + json.dumps(
            emission_json_schema(output_schema, capabilities, turn=turn, choices=choices), indent=2
        )
    )


def _choice_errors(value: Any, block: Choices | None) -> list[str]:
    """What is wrong with a turn's ``output.choices``, in the words the model is re-asked with. The
    schema dict only describes the list to the model: refusing it is this check's job (ADR 0007 §1)."""
    if block is None:
        return ["output.choices: this bundle declares no `choices`, so a turn offers none"]
    if not isinstance(value, list):
        return ["output.choices must be a list of option ids (use [] for none)"]
    declared = [o.id for o in block.options]
    errors = [
        f"output.choices[{i}]: {item!r} is not a declared choice (allowed: {declared})"
        for i, item in enumerate(value)
        if item not in declared
    ]
    repeated = sorted({x for x in value if isinstance(x, str) and value.count(x) > 1})
    if repeated:
        errors.append(f"output.choices repeats {repeated}")
    if len(value) > block.max_per_turn:
        errors.append(
            f"output.choices has {len(value)} ids; at most {block.max_per_turn} per turn"
        )
    return errors


def parse_emission(
    text: str,
    output_schema: OutputSchema,
    capabilities: Sequence[Capability] = (),
    *,
    turn: bool = False,
    choices: Choices | None = None,
) -> CycleEmission:
    """Parse + mandatorily validate one reply. Raises ``ValueError`` whose
    message enumerates every failure (it is fed back to the model verbatim).

    ``capabilities``, when non-empty, additionally enforces
    ``proposals[].method`` against the declared method set, in this
    function's own error list — the schema dict handed to the model
    (:func:`emission_json_schema`) constrains the *format instruction* only;
    a well-formed-but-undeclared method must fail HERE to ever retry (a
    schema-dict-only enum is decoration, not rejection). The
    same goes for ``proposals[].params`` against the method's ``params_schema``:
    each error names the proposal, the param and the schema's own
    message, so the re-ask can correct the one value it got wrong.

    On a turn, ``output.choices`` is checked against the bundle's declared ``choices`` (``None`` when it
    declares none): an undeclared id, a repeat, more than ``max_per_turn``, a value that is not a list,
    or the key itself on a bundle with no block is refused here, in the same error list."""
    data = _extract_json(text)
    if not isinstance(data, dict):
        raise ValueError("top level must be a JSON object with 'proposals' and 'output'")

    errors: list[str] = []
    unknown = sorted(set(data) - {"proposals", "output"})
    if unknown:
        errors.append(f"unknown top-level key(s): {unknown}")

    declared = {c.method: c for c in capabilities}
    raw_proposals = data.get("proposals", [])
    proposals: list[ActionProposal] = []
    if not isinstance(raw_proposals, list):
        errors.append("'proposals' must be a list (use [] for none)")
    else:
        for i, item in enumerate(raw_proposals):
            try:
                proposal = ActionProposal.model_validate(item)
            except ValidationError as exc:
                errors.extend(
                    f"proposals[{i}].{'.'.join(str(p) for p in e['loc']) or '<root>'}: {e['msg']}"
                    for e in exc.errors()
                )
                continue
            if declared:
                if proposal.method not in declared:
                    errors.append(
                        f"proposals[{i}].method: {proposal.method!r} is not a declared "
                        f"capability (allowed: {sorted(declared)})"
                    )
                    continue
                bad_params = capability_params_errors(declared[proposal.method], proposal.params)
                if bad_params:
                    errors.extend(
                        f"proposals[{i}].{e} (method {proposal.method!r})" for e in bad_params
                    )
                    continue
            proposals.append(proposal)

    output = data.get("output")
    if not isinstance(output, dict):
        errors.append("'output' must be a JSON object")
    else:
        body = {k: v for k, v in output.items() if k != "choices"} if turn else output
        validator = jsonschema.Draft202012Validator(
            turn_output_json_schema() if turn else output_json_schema(output_schema),
            format_checker=jsonschema.FormatChecker()
        )
        errors.extend(
            f"output{'.' + '.'.join(str(p) for p in e.path) if e.path else ''}: {e.message}"
            for e in sorted(validator.iter_errors(body), key=lambda e: list(e.path))
        )
        if turn and "choices" in output:
            errors.extend(_choice_errors(output["choices"], choices))

    if errors:
        raise ValueError("; ".join(errors))
    assert isinstance(output, dict)
    return CycleEmission(proposals=proposals, output=output)


class EmissionResult(BaseModel):
    """A validated emission plus the raw signal behind it — every attempt's
    :class:`Completion` is kept so the caller can persist sufficient statistics
    (usage, raw payloads, retry count), not just the survivor."""

    emission: CycleEmission
    attempts: int
    completions: list[Completion]


async def request_emission(
    transport: ChatTransport,
    messages: Sequence[Message],
    output_schema: OutputSchema,
    *,
    capabilities: Sequence[Capability] = (),
    mode: StructuredOutputMode = StructuredOutputMode.prompt_fallback,
    temperature: float | None = None,
    max_tokens: int | None = None,
    session: SessionRef | None = None,
    turn: bool = False,
    checked: Sequence[Capability] | None = None,
    choices: Choices | None = None,
) -> EmissionResult:
    """Ask, validate, retry-with-errors; return only a validated emission.

    ``messages`` is the caller-built cycle context; the format instruction is
    prepended as an additional system message. On a validation failure the
    invalid reply and a correction request are appended and the model re-asked,
    up to ``output_schema.max_retries`` re-asks; then :class:`EmissionInvalid`.

    With a ``session`` every attempt is a call in it (`inference.session: keep`, the
    transport must ``keeps_sessions``): a re-ask resumes the session the failed reply came
    from and sends only the system turns and the correction, the session holding the rest.
    No ``session`` is the stateless loop above, byte for byte.

    ``capabilities`` threads to both :func:`format_instruction` (the per-capability
    method and params the model sees) and :func:`parse_emission` (the enforcement that
    actually rejects a well-formed-but-undeclared method, or params its
    ``params_schema`` refuses, back into this same retry loop) — empty (the
    default) is byte-identical to today. ``turn`` is the caller's choice of a chat turn's contract
    (``reply``, not the bundle's output fields) for the instruction and the validation alike.
    ``checked`` are the capabilities the proposals are validated against when they differ from those shown
    (a turn shows the model schemas without the parameters Loom fills in itself). ``choices`` is the
    bundle's declared options for a turn, shown in the instruction and enforced on the reply.
    """
    if mode is not StructuredOutputMode.prompt_fallback:
        raise UnsupportedStructuredOutputMode(
            f"structured-output mode {mode.value!r} is not implemented yet; "
            "'prompt_fallback' is the universal path (validation is mandatory in every mode)"
        )

    conversation = [
        Message(
            role=Role.system,
            content=format_instruction(output_schema, capabilities, turn=turn, choices=choices),
        ),
        *messages,
    ]
    completions: list[Completion] = []
    errors: list[str] = []
    for attempt in range(1 + output_schema.max_retries):
        if session is None:
            completion = await transport.complete(
                conversation, temperature=temperature, max_tokens=max_tokens
            )
        else:
            completion = await transport.complete(
                conversation, temperature=temperature, max_tokens=max_tokens, session=session
            )
        completions.append(completion)
        try:
            emission = parse_emission(
                completion.text, output_schema, capabilities if checked is None else checked,
                turn=turn, choices=choices,
            )
        except ValueError as exc:
            errors = [str(exc)]
            correction = Message(
                role=Role.user,
                content=(
                    "That response failed validation:\n"
                    f"{exc}\n"
                    "Reply again with a single corrected JSON object only."
                ),
            )
            if session is not None and completion.session is not None:
                # The session holds the exchange so far; a transport that named none cannot be resumed.
                session = SessionRef(id=completion.session)
                conversation = [*(m for m in conversation if m.role is Role.system), correction]
            else:
                session = None
                conversation = [
                    *conversation, Message(role=Role.assistant, content=completion.text), correction
                ]
            continue
        return EmissionResult(emission=emission, attempts=attempt + 1, completions=completions)

    raise EmissionInvalid(errors, attempts=len(completions))
