"""ctypes layer over the C ABI `native/build.sh` builds
(apple/python-apple-fm-sdk's `foundation-models-c`, pinned at
`9da5bfec00f3636c8852e1e98f44e0db01c5db8d`; header reproduced in intent, not
copied, at `Sources/FoundationModelsCBindings/include/FoundationModels.h`).

Declares only the subset `transport.py` actually calls -- the real header
has ~50 functions (tools, transcripts, attachments); none exercised here.
`FoundationModelsLibrary.load()` resolves two ways: `LOOM_APPLE_FM_LIBRARY_PATH`
(tests, dlopening the Mac build `native/build.sh macos` produces, never
calling a symbol -- maintainer ruling, Foundation Models runs only on the
paired iPhone), or by default the dynamic `FoundationModelsC.framework`
(`native/build.sh`'s restamped product, never Apple's own
`FoundationModels`) embedded and signed in the host's `Frameworks/`,
found via `_default_framework_path`. No static archive, no `CDLL(None)`.
"""

from __future__ import annotations

import ctypes
import os
from enum import IntEnum
from pathlib import Path

# --- Opaque reference types (all `const void *` in the C header) --------------

FMSystemLanguageModelRef = ctypes.c_void_p
FMLanguageModelSessionRef = ctypes.c_void_p
FMComposedPrompt = ctypes.c_void_p
FMGenerationSchemaRef = ctypes.c_void_p
FMGenerationSchemaPropertyRef = ctypes.c_void_p
FMGeneratedContentRef = ctypes.c_void_p
FMTaskRef = ctypes.c_void_p


class UnavailableReason(IntEnum):
    """`FMSystemLanguageModelUnavailableReason` -- the header's own enum."""

    APPLE_INTELLIGENCE_NOT_ENABLED = 0
    DEVICE_NOT_ELIGIBLE = 1
    MODEL_NOT_READY = 2
    UNKNOWN = 0xFF


class StatusCode(IntEnum):
    """Response/task callback `status`. Not in the public header (an `int`
    there) -- read from `FoundationModelsCBindings.swift`'s private
    `StatusCode` enum and `mapGenerationErrorToStatusCode`, which it says
    "match[es] Python GenerationErrorCode" (apple_fm_sdk's own wire
    contract), so this mirrors that, not an invented guess."""

    SUCCESS = 0
    EXCEEDED_CONTEXT_WINDOW_SIZE = 1
    ASSETS_UNAVAILABLE = 2
    GUARDRAIL_VIOLATION = 3
    UNSUPPORTED_GUIDE = 4
    UNSUPPORTED_LANGUAGE_OR_LOCALE = 5
    DECODING_FAILURE = 6
    RATE_LIMITED = 7
    CONCURRENT_REQUESTS = 8
    REFUSAL = 9
    INVALID_SCHEMA = 10
    INVALID_ARGUMENT = 11
    UNKNOWN_ERROR = 255


class UseCase(IntEnum):
    GENERAL = 0
    CONTENT_TAGGING = 1


class Guardrails(IntEnum):
    DEFAULT = 0
    PERMISSIVE_CONTENT_TRANSFORMATIONS = 1


# Callback signatures (`typedef void (*...)(...)` in the header). ctypes
# builds the trampoline, and a freed one crashes the native caller when it
# fires. A request abandoned on a timeout can fire at any later time, so
# `transport.py` defines each callback once at module level and never frees
# it, telling requests apart by the handle it passes as `userInfo`.
ResponseCallback = ctypes.CFUNCTYPE(
    None, ctypes.c_int, ctypes.c_char_p, ctypes.c_size_t, ctypes.c_void_p
)
StructuredResponseCallback = ctypes.CFUNCTYPE(
    None, ctypes.c_int, FMGeneratedContentRef, ctypes.c_void_p
)
TokenCountCallback = ctypes.CFUNCTYPE(
    None, ctypes.c_int, ctypes.c_int, ctypes.c_char_p, ctypes.c_void_p
)

_ENV_LIBRARY_PATH = "LOOM_APPLE_FM_LIBRARY_PATH"

#: `native/build.sh`'s restamped product name -- never Apple's own
#: "FoundationModels" (that bare name
#: collides with iOS's own system framework in install name, module name,
#: and App Store validation).
_FRAMEWORK_NAME = "FoundationModelsC"


