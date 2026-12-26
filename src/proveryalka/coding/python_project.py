"""Read static Python packaging metadata without executing project code."""
from __future__ import annotations

import ast
import configparser
import re
import sys
import tokenize
from dataclasses import dataclass, field
from io import StringIO

from packaging.specifiers import SpecifierSet

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib

_DOTTED_NAME = r"[a-zA-Z_]\w*(?:\.[a-zA-Z_]\w*)*"
_TARGET = re.compile(rf"({_DOTTED_NAME}:{_DOTTED_NAME})(?:\s*\[[^\]]*\])?")


def _mapping(value):
    return value if isinstance(value, dict) else {}


def _ini(text: str):
    config = configparser.ConfigParser(interpolation=None, strict=False, inline_comment_prefixes=("#", ";"))
    config.optionxform = str
    try:
        config.read_string(text)
    except configparser.Error:
        return {}
    return {key: dict(config[key]) for key in ("metadata", "options", "options.entry_points", "console_scripts")
            if key in config}


def _setup_nodes(text: str):
    try:
        return ast.walk(ast.parse(text))
    except SyntaxError:
        # In a Python 2 file, parse only balanced setup(...) calls. A wrapper may
        # declare setup or forward **kwargs before the actual metadata appears.
        tokens = tokenize.generate_tokens(StringIO(text).readline)
        calls = []
        previous = ""
        for token in tokens:
            declaration = previous in ("def", "class")
            previous = token.string
            if declaration or token.type != tokenize.NAME or token.string != "setup":
                continue
            opening = next(tokens, None)
            if not opening or opening.string != "(":
                continue
            call = [token[:2], opening[:2]]
            depth = 1
            for part in tokens:
                call.append(part[:2])
                if part.type == tokenize.OP:
                    if part.string == "(":
                        depth += 1
                    elif part.string == ")":
                        depth -= 1
                    if not depth:
                        break
            try:
                calls.append(ast.parse(tokenize.untokenize(call), mode="eval").body)
            except SyntaxError:
                continue
        return calls


def _setup(text: str) -> dict:
    try:
        nodes = _setup_nodes(text)
    except (SyntaxError, ValueError, RecursionError, tokenize.TokenError):
        return {}
    options = {}
    for call in nodes:
        if not isinstance(call, ast.Call) or getattr(call.func, "id", getattr(call.func, "attr", "")) != "setup":
            continue
        for arg in call.keywords:
            if arg.arg in ("entry_points", "python_requires", "classifiers"):
                try:
                    options[arg.arg] = ast.literal_eval(arg.value)
                except (ValueError, TypeError, RecursionError):
                    continue
    return options


def _console_scripts(entries) -> dict[str, str]:
    if isinstance(entries, str):
        entries = entries.splitlines()
    if isinstance(entries, (tuple, list)):
        entries = dict(line.split("=", 1) for line in entries if isinstance(line, str) and "=" in line)
    scripts = {}
    for name, value in _mapping(entries).items():
        if (isinstance(name, str) and isinstance(value, str) and re.fullmatch(r"[\w.-]+", name.strip())
                and (target := _TARGET.fullmatch(value.strip()))):
            scripts[name.strip()] = target[1]
    return scripts


def _python2_entry(source: bytes) -> bool:
    if re.match(rb"#!.*\bpython2(?:\.7)?\b", source):
        return True
    if not re.search(rb"(?m)^[ \t]*(?:print|except|raise)\b", source):
        return False
    # Inspect the statement, not an example embedded in a docstring or comment.
    try:
        tree = ast.parse(source.decode(errors="replace"))
    except SyntaxError as error:
        return "call to 'print'" in error.msg or bool(re.match(r"\s*(?:except|raise)\s+.+,", error.text or ""))
    except (ValueError, RecursionError):
        return False
    return any(isinstance(n, ast.BinOp) and isinstance(n.op, ast.RShift)
               and isinstance(n.left, ast.Name) and n.left.id == "print" for n in ast.walk(tree))


@dataclass(frozen=True)
class PythonProject:
    python2: bool = False
    scripts: dict[str, str] = field(default_factory=dict)

    @classmethod
    def from_snapshot(cls, stack: str, files: dict[str, bytes]) -> PythonProject:
        if stack != "python" or not files:
            return cls()

        def metadata(path: str) -> str:
            return files.get(path, b"").decode(errors="replace")

        setup = _setup(metadata("setup.py"))
        config = _ini(metadata("setup.cfg"))
        try:
            toml = tomllib.loads(metadata("pyproject.toml"))
        except (ValueError, RecursionError):
            toml = {}
        project = _mapping(toml.get("project"))
        poetry = _mapping(_mapping(toml.get("tool")).get("poetry"))
        entries = setup.get("entry_points")
        if isinstance(entries, str):
            entries = _ini(entries)
        scripts = _console_scripts(
            project.get("scripts") or _mapping(project.get("entry-points")).get("console_scripts")
            or poetry.get("scripts") or config.get("options.entry_points", {}).get("console_scripts")
            or _mapping(entries).get("console_scripts")
        )

        for requirement in (project.get("requires-python"), config.get("options", {}).get("python_requires"),
                            setup.get("python_requires")):
            if isinstance(requirement, str) and requirement.strip():
                try:
                    versions = SpecifierSet(requirement)
                    if versions.is_disjoint(SpecifierSet("==2.7.*")):
                        return cls(scripts=scripts)
                    if versions.is_disjoint(SpecifierSet(">=3")):
                        return cls(python2=True, scripts=scripts)
                    break
                except ValueError:
                    continue

        classifiers = project.get("classifiers") or config.get("metadata", {}).get("classifiers") or setup.get("classifiers")
        modules = {target.split(":")[0].replace(".", "/") for target in scripts.values()}
        paths = {prefix + module + suffix for prefix in ("", "src/") for module in modules for suffix in (".py", "/__init__.py")}
        if not paths:
            paths = {p for p in files if p.endswith(".py") and ("/" not in p or p.endswith("/__main__.py"))}
        paths.add("setup.py")
        python2 = bool(
            re.search(r"Programming Language :: Python :: 2(?:\.7)?\b", str(classifiers))
            or files.get(".python-version", b"").strip().startswith(b"2.7")
            or any(_python2_entry(files.get(path, b"")) for path in paths)
        )
        return cls(python2=python2, scripts=scripts)

    def console_command(self, name: str, args: list[str]) -> list[str]:
        """Invoke the installed script's callable directly in the isolated source checkout."""
        module, target = self.scripts[name].split(":")
        function, dot, member = target.partition(".")
        return [
            "python", "-c",
            (f"import sys; sys.path.insert(0, 'src'); sys.argv[0] = {name!r}; "
             f"from {module} import {function} as entry; sys.exit(entry{dot}{member}())"),
            *args,
        ]
