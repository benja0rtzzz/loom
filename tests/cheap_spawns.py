"""A fixture for the files that start many processes: a program named in full is spawned, not forked.

A process started by `fork` costs this suite's parent two or three milliseconds of CPU (it copies a heap of hundreds of
megabytes) where `posix_spawn` costs a tenth of one, and `subprocess` takes `posix_spawn` for a program named in full, run where
the parent is, when it need not close the descriptors the parent holds (`close_fds=False`: Python opens its own as not
inherited, so none passes on). A file takes this by importing it (`# noqa: F401`), as `parse_cache` is taken; its tests start
their programs as before, and a call that sets `close_fds` or `pass_fds` itself still forks. Not a test module: pytest collects
nothing here.
"""

from __future__ import annotations

import subprocess

import pytest


@pytest.fixture(autouse=True, scope="module")
def spawn_without_fork():
    real = subprocess.Popen.__init__

    def init(self, *args, **kwargs):
        if len(args) < 8 and not kwargs.get("pass_fds"):  # (`close_fds` is the eighth positional parameter)
            kwargs.setdefault("close_fds", False)
        real(self, *args, **kwargs)

    patch = pytest.MonkeyPatch()
    patch.setattr(subprocess.Popen, "__init__", init)
    yield
    patch.undo()
