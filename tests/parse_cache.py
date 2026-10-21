"""A fixture for the files that load many bundles or start many Looms: what is parsed or checked once is not parsed or checked
again. A test that loads a bundle parses its YAML, compiles each CEL expression it holds and checks each JSON Schema against the
metaschema, a Loom built over it compiles the JSONPath of each adapter's recipe (a parser table built afresh for each), and a worker's
task reads the commit rules out of three sources (each a Python file parsed for one number); the same text comes back in every
test of a file (the dev loop's three bundles, a child's file written afresh by each test), and together these were a fifth to a
third of those files' CPU. Only a success is kept: a text that does not parse or does not check
raises each time it is met, so no test of a refusal reads a cached answer. Not a test module: pytest collects nothing here.
"""

from __future__ import annotations

import copy
import json
from typing import Any

import celpy
import jsonschema
import pytest
import yaml

from loom.adapters import gate
from loom_devloop import worker

_trees: dict[str, Any] = {}
_paths: dict[str, Any] = {}
_checked: set[str] = set()
_numbers: dict[tuple[str, str], int] = {}
_yaml: dict[str, Any] = {}


@pytest.fixture(autouse=True, scope="module")
def parsed_once():
    """For a test file to import (`# noqa: F401`): from its first test to its last, the parses above answer from memory."""
    patch = pytest.MonkeyPatch()
    compile_ = celpy.Environment.compile
    check_schema = jsonschema.Draft202012Validator.check_schema
    safe_load = yaml.safe_load
    jsonpath = gate._compile_jsonpath
    constant = worker.constant

    def compile_once(self, text, *args, **more):
        if text not in _trees:
            _trees[text] = compile_(self, text, *args, **more)
        return _trees[text]

    def check_once(schema, *args, **more):
        key = json.dumps(schema, sort_keys=True, default=str)
        if key not in _checked:
            check_schema(schema, *args, **more)
            _checked.add(key)

    def load_once(stream):
        if not isinstance(stream, str):
            return safe_load(stream)
        if stream not in _yaml:
            _yaml[stream] = safe_load(stream)
        return copy.deepcopy(_yaml[stream])

    def path_once(expression):
        if expression not in _paths:
            _paths[expression] = jsonpath(expression)
        return _paths[expression]

    def number_once(root, file, name):
        key = (worker.source_text(root, file), name)  # (read as the worker reads it: a missing file raises its error each time)
        if key not in _numbers:
            _numbers[key] = constant(root, file, name)
        return _numbers[key]

    patch.setattr(celpy.Environment, "compile", compile_once)
    patch.setattr(worker, "constant", number_once)
    patch.setattr(gate, "_compile_jsonpath", path_once)
    patch.setattr(jsonschema.Draft202012Validator, "check_schema", staticmethod(check_once))
    patch.setattr(yaml, "safe_load", load_once)
    yield
    patch.undo()
