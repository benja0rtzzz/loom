"""Triggers — poll / push / stream.

Scheduler (poll), shared webhook receiver (push), and listener supervisor
(stream). Declared per adapter in bundle config; the orchestrator follows.
See DESIGN.md §3.
"""
