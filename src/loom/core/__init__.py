"""Core harness — the reasoning seam.

Thin orchestration: move data, the model thinks. Holds the reasoning loop
(`loop.run_cycle`), the runner/task abstraction (in-process now; process pool
/ distributed later), and the context assembler. See DESIGN.md §5, §10.
"""

from .loop import CycleResult, run_cycle

__all__ = ["CycleResult", "run_cycle"]
