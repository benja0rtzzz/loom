"""The smallest bundle a transport can be built for, and a typed capability
that makes its emission schema map onto a native one (`maps_cleanly`). With
no capability the schema does not map, so setup falls back without touching
the native library: what a test that is not about the schema wants.
"""

from __future__ import annotations

from loom.contracts import (
    HOST_PROVIDER,
    BehaviorSpec,
    Bundle,
    Capability,
    InferenceConfig,
    Locality,
    ObjectiveSpec,
)
from loom.contracts.action import ApprovalMode, RiskTier
from loom.contracts.bundle import OutputField, OutputFieldType, OutputSchema


def typed_capability(method: str, field: str) -> Capability:
    return Capability(
        method=method,
        risk=RiskTier.mutating,
        approval=ApprovalMode.human,
        params_schema={
            "type": "object",
            "properties": {field: {"type": "string"}},
            "required": [field],
            "additionalProperties": False,
        },
    )


def minimal_bundle(*capabilities: Capability) -> Bundle:
    return Bundle(
        name="oka",
        schema_version="v1",
        goal=ObjectiveSpec(objectives={"noop": "1 == 1"}),
        behavior=BehaviorSpec(directive="a test agent"),
        inference=InferenceConfig(provider=HOST_PROVIDER, location=Locality.local),
        capabilities=list(capabilities),
        output_schema=OutputSchema(
            fields={
                "next_action": OutputField(type=OutputFieldType.string, description="the next step")
            }
        ),
    )
