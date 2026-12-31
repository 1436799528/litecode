"""Plugin: push local work to GitHub (step 2 of the cloud-render flow).

Exposes ``git_push_changes(commit_message)``: stage everything, commit
(skipped cleanly when there is nothing to commit), push, and report the
commit hash + remote URL. Stdlib-only.
"""
from __future__ import annotations

import subprocess
from pathlib import Path


def _run(args: list[str], cwd: str | None = None, timeout: int = 120) -> tuple[int, str]:
    try:
        proc = subprocess.run(args, cwd=cwd, capture_output=True, text=True,
                              timeout=timeout)
        out = (proc.stdout + proc.stderr).strip()
        return proc.returncode, out
    except Exception as exc:
        return 1, f"{type(exc).__name__}: {exc}"


def git_push_changes(commit_message: str = "litecode: update") -> str:
    """Stage, commit and push all changes in the current git repo."""
    root_rc, root = _run(["git", "rev-parse", "--show-toplevel"])
    if root_rc != 0:
        return "ERROR: not inside a git repository (run `git init` and add a remote first)."
    repo = Path(root.splitlines()[0].strip())

    rc, out = _run(["git", "add", "-A"], cwd=str(repo))
    if rc != 0:
        return f"ERROR: git add failed:\n{out}"

    _, status = _run(["git", "status", "--porcelain"], cwd=str(repo))
    if status.strip():
        rc, out = _run(["git", "commit", "-m", commit_message], cwd=str(repo))
        if rc != 0:
            return f"ERROR: git commit failed:\n{out}"
    else:
        out = "nothing to commit — working tree clean"

    rc, push_out = _run(["git", "push"], cwd=str(repo), timeout=180)
    if rc != 0:
        return (f"ERROR: git push failed (commit is saved locally).\n{push_out}\n"
                "Hint: check the remote (`git remote -v`) and auth.")

    _, commit_hash = _run(["git", "rev-parse", "--short", "HEAD"], cwd=str(repo))
    _, remote = _run(["git", "config", "--get", "remote.origin.url"], cwd=str(repo))
    return (f"Pushed to GitHub.\nCommit: {commit_hash.strip() or 'unknown'}\n"
            f"Remote: {remote.strip() or '(none)'}\n{out}")


def register_tools():
    return [git_push_changes]
