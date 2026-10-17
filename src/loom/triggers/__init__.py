"""Triggers — poll / push / stream.

Scheduler (poll), the shared add-observations write (push, `core/intake.py`), and
listener supervisor (stream). Declared per adapter in bundle config; the
orchestrator follows. See DESIGN.md §3.
"""
