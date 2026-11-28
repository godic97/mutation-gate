"""Command line: hook entry points for Claude Code and commands the user runs directly."""

import argparse
import json
import re
import signal
import sys
import traceback
from pathlib import Path

from . import diff, gate, manifest, nudge, store, tools, tracker
from .compat import is_relative_to
from .model import kill_active

# Mutation tools installed per user rather than per project: (command, extra dirs to look in).
USER_TOOLS = [
    ("cargo-mutants", ["~/.cargo/bin"]),
    ("gremlins", ["~/go/bin"]),
    ("dotnet-stryker", ["~/.dotnet/tools"]),
    ("mvn", ["~/.local/opt/apache-maven-*/bin"]),
    ("sbt", ["~/.local/opt/sbt/bin"]),
]

HOOKS = {
    "session-start": gate.on_session_start,
    "pre-tool": tracker.on_pre_tool,
    "post-tool": nudge.on_post_tool,
    "prompt": nudge.on_prompt,
    "stop": gate.on_stop,
}


def _on_signal(signum, _frame):
    # Claude Code kills a hook on timeout or interrupt: take the tool's process groups along, and
    # unwind so `finally` blocks clean up (mutmut's mutants/ dir, the repo lock).
    kill_active()
    raise SystemExit(128 + signum)


def _hook(event):
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, _on_signal)
    try:
        result = HOOKS[event](json.loads(sys.stdin.read()))
    except Exception:
        # Never fail silently: the user sees the crash.
        detail = traceback.format_exc(limit=3).strip().splitlines()[-1]
        result = {"systemMessage": f"mutation-gate internal error ({event}): {detail}"}
    if result:
        print(json.dumps(result, ensure_ascii=False))
    return 0


def _usage_error(message):
    """Exit 2 like "nothing was verified", so a usage error is never read as a failing score (exit 1)."""
    print(message, file=sys.stderr)
    sys.exit(2)


def _project():
    root = diff.repo_root(Path.cwd())
    if root is None:
        _usage_error("run this inside a git repo")
    return root


def _status(_args):
    cfg = store.load_config()
    root = diff.repo_root(Path.cwd())
    print(f"threshold {cfg['threshold']}% · budget {cfg['budget_seconds']}s")
    print(f"config dir {store.home()}")
    if root:
        print(f"{root}: {'on' if store.is_enabled(root) else 'off'}")
        for mutant_id, info in sorted(store.allowlist(root).items()):
            print(f"  allowed {mutant_id} ({info['at']}): {info['reason']}")


