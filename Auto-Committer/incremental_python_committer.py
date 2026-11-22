#!/usr/bin/env python3
"""Create Conventional Commits for Python files without editing the working tree.

By default this command *only previews* newly added, untracked Python files. Use
--apply after reviewing the plan. Only standard-library modules and Git are used.

Each file is represented in Git objects as a sequence of byte-exact partial
snapshots: header, imports, global setup, entry-point guard, and individual
functions/methods. A temporary Git index makes these commits without rewriting
or renaming any original source file. At the end a single compare-and-swap moves
the current branch, and the real index is synchronized with the new commit.
"""

from __future__ import annotations

import argparse
import ast
import dataclasses
from collections import Counter
import hashlib
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
from typing import Sequence


@dataclasses.dataclass(frozen=True)
class Step:
    group: str
    message: str
    contents: bytes


@dataclasses.dataclass(frozen=True)
class FilePlan:
    path: str
    source: bytes
    mode: str
    steps: tuple[Step, ...]


def git(root: Path, *args: str, input_data: bytes | None = None,
        env: dict[str, str] | None = None) -> bytes:
    """Run a Git command without shell interpretation, preserving raw output."""
    result = subprocess.run(
        ["git", "-C", str(root), *args], input=input_data,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, check=False,
    )
    if result.returncode:
        message = result.stderr.decode("utf-8", "replace").strip()
        raise RuntimeError(f"git {' '.join(args[:3])} failed: {message}")
    return result.stdout


def git_ok(root: Path, *args: str) -> bool:
    return subprocess.run(["git", "-C", str(root), *args],
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0


def node_start(node: ast.AST) -> int:
    start = node.lineno  # type: ignore[attr-defined]
    for decorator in getattr(node, "decorator_list", ()):
        start = min(start, decorator.lineno)
    return start


def is_docstring(node: ast.AST) -> bool:
    return isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str)


def is_main_guard(node: ast.AST) -> bool:
    if not isinstance(node, ast.If):
        return False
    test = node.test
    if not isinstance(test, ast.Compare) or len(test.ops) != 1 or not isinstance(test.ops[0], ast.Eq) or len(test.comparators) != 1:
        return False
    a, b = test.left, test.comparators[0]
    return ((isinstance(a, ast.Name) and a.id == "__name__" and isinstance(b, ast.Constant) and b.value == "__main__")
            or (isinstance(b, ast.Name) and b.id == "__name__" and isinstance(a, ast.Constant) and a.value == "__main__"))


def scope_for(path: str) -> str:
    p = Path(path)
    base = p.stem
    if base in ("__init__", "__main__"):
        base = f"{p.parent.name}-{base.strip('_')}"
    scope = re.sub(r"[^a-z0-9-]+", "-", base.lower().replace("_", "-"))
    return (scope.strip("-") or "python")[:48]