def _default_framework_path(start: Path | None = None) -> str | None:
    """`<App>.app/Frameworks/FoundationModelsC.framework/FoundationModelsC`
    -- the flat (non-versioned) framework layout `native/build.sh` builds
    for iOS -- found by walking up from `start` (this file, by default) to
    the first `*.app` ancestor, Foundation's own definition of the main
    bundle. Reached without calling into Foundation/UIKit: embedded
    CPython on iOS (Python-Apple-support 3.14-b11, what the host Oka uses)
    ships this package's own files inside `<App>.app`, so `__file__` is
    always one of its descendants, making a plain filesystem walk-up
    robust without a pyobjc/ctypes bridge to `NSBundle.mainBundle`. `start`
    is a parameter (not always `__file__`) so the walk-up itself is
    testable against a synthetic path. Returns `None` when no such
    ancestor exists -- e.g. running on the Mac outside any app bundle --
    which is exactly when `LOOM_APPLE_FM_LIBRARY_PATH` is meant to cover
    (tests; also any host that embeds the framework elsewhere).
    """
    for parent in (start or Path(__file__)).resolve().parents:
        if parent.suffix == ".app":
            return str(parent / "Frameworks" / f"{_FRAMEWORK_NAME}.framework" / _FRAMEWORK_NAME)
    return None


