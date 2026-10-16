"""Configuration — loads and validates bundles.

Pydantic-based schema validation + versioning so upgrades don't silently break
existing bundles. See DESIGN.md §11.
"""

from .loader import describe_agent, load_bundle, load_config
from .preflight import PreflightReport, ProbeResult, run_preflight

__all__ = [
    "describe_agent",
    "load_bundle",
    "load_config",
    "PreflightReport",
    "ProbeResult",
    "run_preflight",
]