def plan_file(path: str, content: bytes, mode: str) -> FilePlan:
    """Partition every source line exactly once using the AST.

    Nested functions stay inside their enclosing function; methods of top-level
    and nested classes are each committed independently.
    """
    try:
        tree = ast.parse(content, filename=path)
    except (SyntaxError, UnicodeError, ValueError) as exc:
        raise ValueError(f"{path}: unable to parse source safely: {exc}") from exc

    if not content:
        scope = scope_for(path)
        verb = "test" if (path.startswith("tests/") or Path(path).name.startswith("test_")) else "feat"
        return FilePlan(path, content, mode,
                        (Step("header", f"{verb}({scope}): add empty Python module", b""),))

    lines = content.splitlines(keepends=True)
    owners: list[str | None] = [None] * len(lines)
    funcs: list[tuple[str, str, int]] = []  # (owner identifier, qualified name, source line)
    counter = 0

    def mark(start: int, end: int, owner: str) -> None:
        if not (1 <= start <= end <= len(lines)):
            raise ValueError(f"{path}: bad AST span {start}..{end}")
        for lineno in range(start - 1, end):
            if owners[lineno] is not None:
                raise ValueError(f"{path}: conflicting AST ranges on line {lineno + 1}")
            owners[lineno] = owner

    def new_function(node: ast.AST, qualname: str) -> str:
        nonlocal counter
        counter += 1
        owner = f"func-{counter}"
        funcs.append((owner, qualname, node_start(node)))
        mark(node_start(node), node.end_lineno, owner)  # type: ignore[attr-defined]
        return owner

    def walk_class(node: ast.ClassDef, prefix: str) -> None:
        start = node_start(node)
        first_body_line = min(node_start(child) for child in node.body)
        if first_body_line <= start:
            # `class C: pass` and other single-line suites are indivisible.
            mark(start, node.end_lineno, "macros")
            return
        for child in node.body:
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                new_function(child, f"{prefix}.{child.name}")
            elif isinstance(child, ast.ClassDef):
                walk_class(child, f"{prefix}.{child.name}")
            else:
                mark(node_start(child), child.end_lineno, "macros")  # type: ignore[attr-defined]
        # A class definition without a statement in the same commit would be
        # invalid Python. Attach its header to the earliest available *macros*
        # statement, or else the first direct/nested method's commit.
        body_owners = [item for item in owners[first_body_line - 1:node.end_lineno]
                       if item is not None]
        header_owner = "macros" if "macros" in body_owners else next(iter(body_owners), None)
        if header_owner is None:
            raise ValueError(f"{path}: empty or unsupported class at line {start}")
        mark(start, first_body_line - 1, header_owner)

    for index, node in enumerate(tree.body):
        if index == 0 and is_docstring(node):
            mark(node_start(node), node.end_lineno, "header")  # type: ignore[attr-defined]
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            mark(node_start(node), node.end_lineno, "imports")  # type: ignore[attr-defined]
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            new_function(node, node.name)
        elif isinstance(node, ast.ClassDef):
            walk_class(node, node.name)
        elif isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            mark(node_start(node), node.end_lineno, "macros")  # type: ignore[attr-defined]
        elif is_main_guard(node):
            mark(node_start(node), node.end_lineno, "entry")  # type: ignore[attr-defined]
        else:
            mark(node_start(node), node.end_lineno, "setup")  # type: ignore[attr-defined]

    # Keep all comments, blank lines, indentation and original line endings.
    # Leading trivia is header; subsequent trivia belongs to the next node.
    first_owned = next((i for i, x in enumerate(owners) if x is not None), len(lines))
    for i in range(first_owned):
        owners[i] = "header"
    next_owner: str | None = None
    for i in range(len(lines) - 1, first_owned - 1, -1):
        if owners[i] is not None:
            next_owner = owners[i]
        else:
            if next_owner is None:
                # Trailing trivia stays with last stage rather than creating an
                # unrelated final formatting-only commit.
                next_owner = next((value for value in reversed(owners[:i]) if value is not None), "header")
            owners[i] = next_owner
    assert all(x is not None for x in owners)

    scope = scope_for(path)
    verb = "test" if (path.startswith("tests/") or Path(path).name.startswith("test_")) else "feat"
    labels = [
        ("header", f"{verb}({scope}): add module header"),
        ("imports", f"{verb}({scope}): add imports"),
        ("macros", f"{verb}({scope}): define constants and class scaffolding"),
        ("setup", f"{verb}({scope}): add module-level setup"),
        ("entry", f"{verb}({scope}): add entry-point boilerplate"),
    ]
    frequency = Counter(name for _, name, _ in funcs)
    for ident, qualname, line in funcs:
        kind = "method" if "." in qualname else "function"
        suffix = f" (line {line})" if frequency[qualname] > 1 else ""
        labels.append((ident, f"{verb}({scope}): implement {qualname} {kind}{suffix}"))

    previous = b""
    active: set[str] = set()
    steps: list[Step] = []
    for owner, message in labels:
        if owner not in owners:
            continue
        active.add(owner)
        snapshot = b"".join(line for line, assigned in zip(lines, owners) if assigned in active)
        if snapshot == previous:
            continue
        try:
            ast.parse(snapshot, filename=path)
        except (SyntaxError, UnicodeError, ValueError) as exc:
            raise ValueError(f"{path}: intermediate commit {message!r} would be invalid Python: {exc}") from exc
        steps.append(Step(owner, message, snapshot))
        previous = snapshot

    if previous != content:
        raise AssertionError(f"{path}: final snapshot differs from original source")
    if content and not steps:
        raise AssertionError(f"{path}: source has no commits")
    return FilePlan(path, content, mode, tuple(steps))