def _last(_args):
    root = _project()
    sessions = sorted((store.home() / "state" / "sessions").glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
    for path in sessions:
        entry = store.load_session(path.stem)["verdicts"].get(root)
        if entry:
            v = entry["verdict"]
            print(f"{root} — {v['status']} (session {path.stem})")
            if "score" in v:
                print(f"score {v['score']}% ({v['detected']}/{v['total']}), {v['allowed']} allowed")
            for s in v.get("survivors", []):
                print(f"  {s['path']}:{s['line']} [{s['mutator']}] {s['original']} → {s['replacement']}  (id {s['id']})")
            for text in v.get("failures", []) + v.get("errors", []):
                print(f"  {text}")
            for p, line, text in v.get("suppressions", []):
                print(f"  suppression {p}:{line} {text.strip()}")
            return
    print("no results yet")


def _source_files(root, paths):
    """Repo-relative mutable source files under `paths`; without paths, the uncommitted ones."""
    if paths:
        listed = []
        for arg in paths:
            target = (Path.cwd() / arg).resolve()
            if not is_relative_to(target, root):
                _usage_error(f"{arg} is outside the repository {root}")
            rel = str(target.relative_to(root)) if target != Path(root) else "."
            out = diff._git(root, "ls-files", "-z", "--cached", "--others", "--exclude-standard", "--", f":(literal){rel}")
            listed += [f for f in out.stdout.split("\0") if f]
    else:
        out = diff._git(root, "diff", "--name-only", "-z", "--diff-filter=d", diff.head_sha(root), "--", check=False)
        listed = [f for f in out.stdout.split("\0") if f]
        out = diff._git(root, "ls-files", "-z", "--others", "--exclude-standard")
        listed += [f for f in out.stdout.split("\0") if f]
    return sorted({f for f in listed if diff.classify(f) and (Path(root) / f).is_file()})


def _print_verdict(root, v, threshold, label="test"):
    word = {"pass": "PASS", "fail": "FAIL", "error": "ERROR", "unverified": "UNVERIFIED"}[v["status"]]
    allowed = f", {v['allowed']} allowed" if v["allowed"] else ""
    print(f"mutation-gate {label} {Path(root).name}: {word} — score {v['score']}% ({v['detected']}/{v['total']}{allowed}), threshold {threshold}%")
    if v["survivors"]:
        print("Surviving mutants (the tests still pass with these changes):")
        for s in v["survivors"]:
            print(f"  {s['path']}:{s['line']} [{s['mutator']}] {s['original']} → {s['replacement']}  (id {s['id']})")
    for text in v["failures"]:
        print(f"failure: {text}")
    for text in v["errors"]:
        print(f"error: {text}")
    for text in v["warnings"]:
        print(f"warning: {text}")
    if v["status"] == "unverified":
        what = "no mutation ran" if label == "mutate" else "the target files have no mutants"
        print(f"warning: {what} — nothing was verified by the tests")


def _without_adapter(root, paths):
    """Files named directly on the command line that are neither tests nor in an adapter's language."""
    found = []
    for arg in paths:
        target = (Path.cwd() / arg).resolve()
        if target.is_file() and is_relative_to(target, root):
            rel = str(target.relative_to(root))
            if not diff.classify(rel) and not diff.is_test(rel):
                found.append(rel)
    return found


def _test(args):
    root = _project()
    files = _source_files(root, args.paths)
    unsupported = _without_adapter(root, args.paths)
    if unsupported:
        print(f"warning: no mutation adapter for {', '.join(unsupported)} — use LLM mode: write a find/replace "
              "manifest and run `mutation-gate mutate` (mutation-test skill)")
    if not files:
        if not unsupported:
            print("No source files to test — give the paths of the code under test, not of the test files")
        return 2
    cfg = store.load_config()
    print(f"Testing {len(files)} file(s): {', '.join(files[:10])}{' …' if len(files) > 10 else ''}", flush=True)
    lock = store.repo_lock(root)
    if not lock.acquire(timeout=gate.LOCK_WAIT):
        print("Another session is testing this repo — try again shortly")
        return 2
    try:
        verdict = gate.check(root, files, cfg["threshold"], store.allowed_ids(root), args.budget)
    finally:
        lock.release()
    store.save_verdict("manual-test", root, "manual", verdict)
    _print_verdict(root, verdict, cfg["threshold"])
    return {"pass": 0, "fail": 1}.get(verdict["status"], 2)


def _load_json(path):
    try:
        data = json.loads(Path(path).read_text())
    except (OSError, ValueError) as exc:
        _usage_error(f"cannot read {path}: {exc}")
    if not isinstance(data, dict):
        _usage_error(f"cannot read {path}: expected a JSON object")
    return data


def _mutate(args):
    root = _project()
    cfg = store.load_config()
    lock = store.repo_lock(root)
    if not lock.acquire(timeout=gate.LOCK_WAIT):
        print("Another session is testing this repo — try again shortly")
        return 2
    try:
        verdict = manifest.run(root, _load_json(args.manifest), args.test_cmd, args.budget)
    finally:
        lock.release()
    store.save_verdict("manual-test", root, "manual", verdict)
    _print_verdict(root, verdict, cfg["threshold"], label="mutate")
    for s in verdict["survivors"]:
        if s.get("consequence") or s.get("breaksOn"):
            print(f"  {s['path']}:{s['line']} — {s.get('consequence', '')} [{s.get('breaksOn', '')}]")
    for s in verdict.get("skipped", []):
        print(f"skipped: {s['file']}: {s['reason']}")
    return {"pass": 0, "fail": 1}.get(verdict["status"], 2)


def _verify(args):
    root = _project()
    lock = store.repo_lock(root)
    if not lock.acquire(timeout=gate.LOCK_WAIT):
        print("Another session is testing this repo — try again shortly")
        return 2
    try:
        result = manifest.verify(root, _load_json(args.spec), args.test_cmd, args.budget)
    finally:
        lock.release()
    print(f"mutation-gate verify: {result['verdict']}" + (f" — {result['reason']}" if result.get("reason") else ""))
    for key in ("clean", "mutant"):
        if key in result:
            print(f"  {key}: {result[key]}")
    if "siblings_total" in result:
        print(f"  siblings killed: {result['siblings_killed']}/{result['siblings_total']}")
    for s in result.get("skipped", []):
        print(f"  skipped sibling `{s['find']}`: {s['reason']}")
    if result.get("output"):
        print(result["output"])
    return {"accepted": 0, "rejected": 1}.get(result["verdict"], 2)


def _mutant_id(text):
    if not re.fullmatch(r"[0-9a-f]{8}", text):
        raise argparse.ArgumentTypeError("a mutant id is 8 hex digits")
    return text


def _threshold(text):
    n = int(text)
    if not 0 <= n <= 100:
        raise argparse.ArgumentTypeError("0~100")
    return n


def main(argv=None):
    parser = argparse.ArgumentParser(prog="mutation-gate", description="Mutation testing for Claude Code")
    sub = parser.add_subparsers(dest="cmd", required=True)
    hook = sub.add_parser("hook", help="called by Claude Code hooks; do not run by hand")
    hook.add_argument("event", choices=sorted(HOOKS))
    test = sub.add_parser("test", help="mutation-test whole source files (default: the uncommitted ones)")
    test.add_argument("paths", nargs="*")
    test.add_argument("--budget", type=int, default=540, help="maximum run time in seconds")
    mutate = sub.add_parser("mutate", help="run mutations written as find/replace edits (LLM mode, any language)")
    mutate.add_argument("manifest")
    mutate.add_argument("--test-cmd", help="test command; default: detected from the project")
    mutate.add_argument("--budget", type=int, default=540, help="maximum run time in seconds")
    verify = sub.add_parser("verify", help="check a new test: passes clean, fails on the mutant, kills a sibling")
    verify.add_argument("spec")
    verify.add_argument("--test-cmd", help="command that runs only the new test")
    verify.add_argument("--budget", type=int, default=540, help="maximum run time in seconds")
    sub.add_parser("restore", help="put back files a killed mutate/verify run left mutated")
    sub.add_parser("status", help="settings and the current repo's state")
    sub.add_parser("last", help="details of the last result for the current repo")
    allow = sub.add_parser("allow", help="accept an equivalent mutant so it no longer counts")
    allow.add_argument("id", type=_mutant_id)
    allow.add_argument("reason", nargs="*")
    disallow = sub.add_parser("disallow", help="count an accepted mutant again")
    disallow.add_argument("id", type=_mutant_id)
    sub.add_parser("on", help="turn the end-of-turn report on for the current repo")
    sub.add_parser("off", help="turn the end-of-turn report off for the current repo")
    threshold = sub.add_parser("threshold", help="passing score (0-100)")
    threshold.add_argument("value", type=_threshold)
    args = parser.parse_args(argv)

    if args.cmd == "hook":
        return _hook(args.event)
    if args.cmd == "test":
        return _test(args)
    if args.cmd == "mutate":
        return _mutate(args)
    if args.cmd == "verify":
        return _verify(args)
    if args.cmd == "restore":
        restored = manifest.restore_all()
        print("\n".join(f"restored {p}" for p in restored) or "nothing to restore")
        return 0
    if args.cmd == "status":
        _status(args)
    elif args.cmd == "last":
        _last(args)
    elif args.cmd == "allow":
        store.allow(_project(), args.id, " ".join(args.reason))
        print(f"allowed: {args.id}")
    elif args.cmd == "disallow":
        store.disallow(_project(), args.id)
        print(f"no longer allowed: {args.id}")
    elif args.cmd in ("on", "off"):
        root = _project()
        store.set_enabled(root, args.cmd == "on")
        print(f"{root}: {args.cmd}")
        if args.cmd == "on":
            found = [t for t in gate.TOOL_PATHS if (Path(root) / t).exists()]
            found += [name for name, dirs in USER_TOOLS if tools.find(name, dirs)]
            print(f"installed tools: {', '.join(found)}" if found else
                  "no mutation tool installed yet — `mutation-gate test` prints the install command for each language")
    elif args.cmd == "threshold":
        store.update_config(threshold=args.value)
        print(f"threshold {args.value}%")
    return 0
