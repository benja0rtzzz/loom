"""loom_finance — the finance demo bundle's own capability handlers.

Demo domain package for ``tests/bundles/bundle.finance.yaml``. Lives outside
``src/loom/`` by design: the core stays domain-neutral (CLAUDE.md), so a
bundle-specific handler is packaged here, not under ``loom.*`` — mirrors
``src/loom_example`` (the reference bundle's own package). ``actions.py``
holds the ``Capability`` handler the bundle's ``handler:
"loom_finance.actions:write_alert"`` string resolves
(``loom/safety/registry.py::_resolve_handler``).
"""

from __future__ import annotations