class FoundationModelsLibrary:
    """Binds `argtypes`/`restype` for the subset of symbols `transport.py`
    calls. One instance per loaded library; `load()` caches nothing itself
    (the caller -- `transport.py`'s module-level `_library()` -- does), so
    tests can load the same path repeatedly without process-wide state.
    """

    def __init__(self, handle: ctypes.CDLL) -> None:
        self._lib = handle
        self._bind()

    @classmethod
    def load(cls) -> "FoundationModelsLibrary":
        """`LOOM_APPLE_FM_LIBRARY_PATH` wins when set (tests; also an escape
        hatch for a host that embeds the framework somewhere other than its
        own `Frameworks/`). Otherwise `_default_framework_path()` -- the
        host's embedded, signed `FoundationModelsC.framework`, dlopened by
        path. Raises when neither resolves, rather than silently trying
        `CDLL(None)` against a process image the framework was never
        loaded into."""
        override = os.environ.get(_ENV_LIBRARY_PATH)
        path = override or _default_framework_path()
        if path is None:
            raise RuntimeError(
                f"{_FRAMEWORK_NAME}.framework not found: no *.app ancestor of "
                f"{__file__} and {_ENV_LIBRARY_PATH} is not set"
            )
        return cls(ctypes.CDLL(path))

    def _bind(self) -> None:
        lib = self._lib


        # `useCase`/`guardrails` are plain C enums (int-backed) in the
        # header -- `UseCase`/`Guardrails` (both `IntEnum`) pass straight
        # through as `c_int` without a wrapper.
        lib.FMSystemLanguageModelCreate.argtypes = [ctypes.c_int, ctypes.c_int]
        lib.FMSystemLanguageModelCreate.restype = FMSystemLanguageModelRef

        lib.FMSystemLanguageModelIsAvailable.argtypes = [
            FMSystemLanguageModelRef,
            ctypes.POINTER(ctypes.c_int),
        ]
        lib.FMSystemLanguageModelIsAvailable.restype = ctypes.c_bool

        lib.FMSystemLanguageModelGetContextSize.argtypes = [FMSystemLanguageModelRef]
        lib.FMSystemLanguageModelGetContextSize.restype = ctypes.c_int

        lib.FMLanguageModelSessionCreateFromSystemLanguageModel.argtypes = [
            FMSystemLanguageModelRef,
            ctypes.c_char_p,
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.c_int,
        ]
        lib.FMLanguageModelSessionCreateFromSystemLanguageModel.restype = (
            FMLanguageModelSessionRef
        )

        lib.FMComposedPromptInitialize.argtypes = []
        lib.FMComposedPromptInitialize.restype = FMComposedPrompt

        lib.FMComposedPromptAddText.argtypes = [FMComposedPrompt, ctypes.c_char_p]
        lib.FMComposedPromptAddText.restype = None

        lib.FMLanguageModelSessionRespond.argtypes = [
            FMLanguageModelSessionRef,
            FMComposedPrompt,
            ctypes.c_char_p,
            ctypes.c_void_p,
            ResponseCallback,
        ]
        lib.FMLanguageModelSessionRespond.restype = FMTaskRef

        lib.FMLanguageModelSessionRespondWithSchema.argtypes = [
            FMLanguageModelSessionRef,
            FMComposedPrompt,
            FMGenerationSchemaRef,
            ctypes.c_char_p,
            ctypes.c_void_p,
            StructuredResponseCallback,
        ]
        lib.FMLanguageModelSessionRespondWithSchema.restype = FMTaskRef

        lib.FMGenerationSchemaCreate.argtypes = [ctypes.c_char_p, ctypes.c_char_p]
        lib.FMGenerationSchemaCreate.restype = FMGenerationSchemaRef

        lib.FMGenerationSchemaPropertyCreate.argtypes = [
            ctypes.c_char_p,
            ctypes.c_char_p,
            ctypes.c_char_p,
            ctypes.c_bool,
        ]
        lib.FMGenerationSchemaPropertyCreate.restype = FMGenerationSchemaPropertyRef

        lib.FMGenerationSchemaPropertyAddAnyOfGuide.argtypes = [
            FMGenerationSchemaPropertyRef,
            ctypes.POINTER(ctypes.c_char_p),
            ctypes.c_int,
            ctypes.c_bool,
        ]
        lib.FMGenerationSchemaPropertyAddAnyOfGuide.restype = None

        lib.FMGenerationSchemaAddProperty.argtypes = [
            FMGenerationSchemaRef,
            FMGenerationSchemaPropertyRef,
        ]
        lib.FMGenerationSchemaAddProperty.restype = None

        lib.FMGenerationSchemaAddReferenceSchema.argtypes = [
            FMGenerationSchemaRef,
            FMGenerationSchemaRef,
        ]
        lib.FMGenerationSchemaAddReferenceSchema.restype = None

        lib.FMGenerationSchemaGetJSONString.argtypes = [
            FMGenerationSchemaRef,
            ctypes.POINTER(ctypes.c_int),
            ctypes.POINTER(ctypes.c_char_p),
        ]
        # `c_void_p`, not `c_char_p`: the native side allocates this string and
        # expects it back via `FMFreeString` -- `c_char_p` would make ctypes
        # copy it into a Python `bytes` object on return and discard the
        # pointer, leaking the allocation. `cast(..., c_char_p).value` reads
        # it; the raw `c_void_p` is what gets freed (see `_schema.py`).
        lib.FMGenerationSchemaGetJSONString.restype = ctypes.c_void_p

        # Same raw-pointer restype as `FMGenerationSchemaGetJSONString` --
        # freed via `FMFreeString`, never auto-copied into `bytes` by ctypes.
        lib.FMGeneratedContentGetJSONString.argtypes = [FMGeneratedContentRef]
        lib.FMGeneratedContentGetJSONString.restype = ctypes.c_void_p

        lib.FMSystemLanguageModelTokenCountForPrompt.argtypes = [
            FMSystemLanguageModelRef,
            FMComposedPrompt,
            ctypes.c_void_p,
            TokenCountCallback,
        ]
        lib.FMSystemLanguageModelTokenCountForPrompt.restype = FMTaskRef

        lib.FMTaskCancel.argtypes = [FMTaskRef]
        lib.FMTaskCancel.restype = None

        lib.FMRetain.argtypes = [ctypes.c_void_p]
        lib.FMRetain.restype = None

        lib.FMRelease.argtypes = [ctypes.c_void_p]
        lib.FMRelease.restype = None

        # `c_void_p`, matching `GetJSONString`'s raw-pointer restype above --
        # frees the exact address that came back, never a copy.
        lib.FMFreeString.argtypes = [ctypes.c_void_p]
        lib.FMFreeString.restype = None

    @property
    def raw(self) -> ctypes.CDLL:
        """Escape hatch for a symbol this class doesn't bind yet."""
        return self._lib


#: Every symbol `_bind` sets up -- `test_bindings_contract.py`'s manifest of
#: what must resolve against the real built library. Kept here (not
#: re-derived from `_bind`'s body) so the test's failure names the symbol,
#: not a line number.
BOUND_SYMBOLS = (
    "FMSystemLanguageModelCreate",
    "FMSystemLanguageModelIsAvailable",
    "FMSystemLanguageModelGetContextSize",
    "FMLanguageModelSessionCreateFromSystemLanguageModel",
    "FMComposedPromptInitialize",
    "FMComposedPromptAddText",
    "FMLanguageModelSessionRespond",
    "FMLanguageModelSessionRespondWithSchema",
    "FMGenerationSchemaCreate",
    "FMGenerationSchemaPropertyCreate",
    "FMGenerationSchemaPropertyAddAnyOfGuide",
    "FMGenerationSchemaAddProperty",
    "FMGenerationSchemaAddReferenceSchema",
    "FMGenerationSchemaGetJSONString",
    "FMGeneratedContentGetJSONString",
    "FMSystemLanguageModelTokenCountForPrompt",
    "FMTaskCancel",
    "FMRetain",
    "FMRelease",
    "FMFreeString",
)
