"""Adapters — the input seam.

The generic normalize gate (``gate.py``, ADR 0001), the Singer transport
launcher + message reader (``singer.py`` — ``SingerAdapter``,
``iter_singer_records``) and the filesystem-poll connector (``filesystem.py``
— the first concrete ``Adapter``) live here. Purpose-built taps are
separate packages under ``taps/`` — subprocesses speaking JSON over stdio,
never imported by ``src/loom``. See DESIGN.md §3.
"""

from .filesystem import FilesystemPollAdapter
from .gate import GateRejection, NormalizeGate, RefusalReason
from .singer import SingerAdapter, iter_singer_records

__all__ = [
    "FilesystemPollAdapter",
    "GateRejection",
    "RefusalReason",
    "NormalizeGate",
    "SingerAdapter",
    "iter_singer_records",
]
