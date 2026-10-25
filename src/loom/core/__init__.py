"""Core harness — the reasoning seam.

Thin orchestration: move data, the model thinks. Holds the reasoning loop
(`loop.run_cycle`), the command entry point a host or the API calls to run it
now or to hand it records (`commands.Commands`), the check an extracted value must pass
(`value_check`), the terminal-objective lifecycle
(`lifecycle`), a parent's children, each an agent of its own (`children.Supervisor`,
`runner.Runner`, `compose`), and the context assembler. See DESIGN.md §5, §10.
"""

from ..adapters.gate import RefusalReason
from ..contracts import SetAsideReason
from .children import Supervision, Supervisor
from .commands import (
    Commands, CommandsUnavailable, CycleCommandResult, CycleOutcome, CycleRunning, ErrorKind, LazyCommands,
    ModelUsage, error_kind_of,
)
from .intake import AddRefused, ObservationsResult, RecordOutcome
from .loop import CycleResult, run_cycle
from .value_check import FoundNumber, ValueCheck, check_extracted_value, numbers_in, parse_number

__all__ = [
    "AddRefused", "Commands", "CommandsUnavailable", "CycleCommandResult", "CycleOutcome", "CycleResult",
    "CycleRunning", "ErrorKind", "FoundNumber", "LazyCommands", "ModelUsage", "ObservationsResult",
    "RecordOutcome", "RefusalReason", "SetAsideReason", "Supervision", "Supervisor", "ValueCheck",
    "check_extracted_value", "error_kind_of", "numbers_in", "parse_number", "run_cycle",
]
