"""Every field and every enum member of the schema names the test that proves it, and every field says what it does.

The proofs live in `tests/proofs_*.py`, one `PROOFS: dict[str, str]` each, `{"Model.field": "tests/test_x.py::test_name"}`;
a member is `"Enum.member"`. They are read as source, never run: a key names a field or member of the models the schema
doc renders, once across all the modules, and its value a top-level test function that exists. The cases below use small
fixture models and files, so they hold while the real schema changes.
"""

from __future__ import annotations

import ast
import enum
import functools
from collections.abc import Iterable, Mapping
from pathlib import Path

import pytest
from pydantic import BaseModel, Field

from .schema_walk import is_enum, keys, reached, render_schema

_ROOT = Path(__file__).resolve().parent.parent


def read_proofs(path: Path) -> tuple[dict[str, str], list[str]]:
    """The `PROOFS` literal of one module, and what is wrong with it: not a literal dict of strings, a key twice."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    named = [node for node in tree.body if isinstance(node, (ast.Assign, ast.AnnAssign))
             and "PROOFS" in {getattr(t, "id", None) for t in (node.targets if isinstance(node, ast.Assign) else [node.target])}]
    if len(named) != 1 or not isinstance(named[0].value, ast.Dict):
        return {}, [f"{path.name}: needs one top-level `PROOFS = {{...}}`"]
    items = [*named[0].value.keys, *named[0].value.values]
    if not all(isinstance(item, ast.Constant) and isinstance(item.value, str) for item in items):
        return {}, [f"{path.name}: PROOFS must be a literal dict of strings"]
    found = [(key.value, value.value) for key, value in zip(named[0].value.keys, named[0].value.values)]
    twice = sorted({key for key, _ in found if [k for k, _ in found].count(key) > 1})
    return dict(found), [f"{path.name}: {key} is there twice" for key in twice]


def _target_problem(target: str, root: Path) -> str:
    """Why a `file::function` value names no test, or "" when it does."""
    path, sep, name = target.partition("::")
    if not sep or "::" in name or "[" in name or not name.startswith("test"):
        return f"{target!r} is not <file>::<top-level test function>"
    if not (root / path).is_file():
        return f"{path} is no file"
    return "" if name in _top_level_functions(root / path) else f"{path} has no top-level function {name}"


@functools.cache
def _top_level_functions(path: Path) -> frozenset[str]:
    """The functions a test file defines at its top level, read once per file (a proof module names a file many times)."""
    body = ast.parse(path.read_text(encoding="utf-8")).body
    return frozenset(node.name for node in body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)))


def proof_problems(wanted: Iterable[str], proofs: Mapping[str, Mapping[str, str]], root: Path) -> list[str]:
    """What is wrong between the keys the models give and the proofs of each module (module name -> its entries)."""
    owners: dict[str, list[str]] = {}
    for module, entries in proofs.items():
        for key in entries:
            owners.setdefault(key, []).append(module)
    wanted = set(wanted)
    out = [f"{key}: has no proof" for key in sorted(wanted - owners.keys())]
    out += [f"{key}: names nothing in the models (stale), in {', '.join(owners[key])}" for key in sorted(owners.keys() - wanted)]
    out += [f"{key}: is in {' and '.join(modules)}" for key, modules in sorted(owners.items()) if len(modules) > 1]
    for module, entries in proofs.items():
        out += [f"{module}: {key}: {why}" for key, target in sorted(entries.items()) if (why := _target_problem(target, root))]
    return out


def undescribed(models: Mapping[str, type]) -> list[str]:
    """The fields (`Model.field`) whose description is missing or blank, and the enum members (`Enum.member`) whose source
    comment, the text the doc renders for them, is: a reserved member renders a prefix, which is no text."""
    out = []
    for name, cls in sorted(models.items()):
        if is_enum(cls):
            texts = render_schema()._document_enum(cls)[1]
            out += [f"{name}.{member}" for member in cls.__members__ if not texts[member][1].strip()]
        else:
            out += [f"{name}.{field}" for field, info in cls.model_fields.items() if not (info.description or "").strip()]
    return out


def proofs_on_disk() -> tuple[dict[str, dict[str, str]], list[str]]:
    """Every `tests/proofs_*.py` as {module name: its PROOFS}, and what is wrong with any of them."""
    modules: dict[str, dict[str, str]] = {}
    problems: list[str] = []
    for path in sorted((_ROOT / "tests").glob("proofs_*.py")):
        modules[path.name], bad = read_proofs(path)
        problems += bad
    return modules, problems


# --- the checks on fixtures ---------------------------------------------------------------------------------------


class Alpha(BaseModel):
    one: int = Field(1, description="the first")
    two: str = Field("x", description="the second")
    from_: str = Field("", alias="from", description="spelled `from` in a bundle")


class Mode(enum.Enum):
    a = "a"  # the first
    b = "b"  # the second


class Words(enum.Enum):
    said = "said"  # has text
    silent = "silent"
    blank = "blank"  #


_MODELS = {"Alpha": Alpha, "Mode": Mode}
_TESTS = '''
def test_ok():
    pass

async def test_later():
    pass

def helper():
    pass

class TestGroup:
    def test_method(self):
        pass
'''
_ALL = {"Alpha.one": "tests/test_a.py::test_ok", "Alpha.two": "tests/test_a.py::test_later", "Alpha.from_": "tests/test_a.py::test_ok",
        "Mode.a": "tests/test_a.py::test_ok", "Mode.b": "tests/test_a.py::test_ok"}


@pytest.fixture
def root(tmp_path: Path) -> Path:
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_a.py").write_text(_TESTS, encoding="utf-8")
    return tmp_path


def test_the_keys_are_python_names() -> None:
    """A field is keyed by the name it has in Python (`from_`), not by how a bundle spells it, and a member by its name."""
    assert keys(_MODELS) == ["Alpha.one", "Alpha.two", "Alpha.from_", "Mode.a", "Mode.b"]


def test_a_complete_set_passes(root: Path) -> None:
    """Split over two modules, every key once, each naming a top-level function (async included)."""
    first, second = dict(list(_ALL.items())[:2]), dict(list(_ALL.items())[2:])
    assert proof_problems(keys(_MODELS), {"proofs_x.py": first, "proofs_y.py": second}, root) == []


def test_a_field_without_a_proof_fails(root: Path) -> None:
    left = {key: target for key, target in _ALL.items() if key != "Alpha.two"}
    assert proof_problems(keys(_MODELS), {"proofs_x.py": left}, root) == ["Alpha.two: has no proof"]


def test_a_member_without_a_proof_fails(root: Path) -> None:
    left = {key: target for key, target in _ALL.items() if key != "Mode.b"}
    assert proof_problems(keys(_MODELS), {"proofs_x.py": left}, root) == ["Mode.b: has no proof"]


def test_a_key_naming_nothing_is_stale(root: Path) -> None:
    """A field renamed or removed leaves its proof behind: it fails until the proof follows."""
    stale = {**_ALL, "Alpha.three": "tests/test_a.py::test_ok", "Gone.field": "tests/test_a.py::test_ok"}
    problems = proof_problems(keys(_MODELS), {"proofs_x.py": stale}, root)
    assert problems == ["Alpha.three: names nothing in the models (stale), in proofs_x.py",
                        "Gone.field: names nothing in the models (stale), in proofs_x.py"]


def test_a_key_in_two_modules_fails(root: Path) -> None:
    both = proof_problems(keys(_MODELS), {"proofs_x.py": _ALL, "proofs_y.py": {"Mode.a": "tests/test_a.py::test_ok"}}, root)
    assert both == ["Mode.a: is in proofs_x.py and proofs_y.py"]


@pytest.mark.parametrize(("target", "says"), [
    ("tests/test_a.py::test_nothing", "has no top-level function test_nothing"),
    ("tests/test_a.py::test_method", "has no top-level function test_method"),
    ("tests/test_a.py::TestGroup::test_method", "is not <file>::<top-level test function>"),
    ("tests/test_a.py::helper", "is not <file>::<top-level test function>"),
    ("tests/test_a.py::test_ok[case]", "is not <file>::<top-level test function>"),
    ("tests/test_a.py", "is not <file>::<top-level test function>"),
    ("tests/test_b.py::test_ok", "tests/test_b.py is no file"),
], ids=["no function", "a method", "a class path", "not a test", "a parametrize id", "no function named", "no file"])
def test_a_value_naming_no_test_fails(root: Path, target: str, says: str) -> None:
    proofs = {**_ALL, "Mode.b": target}
    assert [p for p in proof_problems(keys(_MODELS), {"proofs_x.py": proofs}, root) if says in p]


def test_proofs_are_read_not_run(tmp_path: Path) -> None:
    """A module is parsed: its own code never runs, and a key written twice is found, which a dict literal would hide."""
    module = tmp_path / "proofs_x.py"
    module.write_text('raise RuntimeError("run")\nPROOFS: dict[str, str] = {"A.b": "t::test_x", "A.c": "t::test_y", "A.b": "t::test_z"}\n')
    found, problems = read_proofs(module)
    assert found["A.c"] == "t::test_y" and problems == ["proofs_x.py: A.b is there twice"]


@pytest.mark.parametrize("source", ["PROOFS = dict(a='b')", "OTHER = {}", "PROOFS = {'a': 1}", "PROOFS = {**{'a': 'b'}}",
                                    "PROOFS = {}\nPROOFS = {}", "PROOFS = ['a']"],
                         ids=["a call", "none", "a non-string", "a spread", "two", "a list"])
def test_proofs_that_are_not_a_literal_fail(tmp_path: Path, source: str) -> None:
    module = tmp_path / "proofs_x.py"
    module.write_text(source + "\n")
    assert read_proofs(module)[1], "a proofs module the meta-test cannot read must say so"


def test_a_plain_assignment_reads_too(tmp_path: Path) -> None:
    module = tmp_path / "proofs_x.py"
    module.write_text('PROOFS = {"A.b": "t::test_x"}\n')
    assert read_proofs(module) == ({"A.b": "t::test_x"}, [])


def test_a_blank_description_fails() -> None:
    class Bare(BaseModel):
        said: int = Field(0, description="what it does")
        none: int = 0
        empty: int = Field(0, description="")
        blank: int = Field(0, description="  \n")

    assert undescribed({"Bare": Bare, "Mode": Mode}) == ["Bare.none", "Bare.empty", "Bare.blank"]
    assert undescribed(_MODELS) == []


def test_a_member_without_text_fails() -> None:
    """A member renders its source comment, and a reserved one a prefix before it: only the comment is text."""
    assert undescribed({"Words": Words, "Mode": Mode}) == ["Words.silent", "Words.blank"]


def test_the_walk_reaches_the_schema() -> None:
    """The keys come from the walk the schema doc uses: the Bundle's own fields, nested models and enums, and the models
    typing an adapter's `options`, which no field names."""
    wanted = set(keys(reached()))
    assert {"Bundle.name", "Bundle.goal", "TriggerMode.poll", "NativeOptions.path", "SingerOptions.command"} <= wanted
    assert len(wanted) > 250


# --- the real schema ---------------------------------------------------------------------------------------------


def test_every_field_has_a_proof() -> None:
    """Each field and member of the schema is in exactly one `tests/proofs_*.py`, naming a test function that exists."""
    modules, problems = proofs_on_disk()
    assert len(modules) >= 3, "the proofs modules are not found: the check would pass vacuously"
    assert problems + proof_problems(keys(reached()), modules, _ROOT) == []


def test_everything_is_described() -> None:
    """Every field has a description and every enum member a comment: the text the schema doc renders for it."""
    assert undescribed(reached()) == []
