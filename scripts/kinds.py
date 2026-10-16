#!/usr/bin/env python3
"""The content-kinds checker (ADR 0014): one manifest, one reader.

`kinds.toml` maps path globs to kinds. Every tracked path belongs to exactly one
kind, and a kind is bounded by a budget, a required shape or regenerate-and-
compare. Modes: `staged` (pre-commit, over the index and the manifest the commit
carries), `tree` (every tracked file; the suite runs it) and `untracked` (the Stop hook,
pr-land). `scripts/agent_hooks.py` reads the same
manifest for the agent-side hooks. Python 3.11+ for tomllib: callers run it as
`uv run --offline --no-project --python '>=3.11' python scripts/kinds.py`.
"""

from __future__ import annotations

import argparse
import ast
import re
import subprocess
import sys
from collections.abc import Collection, Iterator, Sequence
from dataclasses import dataclass
from functools import cache
from pathlib import Path

try:
    import tomllib
except ModuleNotFoundError:  # Python < 3.11: the shebang's python3 may be one
    if __name__ != "__main__":
        raise
    sys.exit("kinds: needs Python 3.11+ (tomllib); run it through uv, as the hooks do:\n"
             "  uv run --offline --no-project --python '>=3.11' python scripts/kinds.py <mode>")

MANIFEST = "kinds.toml"
UNITS = ("words", "lines", "bytes")
_CHECKS = ("per_file", "total", "docstring_lines", "test_name_max", "require", "frontmatter", "regenerate", "check")
_KIND_KEYS = {"globs", "exclude", "unit", "code", *_CHECKS}
_TOP_KEYS = {"kind", "tree", "memory"}
_MEMORY_KEYS = {"index", "index_max_lines", "index_max_line_chars", "file_max_words", "frontmatter"}


class ManifestError(Exception):
    """kinds.toml is malformed; the message names the table and key."""


@cache
def glob_regex(glob: str) -> re.Pattern[str]:
    """`**/` spans directories, `*` and `?` stay inside one segment, `[...]` is a class."""
    out, i = [], 0
    while i < len(glob):
        if glob.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif glob.startswith("**", i):
            out.append(".*")
            i += 2
        elif glob[i] == "*":
            out.append("[^/]*")
            i += 1
        elif glob[i] == "?":
            out.append("[^/]")
            i += 1
        elif glob[i] == "[" and (close := glob.find("]", i + 2)) != -1:
            body = glob[i + 1 : close]
            out.append("[" + ("^" + body[1:] if body.startswith("!") else body) + "]")
            i = close + 1
        else:
            out.append(re.escape(glob[i]))
            i += 1
    return re.compile("".join(out) + r"\Z")


@dataclass(frozen=True)
class Kind:
    name: str
    globs: tuple[str, ...]
    exclude: tuple[str, ...] = ()
    unit: str = "words"
    per_file: int | None = None
    total: int | None = None
    docstring_lines: int | None = None
    test_name_max: int | None = None
    require: tuple[str, ...] = ()
    frontmatter: tuple[str, ...] = ()
    regenerate: tuple[str, ...] = ()
    check: tuple[str, ...] = ()
    code: bool = True  # False: tests, generated files and fixtures, which are no executable change

    def matches(self, path: str) -> bool:
        return any(glob_regex(g).match(path) for g in self.globs) and not any(
            glob_regex(g).match(path) for g in self.exclude
        )


@dataclass(frozen=True)
class Memory:
    index: str
    index_max_lines: int
    index_max_line_chars: int
    file_max_words: int
    frontmatter: tuple[str, ...]


@dataclass(frozen=True)
class Manifest:
    kinds: tuple[Kind, ...]
    allow: tuple[str, ...]
    memory: Memory

    def kinds_of(self, path: str) -> list[Kind]:
        return [k for k in self.kinds if k.matches(path)]

    def kind(self, name: str) -> Kind:
        return next(k for k in self.kinds if k.name == name)


def _strings(table: str, key: str, value: object) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise ManifestError(f"{table}: {key} must be a list of strings")
    return tuple(value)