def find_untracked_python(root: Path, choices: Sequence[str]) -> list[str]:
    raw = git(root, "ls-files", "--others", "--exclude-standard", "-z")
    names = sorted(os.fsdecode(x) for x in raw.split(b"\0") if x)
    filtered: list[str] = []
    for name in names:
        if not name.endswith(".py"):
            continue
        if choices:
            if not any(name == c.rstrip("/") or name.startswith(c.rstrip("/") + "/") for c in choices):
                continue
        filtered.append(name)
    return filtered


def check_preconditions(root: Path, ref: str) -> None:
    # Do not touch a repository with staged or unstaged *tracked* changes.
    if not git_ok(root, "diff", "--quiet", "--exit-code") or not git_ok(root, "diff", "--cached", "--quiet", "--exit-code"):
        raise RuntimeError("Tracked changes are present (staged or unstaged). Commit/stash them first; source files will not be altered.")
    if not git_ok(root, "diff", "--quiet", "--exit-code", "HEAD", "--"):
        raise RuntimeError("Tracked working tree differs from HEAD")
    for marker in ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-merge", "rebase-apply"):
        marker_path = git(root, "rev-parse", "--git-path", marker).decode().strip()
        p = Path(marker_path)
        if not p.is_absolute():
            p = root / p
        if p.exists():
            raise RuntimeError(f"Git operation in progress: {marker}")
    if not ref.startswith("refs/heads/"):
        raise RuntimeError("A named local branch is required; detached HEAD is not supported")
    # git commit-tree uses the user's configured identity, just like git commit.
    git(root, "var", "GIT_AUTHOR_IDENT")
    git(root, "var", "GIT_COMMITTER_IDENT")


def ensure_files_unchanged(root: Path, plans: Sequence[FilePlan]) -> None:
    for plan in plans:
        path = root / plan.path
        if path.is_symlink() or not path.is_file():
            raise RuntimeError(f"File was removed or replaced: {plan.path}")
        if path.read_bytes() != plan.source:
            raise RuntimeError(f"File changed since planning: {plan.path}")
        executable = bool(path.stat().st_mode & stat.S_IXUSR)
        if ("100755" if executable else "100644") != plan.mode:
            raise RuntimeError(f"File permissions changed since planning: {plan.path}")


