"""loom-adapter-gmail — an in-app (``transport: host``) Gmail ``Adapter``.

See ``adapter.py`` for the implementation. A host constructs ``GmailAdapter``
and catches ``GmailKeyRefused`` (``errors.py``) to ask the user to reconnect;
``RefusalKind`` is the type of its ``kind``.
"""

from .adapter import GmailAdapter
from .errors import GmailKeyRefused, RefusalKind

__all__ = ["GmailAdapter", "GmailKeyRefused", "RefusalKind"]
