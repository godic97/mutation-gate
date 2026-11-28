"""mutation-gate runs on any Python 3.8+, and on an older one its hooks stay quiet instead of crashing.

Hooks run with whatever `python3` comes first on PATH. On macOS that is often /usr/bin/python3 3.9.
"""

import ast
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
CLI = ROOT / "bin" / "mutation-gate"
OWN_SOURCES = [p for p in sorted((ROOT / "mutation_gate").rglob("*.py")) if "_vendor" not in p.parts] + [CLI]
# Standard-library APIs newer than 3.8, with the place that provides each one on older versions.
NEWER_THAN_38 = {
    r"^\s*import tomllib|^\s*from tomllib": "mutation_gate.compat.tomllib",
    r"\.is_relative_to\(": "mutation_gate.compat.is_relative_to",
    r"\.removeprefix\(|\.removesuffix\(": "slicing",
}


@pytest.mark.parametrize("path", OWN_SOURCES, ids=lambda p: str(p.relative_to(ROOT)))
def test_sources_parse_as_python_38(path):
    ast.parse(path.read_text(), str(path), feature_version=(3, 8))


@pytest.mark.parametrize("path", OWN_SOURCES, ids=lambda p: str(p.relative_to(ROOT)))
def test_sources_use_no_standard_library_api_newer_than_38(path):
    if path.name == "compat.py":
        return
    text = path.read_text()
    for pattern, instead in NEWER_THAN_38.items():
        hits = [n for n, line in enumerate(text.splitlines(), 1) if re.search(pattern, line)]
        assert not hits, f"{path.name}:{hits} uses an API newer than Python 3.8; use {instead}"


def _without_tomllib(code):
    """Run code in a fresh interpreter where `import tomllib` fails, as on Python 3.8-3.10."""
    prelude = f"import sys; sys.path.insert(0, {str(ROOT)!r}); sys.modules['tomllib'] = None\n"
    return subprocess.run([sys.executable, "-I", "-c", prelude + code], capture_output=True, text=True)


def test_toml_is_read_without_tomllib():
    out = _without_tomllib(
        "from mutation_gate import cli, compat, diff\n"
        "from mutation_gate.adapters import cargo_mutants\n"
        "print(compat.tomllib.__name__)\n"
        "print(diff._mutation_section('pyproject.toml', '[tool.mutmut]\\npaths_to_mutate = [\"src/\"]\\n'))\n"
        "print(diff._mutation_section('pyproject.toml', '[tool.mutmut\\n').startswith('unparseable:'))\n"
    )
    assert out.returncode == 0, out.stderr
    assert out.stdout.splitlines() == ["mutation_gate._vendor.tomli", "{'paths_to_mutate': ['src/']}", "True"]


def test_cargo_config_is_read_without_tomllib(tmp_path):
    (tmp_path / ".cargo").mkdir()
    (tmp_path / ".cargo" / "mutants.toml").write_text('additional_cargo_args = ["--all-features"]\n')
    reference = subprocess.run(
        [sys.executable, "-I", "-c", f"import sys; sys.path.insert(0, {str(ROOT)!r})\n"
         "from pathlib import Path\nfrom mutation_gate.adapters import cargo_mutants\n"
         f"print(cargo_mutants._config_flags(Path({str(tmp_path)!r})))"],
        capture_output=True, text=True)
    out = _without_tomllib(
        "from pathlib import Path\nfrom mutation_gate.adapters import cargo_mutants\n"
        f"print(cargo_mutants._config_flags(Path({str(tmp_path)!r})))"
    )
    assert out.returncode == 0, out.stderr
    assert out.stdout == reference.stdout


def test_is_relative_to():
    from mutation_gate import compat

    assert compat.is_relative_to(Path("/a/b/c"), Path("/a/b"))
    assert compat.is_relative_to(Path("/a/b"), "/a/b")
    assert not compat.is_relative_to(Path("/a/bc"), Path("/a/b"))
    assert not compat.is_relative_to(Path("/x"), Path("/a"))


def _as_old_python(*args, version=(3, 7, 17)):
    """Run bin/mutation-gate with sys.version_info faked to an unsupported version."""
    code = (f"import sys; sys.version_info = {version!r}; sys.argv = [{str(CLI)!r}, *{list(args)!r}]\n"
            f"exec(compile(open({str(CLI)!r}).read(), {str(CLI)!r}, 'exec'))")
    return subprocess.run([sys.executable, "-I", "-c", code], input="{}", capture_output=True, text=True)


def test_too_old_python_says_so_once_at_session_start():
    out = _as_old_python("hook", "session-start")
    assert out.returncode == 0
    message = json.loads(out.stdout)["systemMessage"]
    assert "Python 3.8 or later" in message and "3.7.17" in message and sys.executable in message


@pytest.mark.parametrize("event", ["pre-tool", "post-tool", "prompt", "stop"])
def test_too_old_python_keeps_the_other_hooks_quiet(event):
    out = _as_old_python("hook", event)
    assert (out.returncode, out.stdout, out.stderr) == (0, "", "")


def test_too_old_python_is_a_usage_error_for_commands():
    out = _as_old_python("status")
    assert out.returncode == 2
    assert "Python 3.8 or later" in out.stderr


def _older_interpreters():
    """Real python3 interpreters on this machine older than the one running the tests."""
    found = {}
    for candidate in ["/usr/bin/python3", *(shutil.which(f"python3.{m}") for m in range(8, 11))]:
        if not candidate or not Path(candidate).is_file():
            continue
        out = subprocess.run([candidate, "-I", "-c", "import sys; print('%d.%d' % sys.version_info[:2])"],
                             capture_output=True, text=True)
        version = tuple(int(x) for x in out.stdout.split(".")) if out.returncode == 0 else None
        if version and (3, 8) <= version < sys.version_info[:2]:
            found[version] = candidate
    return sorted(found.items())


@pytest.mark.parametrize("hook", ["session-start", "prompt", "pre-tool", "post-tool", "stop"])
def test_hooks_run_on_older_real_interpreters(tmp_path, hook):
    interpreters = _older_interpreters()
    if not interpreters:
        pytest.skip("no python3 older than the test interpreter on this machine")
    payload = json.dumps({"session_id": "old-python", "cwd": str(tmp_path), "tool_name": "Bash",
                          "tool_input": {"command": "pytest -q"}, "prompt": "hi"})
    env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "MUTATION_GATE_HOME": str(tmp_path / "home")}
    for version, python in interpreters:
        out = subprocess.run([python, "-I", str(CLI), "hook", hook], cwd=tmp_path, input=payload,
                             capture_output=True, text=True, env=env)
        assert out.returncode == 0, (version, out.stderr)
        assert "Traceback" not in out.stderr and "internal error" not in out.stdout, (version, out.stdout, out.stderr)
