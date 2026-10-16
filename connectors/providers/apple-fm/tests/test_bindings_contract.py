"""`_bindings.py`'s ctypes declarations against the real built library's
symbols -- `dlopen`+`dlsym` only, nothing called (maintainer ruling: Apple
Foundation Models runs only on the paired iPhone, never the Mac). Skips
via `conftest.py`'s `built_library` fixture when no macOS build exists yet.
"""

from __future__ import annotations

from loom_apple_fm._bindings import BOUND_SYMBOLS


def test_every_bound_symbol_resolves(built_library):
    missing = [name for name in BOUND_SYMBOLS if not hasattr(built_library.raw, name)]
    assert not missing, f"symbol(s) not found in the built library: {missing}"


def test_bound_symbols_keep_declared_types(built_library):
    # `_bind()` (run by `FoundationModelsLibrary.__init__`, which the
    # `built_library` fixture already exercised) sets these on the ctypes
    # function object; re-reading them here pins that `load()` doesn't
    # silently skip a symbol if `_bind()` is ever refactored to swallow a
    # missing one instead of raising.
    create = built_library.raw.FMSystemLanguageModelCreate
    assert len(create.argtypes) == 2

    is_available = built_library.raw.FMSystemLanguageModelIsAvailable
    assert len(is_available.argtypes) == 2

    respond = built_library.raw.FMLanguageModelSessionRespond
    assert len(respond.argtypes) == 5

    respond_with_schema = built_library.raw.FMLanguageModelSessionRespondWithSchema
    assert len(respond_with_schema.argtypes) == 6

    add_reference = built_library.raw.FMGenerationSchemaAddReferenceSchema
    assert len(add_reference.argtypes) == 2
