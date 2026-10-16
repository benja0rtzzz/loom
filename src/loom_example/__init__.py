"""loom_example — the reference bundle's own capability handlers.

Reference domain package for ``tests/bundles/bundle.reference.yaml``. Lives
outside ``src/loom/`` by design: the core stays domain-neutral (CLAUDE.md), so
a bundle-specific handler is packaged here, not under ``loom.*``. ``actions.py``
holds the ``Capability`` handlers the bundle's ``handler:
"loom_example.actions:..."`` strings resolve
(``loom/safety/registry.py::_resolve_handler``).
"""

from __future__ import annotations