def run(root: Path, plans: Sequence[FilePlan], start_head: str, ref: str) -> str:
    """Create *unreferenced* commits, then update the branch once at the end."""
    with tempfile.TemporaryDirectory(prefix="python-committer-") as temporary:
        env = os.environ.copy()
        env["GIT_INDEX_FILE"] = str(Path(temporary) / "index")
        git(root, "read-tree", start_head, env=env)
        parent = start_head
        num = 0
        for fp in plans:
            for step in fp.steps:
                ensure_files_unchanged(root, plans)
                blob = git(root, "hash-object", "-w", "--stdin", input_data=step.contents, env=env).decode().strip()
                git(root, "update-index", "--add", "--cacheinfo", fp.mode, blob, fp.path, env=env)
                new_tree = git(root, "write-tree", env=env).decode().strip()
                parent = git(root, "commit-tree", new_tree, "-p", parent, "-m", step.message, env=env).decode().strip()
                num += 1
                print(f"[{num:03d}] {parent[:12]} {step.message}", flush=True)

        # Verify *every* candidate blob and path before changing the branch.
        for fp in plans:
            expected = hashlib.sha1(b"blob " + str(len(fp.source)).encode() + b"\0" + fp.source).hexdigest()
            actual = git(root, "rev-parse", f"{parent}:{fp.path}").decode().strip()
            if expected != actual:
                raise AssertionError(f"Final committed blob mismatch: {fp.path}")
        final_tree = git(root, "rev-parse", f"{parent}^{{tree}}").decode().strip()
        temp_tree = git(root, "write-tree", env=env).decode().strip()
        if final_tree != temp_tree:
            raise AssertionError("Final history tree is inconsistent with temporary index")
        ensure_files_unchanged(root, plans)
        check_preconditions(root, ref)
        current_ref = git(root, "rev-parse", "HEAD").decode().strip()
        if current_ref != start_head:
            raise RuntimeError("HEAD moved during processing. Branch not updated.")

        # Atomic compare-and-swap (old SHA is an expected value, not --force).
        git(root, "update-ref", "-m", "incremental Python commit series", ref, parent, start_head)
        try:
            # Updates the *real index*, not the working tree. No source files
            # are ever rewritten by this script.
            git(root, "read-tree", parent)
        except Exception:
            print("WARNING: Branch moved but index update failed. Safest recovery: git reset --mixed HEAD", file=sys.stderr)
            raise
        print(f"Created {num} local commits. HEAD is now {parent[:12]}.")
        return parent


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--repo", type=Path, default=Path.cwd(), help="Git repository to process (default: current directory)")
    parser.add_argument("--paths", nargs="*", default=[], metavar="PATH", help="Limit to these repo-relative files/directories; default: all untracked Python files")
    parser.add_argument("--apply", action="store_true", help="Create local commits (default: preview only)")
    parser.add_argument("--push", action="store_true", help="Push current branch after successful --apply (never force)")
    args = parser.parse_args(argv)
    try:
        root = Path(git(args.repo.resolve(), "rev-parse", "--show-toplevel").decode().strip()).resolve()
        if root != args.repo.resolve():
            print(f"Repository root: {root}")
        ref = git(root, "symbolic-ref", "-q", "HEAD").decode().strip()
        old_head = git(root, "rev-parse", "HEAD").decode().strip()
        check_preconditions(root, ref)
        targets = find_untracked_python(root, args.paths)
        if not targets:
            print("No untracked .py files matched. Nothing to commit.")
            return 0
        plans: list[FilePlan] = []
        for name in targets:
            path = root / name
            if path.is_symlink() or not path.is_file():
                raise RuntimeError(f"Refusing symlink/non-file: {name}")
            mode = "100755" if path.stat().st_mode & stat.S_IXUSR else "100644"
            plans.append(plan_file(name, path.read_bytes(), mode))
        count = sum(len(fp.steps) for fp in plans)
        print(f"Branch: {ref} ({old_head[:12]})")
        print(f"Files: {len(plans)} | Planned local commits: {count}")
        for fp in plans:
            print(f"\n{fp.path} ({len(fp.source)} original bytes, {len(fp.steps)} commits):")
            for step in fp.steps:
                print(f"  - {step.message}")
        if not args.apply:
            if args.push:
                raise RuntimeError("--push requires --apply")
            print("\nDRY RUN: no files, index, branch, or remote changed. Use --apply after reviewing the plan.")
            return 0
        run(root, plans, old_head, ref)
        if args.push:
            # Explicit, non-force push. If rejected, local commits remain intact.
            branch = ref.removeprefix("refs/heads/")
            print(f"Pushing branch {branch} to origin...", flush=True)
            git(root, "push", "origin", f"{branch}:{branch}")
            print("Push successful.")
        status = git(root, "status", "--short").decode("utf-8", "replace")
        print("Final git status: " + (status.strip() or "clean"))
        return 0
    except (RuntimeError, OSError, ValueError, AssertionError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
