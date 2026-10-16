"""Pluggable memory policies (write + read halves).

tiered (default) | rolling_window | summary_buffer | retrieval | entity.
A bundle selects and parameterizes one. See DESIGN.md §7.

`context.assemble` is the read-half assembler for `tiered`/`rolling_window`;
the other three are refused at load until built.
"""

from .context import assemble

__all__ = ["assemble"]
