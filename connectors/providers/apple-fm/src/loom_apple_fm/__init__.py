"""`loom-apple-fm` -- in-app `ChatTransport` over Apple Foundation Models'
C ABI. See `transport.py` for the contract and
`README.md` for the device-only constraint this package carries.
"""

from __future__ import annotations

from ._bindings import Guardrails, UnavailableReason, UseCase
from .transport import (
    AppleFoundationModelsTransport,
    ContextWindowExceededError,
    GuardrailViolationError,
    ModelUnavailableError,
    RefusalError,
    RequestTimeoutError,
)

__all__ = [
    "AppleFoundationModelsTransport",
    "ContextWindowExceededError",
    "GuardrailViolationError",
    "Guardrails",
    "ModelUnavailableError",
    "RefusalError",
    "RequestTimeoutError",
    "UnavailableReason",
    "UseCase",
]