def _positive(table: str, key: str, value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ManifestError(f"{table}: {key} must be a positive integer")
    return value


def _kind(name: str, raw: object) -> Kind:
    table = f"kind.{name}"
    if not isinstance(raw, dict):
        raise ManifestError(f"{table} must be a table")
    unknown = sorted(set(raw) - _KIND_KEYS)
    if unknown:
        raise ManifestError(f"{table}: unknown key(s) {', '.join(unknown)}")
    globs = _strings(table, "globs", raw.get("globs", []))
    if not globs:
        raise ManifestError(f"{table}: globs is empty, so the kind holds no path")
    if not any(key in raw for key in _CHECKS):
        raise ManifestError(
            f"{table}: checks nothing; a kind sets one of {', '.join(_CHECKS)} (an unbounded kind is a sink)"
        )
    unit = raw.get("unit", "words")
    if unit not in UNITS:
        raise ManifestError(f"{table}: unit must be one of {', '.join(UNITS)}")
    kwargs: dict[str, object] = {"name": name, "globs": globs, "unit": unit}
    for key in ("exclude", "require", "frontmatter", "regenerate", "check"):
        if key in raw:
            kwargs[key] = _strings(table, key, raw[key])
    for key in ("per_file", "total", "docstring_lines", "test_name_max"):
        if key in raw:
            kwargs[key] = _positive(table, key, raw[key])
    if "code" in raw:
        if not isinstance(raw["code"], bool):
            raise ManifestError(f"{table}: code must be true or false")
        kwargs["code"] = raw["code"]
    for pattern in kwargs.get("require", ()):
        try:
            re.compile(pattern)
        except re.error as exc:
            raise ManifestError(f"{table}: require pattern {pattern!r} is not a regex ({exc})") from exc
    if kwargs.get("regenerate") and kwargs.get("check"):
        raise ManifestError(f"{table}: regenerate and check are two ways to say one thing; set one")
    if (kwargs.get("regenerate") or kwargs.get("check")) and (len(globs) != 1 or re.search(r"[*?\[]", globs[0])):
        raise ManifestError(f"{table}: a generated kind names exactly one file, with no wildcard")
    return Kind(**kwargs)  # type: ignore[arg-type]


def parse_manifest(text: str) -> Manifest:
    try:
        raw = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ManifestError(f"not valid TOML ({exc})") from exc
    unknown = sorted(set(raw) - _TOP_KEYS)
    if unknown:
        raise ManifestError(f"unknown top-level table(s) {', '.join(unknown)}")
    kinds = tuple(_kind(name, body) for name, body in raw.get("kind", {}).items())
    if not kinds:
        raise ManifestError("no [kind.*] table: nothing could belong to anything")
    tree, memory = raw.get("tree", {}), raw.get("memory", {})
    if set(tree) != {"allow"}:
        raise ManifestError("[tree] needs allow, and nothing else")
    if set(memory) != _MEMORY_KEYS:
        raise ManifestError(f"[memory] needs exactly {', '.join(sorted(_MEMORY_KEYS))}")
    index = memory["index"]
    if not isinstance(index, str) or not index:
        raise ManifestError("memory: index must be a file name")
    return Manifest(
        kinds=kinds,
        allow=_strings("tree", "allow", tree["allow"]),
        memory=Memory(
            index=index,
            index_max_lines=_positive("memory", "index_max_lines", memory["index_max_lines"]),
            index_max_line_chars=_positive("memory", "index_max_line_chars", memory["index_max_line_chars"]),
            file_max_words=_positive("memory", "file_max_words", memory["file_max_words"]),
            frontmatter=_strings("memory", "frontmatter", memory["frontmatter"]),
        ),
    )


def load_manifest(path: Path) -> Manifest:
    try:
        return parse_manifest(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ManifestError(f"cannot read {path} ({exc.strerror})") from exc
    except ManifestError as exc:
        raise ManifestError(f"{path.name}: {exc}") from exc


def default_manifest_path() -> Path:
    """The manifest of the checkout this script sits in."""
    return Path(__file__).resolve().parent.parent / MANIFEST


# --- what one file may be -----------------------------------------------------


def measure(unit: str, data: bytes) -> int:
    """Words as `LC_ALL=C wc -w` counts them: split on ASCII whitespace, never on Unicode's."""
    if unit == "words":
        return len(data.split())
    return len(data.splitlines()) if unit == "lines" else len(data)


def frontmatter_of(text: str) -> dict[str, object] | None:
    """The leading `---` block as `key: value` lines, one level of nesting by indent."""
    lines = text.split("\n")
    if not lines or lines[0].strip() != "---":
        return None
    end = next((i for i, line in enumerate(lines[1:], 1) if line.strip() == "---"), None)
    if end is None:
        return None
    out: dict[str, object] = {}
    parent = None
    for line in lines[1:end]:
        key, sep, value = line.strip().partition(":")
        if not sep or key.startswith("#"):
            continue
        key, value = key.strip(), value.strip()
        if line[:1] in (" ", "\t"):
            if parent is not None:
                out[parent][key] = value  # type: ignore[index]
        elif value:
            out[key], parent = value, None
        else:
            out[key], parent = {}, key
    return out


def frontmatter_lacks(text: str, required: Sequence[str]) -> list[str]:
    """The dotted keys (`metadata.type`) a text's frontmatter does not give a value."""
    front = frontmatter_of(text)
    missing = []
    for dotted in required:
        node: object = front
        for part in dotted.split("."):
            node = node.get(part) if isinstance(node, dict) else None
        if not (isinstance(node, str) and node):
            missing.append(dotted)
    return missing


def bindings(tree: ast.AST) -> Iterator[tuple[tuple[str, ...], ast.AST]]:
    """Yield (scope, node) for each def, async def and class bound in a module or class scope.

    Compound statements (if, try, with) are descended, since they bind in the
    enclosing scope; function bodies are not scopes pytest reads.
    """
    stack: list[tuple[ast.AST, tuple[str, ...]]] = [(tree, ())]
    while stack:
        node, scope = stack.pop()
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                yield scope, child
                if isinstance(child, ast.ClassDef):
                    stack.append((child, (*scope, child.name)))
            else:
                stack.append((child, scope))


def long_test_names(tree: ast.AST, limit: int) -> list[ast.FunctionDef | ast.AsyncFunctionDef]:
    """The test functions, in module or class scope, whose names pass `limit` characters."""
    return [
        node
        for _, node in bindings(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test")
        and len(node.name) > limit
    ]


def file_problems(kind: Kind, path: str, data: bytes) -> list[str]:
    """What is wrong with one file for its kind, empty when it conforms."""
    out = []
    if kind.per_file is not None:
        n = measure(kind.unit, data)
        if n > kind.per_file:
            out.append(f"{n} {kind.unit}, over the {kind.per_file}-{kind.unit[:-1]} budget of kind '{kind.name}'")
    text = data.decode("utf-8", "replace")
    out += [f"lacks the shape kind '{kind.name}' requires: {p!r}" for p in kind.require if not re.search(p, text, re.M)]
    missing = frontmatter_lacks(text, kind.frontmatter)
    if missing:
        out.append(f"frontmatter lacks {', '.join(missing)} (kind '{kind.name}')")
    if path.endswith(".py") and (kind.docstring_lines is not None or kind.test_name_max is not None):
        try:
            tree = ast.parse(text)
        except (SyntaxError, ValueError):
            return out  # fails to parse: the suite says so, not this check
        doc = ast.get_docstring(tree)
        if kind.docstring_lines is not None and doc is not None and len(doc.splitlines()) > kind.docstring_lines:
            out.append(
                f"module docstring is {len(doc.splitlines())} lines, over the {kind.docstring_lines}-line budget — "
                "module docstrings say what and point at the ADR/DESIGN owner of the why; they never restate it."
            )
        if kind.test_name_max is not None:
            out += [
                f"line {node.lineno}: test name {node.name} is {len(node.name)} characters, "
                f"over the {kind.test_name_max} limit"
                for node in long_test_names(tree, kind.test_name_max)
            ]
    return out


# --- where a file's bytes come from ---------------------------------------------


def git(root: Path, *args: str, stdin: bytes | None = None) -> bytes:
    done = subprocess.run(["git", "-C", str(root), *args], input=stdin, capture_output=True)
    if done.returncode != 0:
        raise SystemExit(f"kinds: git {args[0]} failed: {done.stderr.decode('utf-8', 'replace').strip()}")
    return done.stdout


class IndexSource:
    """The index: what a commit would hold. Blobs come from one `git cat-file --batch`."""

    def __init__(self, root: Path):
        self.root = root
        self._sha: dict[str, str] = {}
        for rec in git(root, "ls-files", "-s", "-z").split(b"\0"):
            meta, _, path = rec.partition(b"\t")
            if path and not meta.startswith(b"160000"):
                self._sha[path.decode("utf-8", "surrogateescape")] = meta.split(b" ")[1].decode()
        self.paths = sorted(self._sha)

    def read(self, paths: Collection[str]) -> dict[str, bytes]:
        shas = sorted({self._sha[p] for p in paths})
        raw = git(self.root, "cat-file", "--batch", stdin="".join(s + "\n" for s in shas).encode()) if shas else b""
        blobs, pos = {}, 0
        for sha in shas:
            head_end = raw.index(b"\n", pos)
            size = int(raw[pos:head_end].split()[2])
            blobs[sha] = raw[head_end + 1 : head_end + 1 + size]
            pos = head_end + 2 + size
        return {p: blobs[self._sha[p]] for p in paths}


class TreeSource:
    """Every tracked file, as the working tree holds it."""

    def __init__(self, root: Path):
        self.root = root
        listed = git(root, "ls-files", "-z").decode("utf-8", "surrogateescape").split("\0")
        self.paths = sorted(p for p in listed if p and (root / p).is_file())

    def read(self, paths: Collection[str]) -> dict[str, bytes]:
        return {p: (self.root / p).read_bytes() for p in paths}


def staged_paths(root: Path) -> list[str]:
    raw = git(root, "diff", "--cached", "--name-only", "--diff-filter=ACMR", "--no-renames", "-z")
    return [p.decode("utf-8", "surrogateescape") for p in raw.split(b"\0") if p]


# --- the check ---------------------------------------------------------------------


def _run(argv: Sequence[str], root: Path) -> tuple[int, bytes, str]:
    try:
        done = subprocess.run(list(argv), cwd=root, capture_output=True)
    except OSError as exc:
        return 127, b"", f"cannot run {argv[0]} ({exc.strerror})"
    tail = done.stderr.decode("utf-8", "replace").strip().splitlines()
    return done.returncode, done.stdout, tail[-1] if tail else f"exit status {done.returncode}"


def check(
    manifest: Manifest,
    source: IndexSource | TreeSource,
    staged: Collection[str] | None = None,
    skip_generated: bool = False,
) -> list[str]:
    """Problems with the tree (`staged` None) or with a commit's staged paths.

    A commit is a ratchet: only staged files are held to their kind, and only the
    totals of kinds it touches; legacy content over budget waits until it is next
    staged. A commit that carries the manifest re-checks every path against it.
    """
    full = staged is None or MANIFEST in staged
    touched = set(source.paths) if full else set(staged or ()) & set(source.paths)
    problems: list[str] = []
    members: dict[str, list[str]] = {}
    for path in source.paths:
        found = manifest.kinds_of(path)
        if len(found) == 1:
            members.setdefault(found[0].name, []).append(path)
        elif path in touched:
            problems.append(
                f"{path}: matches no kind in {MANIFEST}; add the kind there, or keep the path out of the tree"
                if not found
                else f"{path}: matches {len(found)} kinds ({', '.join(k.name for k in found)}); a path has exactly one"
            )
    summed = [
        k for k in manifest.kinds if k.total is not None and any(p in touched for p in members.get(k.name, ()))
    ]
    wanted = {p for ps in members.values() for p in ps if p in touched}
    wanted |= {p for k in summed for p in members[k.name]}
    data = source.read(sorted(wanted))
    for kind in manifest.kinds:
        for path in members.get(kind.name, ()):
            if path in touched:
                problems += [f"{path}: {p}" for p in file_problems(kind, path, data[path])]
    for kind in summed:
        used = sum(measure(kind.unit, data[p]) for p in members[kind.name])
        if used > (kind.total or 0):
            problems.append(
                f"kind '{kind.name}': {used} {kind.unit} in {len(members[kind.name])} files, "
                f"over the {kind.total}-{kind.unit[:-1]} total budget"
            )
    if not skip_generated:
        problems += check_generated(manifest, source, staged)
    return sorted(problems)


def check_generated(
    manifest: Manifest, source: IndexSource | TreeSource, staged: Collection[str] | None = None
) -> list[str]:
    """Regenerate each generated file and compare: the tree always, a commit when it stages the file."""
    problems = []
    for kind in manifest.kinds:
        path, argv = kind.globs[0], kind.regenerate or kind.check
        if not argv or path not in source.paths or (staged is not None and path not in staged):
            continue
        code, out, why = _run(argv, source.root)
        if code != 0:
            problems.append(f"{path}: `{' '.join(argv)}` failed ({why})")
        elif kind.regenerate and out != source.read([path])[path]:
            problems.append(f"{path}: differs from `{' '.join(argv)}`; regenerate it and stage the result")
    return problems


def allowed(path: str, allow: Sequence[str]) -> bool:
    """A pattern without `/` names a path component anywhere; one with it is anchored at the root."""
    parts = path.rstrip("/").split("/")
    for pattern in allow:
        rx = glob_regex(pattern.strip("/"))
        if "/" in pattern.strip("/"):
            if any(rx.match("/".join(parts[:i])) for i in range(1, len(parts) + 1)):
                return True
        elif any(rx.match(part) for part in parts):
            return True
    return False


def untracked(root: Path, allow: Sequence[str]) -> list[str]:
    """Untracked and ignored paths in the checkout at `root` outside the allowlist."""
    raw = git(root, "status", "--porcelain=v1", "-z", "--ignored=matching", "--untracked-files=all")
    found = (rec[3:].decode("utf-8", "surrogateescape") for rec in raw.split(b"\0") if rec[:3] in (b"?? ", b"!! "))
    return sorted(p for p in found if not allowed(p, allow))


# --- command line ---------------------------------------------------------------------

_HINT = (
    "A budget grows only by editing kinds.toml in the same commit (how we work: the maintainer reads it), "
    "and a new path needs a kind there: see ADR 0014."
)


def _report(problems: list[str], hint: str = _HINT) -> int:
    if problems:
        print("\n".join(problems), file=sys.stderr)
        print(hint, file=sys.stderr)
        return 1
    return 0


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="kinds.py", description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="mode", required=True)
    sub.add_parser("staged", help="the staged paths against the manifest the index carries")
    for name in ("tree", "untracked"):
        mode = sub.add_parser(name)
        mode.add_argument("--manifest", type=Path, default=None, help="default: kinds.toml beside this script's repo")
        if name == "tree":
            mode.add_argument("--skip-generated", action="store_true")
        if name == "untracked":
            mode.add_argument("dir", nargs="?", type=Path, default=Path.cwd())
    args = parser.parse_args(argv)
    here = Path(git(Path.cwd(), "rev-parse", "--show-toplevel").decode().strip()) if args.mode != "untracked" else None
    try:
        if args.mode == "staged":
            index = IndexSource(here)
            if MANIFEST not in index.paths:
                return _report([f"{MANIFEST}: not in the index; the manifest is the one file every commit needs"])
            manifest = parse_manifest(index.read([MANIFEST])[MANIFEST].decode("utf-8"))
            return _report(check(manifest, index, staged_paths(here)))
        manifest = load_manifest(args.manifest or default_manifest_path())
        if args.mode == "tree":
            return _report(check(manifest, TreeSource(here), skip_generated=args.skip_generated))
        found = untracked(args.dir, manifest.allow)
        if found:  # the paths are the data, on stdout one a line; the hint is a diagnostic, on stderr
            print("\n".join(found))
            print("Move each out of the checkout, or delete it: the allowlist is [tree] in kinds.toml.", file=sys.stderr)
            return 1
        return 0
    except ManifestError as exc:
        print(f"kinds: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
