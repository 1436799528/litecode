"""Workspace targets: this PC, Google Drive/Colab cloud, GitHub clones.

Claude Code works in whatever directory you launch it from; LiteCode
additionally lets you switch at runtime (``/workspace``, ``--workspace``,
Web UI) between:

* any local folder on this PC (typed path, ``~/projects/foo``…),
* cloud folders — Google Drive on the PC, or Colab's Drive mount
  (``/content/drive/MyDrive``) when running inside a Colab T4,
* a GitHub repo cloned into ``~/litecode-workspaces/<repo>``.

Switching reloads that workspace's skills + custom providers and
resets the conversation (a new workspace = a new session, like
launching Claude Code in a new directory).
"""
from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

_GIT_URL_RE = re.compile(
    r"^(https://(www\.)?(github\.com|gitlab\.com|bitbucket\.org)/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+(\.git)?"
    r"|git@(github\.com|gitlab\.com|bitbucket\.org):[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+(\.git)?)$")


def _drive_candidates() -> list[Path]:
    home = Path.home()
    candidates: list[Path] = []
    env_drive = os.environ.get("GOOGLE_DRIVE_PATH")
    if env_drive:
        candidates.append(Path(env_drive).expanduser())
    candidates.append(Path("/content/drive/MyDrive"))  # Colab mount
    candidates += [home / "Google Drive" / "My Drive",
                   home / "Google Drive",
                   home / "My Drive"]
    if os.name == "nt":  # Drive for Desktop on Windows (often G:\\My Drive)
        candidates += [Path(f"{letter}:/My Drive") for letter in "GHIJ"]
    cloud_storage = home / "Library" / "CloudStorage"  # macOS Drive fs
    if cloud_storage.is_dir():
        candidates += sorted(cloud_storage.glob("GoogleDrive-*/My Drive"))
    seen: set[str] = set()
    unique: list[Path] = []
    for cand in candidates:
        key = str(cand)
        if key not in seen:
            seen.add(key)
            unique.append(cand)
    return unique


def drive_folder_candidates() -> list[dict]:
    """Known Google Drive locations + whether each exists on this machine."""
    labels = {
        "/content/drive/MyDrive": "Colab Drive mount (/content/drive/MyDrive)",
    }
    out = []
    for cand in _drive_candidates():
        out.append({
            "label": labels.get(str(cand), f"Google Drive — {cand}"),
            "path": str(cand),
            "exists": cand.is_dir(),
        })
    return out


def detect_drive_folder() -> dict | None:
    """First existing synced-Drive/Colab folder, preferring its LiteCode subfolder."""
    for cand in _drive_candidates():
        if cand.is_dir():
            workspace_path = cand / "LiteCode" if (cand / "LiteCode").is_dir() else cand
            return {"label": "Google Drive", "path": str(cand),
                    "workspace_path": str(workspace_path), "exists": True}
    return None


_BROWSE_JUNK_DIRS = {"node_modules", "__pycache__", ".git"}
_BROWSE_FILE_EXTS = {
    ".txt", ".md", ".markdown", ".py", ".js", ".jsx", ".ts", ".tsx",
    ".json", ".html", ".htm", ".css", ".csv", ".png", ".jpg", ".jpeg",
    ".gif", ".webp", ".svg", ".pdf", ".zip", ".blend", ".fbx", ".obj",
    ".glb", ".mp3", ".wav", ".mp4",
}


def browse_directory(path: str = "", include_files: bool = False,
                     workspace: str | Path | None = None) -> dict:
    """List subfolders (and optionally attachable files) for a picker UI.

    Used by the Web UI folder/file picker and the CLI ``/browse``-style
    flows. On the user's own PC this browses their real folders; in a
    hosted preview it browses the server's filesystem.
    """
    raw = str(path or "").strip() or (str(workspace) if workspace else str(Path.home()))
    target = Path(raw).expanduser()
    if not target.is_absolute():
        target = Path.cwd() / target
    target = target.resolve()
    if target.is_file():
        target = target.parent
    if not target.exists():
        raise ValueError(f"folder does not exist: {target}")
    if not target.is_dir():
        raise ValueError(f"not a folder: {target}")
    dirs: list[dict] = []
    files: list[dict] = []
    try:
        entries = sorted(os.scandir(target), key=lambda e: e.name.lower())
    except OSError as exc:
        raise ValueError(f"cannot list folder {target}: {exc}") from exc
    for entry in entries:
        if entry.name.startswith(".") or entry.name in _BROWSE_JUNK_DIRS:
            continue
        try:
            if entry.is_dir(follow_symlinks=False):
                if len(dirs) < 250:
                    dirs.append({"name": entry.name, "path": str(Path(target) / entry.name)})
            elif include_files and entry.is_file(follow_symlinks=False):
                suffix = Path(entry.name).suffix.lower()
                if suffix in _BROWSE_FILE_EXTS and len(files) < 250:
                    try:
                        size = entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        size = 0
                    files.append({"name": entry.name,
                                  "path": str(Path(target) / entry.name),
                                  "size": size})
        except OSError:
            continue
    parent = target.parent
    return {
        "path": str(target),
        "parent": str(parent) if parent != target else "",
        "dirs": dirs,
        "files": files,
        "presets": workspace_presets(),
    }


def workspace_presets() -> list[dict]:
    """Known workspace locations with existence flags (for UIs/menus)."""
    home = Path.home()
    presets = [
        {"id": "pc-home", "label": "This PC · home", "kind": "pc",
         "path": str(home)},
        {"id": "pc-projects", "label": "This PC · ~/projects", "kind": "pc",
         "path": str(home / "projects")},
        {"id": "cloud-colab", "label": "Cloud · Colab Drive (/content/drive/MyDrive)",
         "kind": "cloud", "path": "/content/drive/MyDrive"},
        {"id": "cloud-drive", "label": "Cloud · Google Drive (synced folder)",
         "kind": "cloud", "path": ""},
        {"id": "github-workspaces", "label": "GitHub clones (~/litecode-workspaces)",
         "kind": "cloud", "path": str(Path.home() / "litecode-workspaces")},
    ]
    drive = next((p for p in _drive_candidates() if p.is_dir()), None)
    for preset in presets:
        if preset["id"] == "cloud-drive" and drive is not None:
            preset["path"] = str(drive)
        preset["exists"] = bool(preset["path"]) and Path(preset["path"]).is_dir()
    return presets


def resolve_workspace_path(target: str, create: bool = False) -> Path:
    """Resolve a typed target ('cloud', 'drive', a path…) to a directory."""
    text = (target or "").strip()
    if not text:
        raise ValueError("workspace path is empty")
    lowered = text.lower()
    if lowered in ("cloud", "colab", "cloud:colab"):
        path = Path("/content/drive/MyDrive")
        if not path.is_dir():
            raise ValueError(
                "Colab Drive (/content/drive/MyDrive) not found here — that "
                "mount only exists inside a Google Colab runtime. Locally, "
                "use a synced Google Drive folder or a GitHub clone.")
        return path
    if lowered in ("drive", "cloud:drive", "google-drive"):
        for candidate in _drive_candidates():
            if candidate.is_dir():
                return candidate
        raise ValueError(
            "No synced Google Drive folder found (looked in ~/Google Drive, "
            "~/My Drive, /content/drive/MyDrive). Install Google Drive for "
            "desktop, or use /workspace clone <github-url> instead.")
    path = Path(text).expanduser()
    if not path.is_absolute():
        path = Path.cwd() / path
    path = path.resolve()
    if not path.exists():
        if create:
            path.mkdir(parents=True, exist_ok=True)
        else:
            raise ValueError(f"workspace does not exist: {path} "
                             "(use /workspace new <path> to create it)")
    if not path.is_dir():
        raise ValueError(f"workspace is not a directory: {path}")
    return path


def memory_path(workspace: str | Path) -> Path:
    """Project memory file (Claude Code's ``CLAUDE.md`` equivalent)."""
    return Path(workspace) / "CLAUDE.md"


def read_workspace_memory(workspace: str | Path) -> str:
    path = memory_path(workspace)
    if not path.is_file():
        return ""
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def append_workspace_memory(workspace: str | Path, note: str) -> Path:
    """Append one note bullet to CLAUDE.md (the ``#`` quick-memory gesture)."""
    text = str(note or "").strip().lstrip("#").strip()
    text = text.lstrip("-• ").strip()
    if not text:
        raise ValueError("memory note is empty")
    path = memory_path(workspace)
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        path.write_text("# Project memory\n", encoding="utf-8")
    with path.open("a", encoding="utf-8") as fh:
        fh.write(f"- {text}\n")
    return path


_MENTION_JUNK_DIRS = {"node_modules", "__pycache__", ".git", ".litecode", ".venv", "venv"}


def search_workspace_files(workspace: str | Path, query: str = "",
                           limit: int = 40) -> list[dict]:
    """Fast relative file list for ``@`` mentions in the Web UI/CLI."""
    root = Path(workspace)
    if not root.is_dir():
        return []
    needle = str(query or "").strip().lower()
    out: list[dict] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(
            d for d in dirnames
            if d not in _MENTION_JUNK_DIRS and not d.startswith("."))
        for fname in filenames:
            if fname.startswith("."):
                continue
            full = Path(dirpath) / fname
            rel = full.relative_to(root).as_posix()
            if needle and needle not in rel.lower():
                continue
            try:
                size = full.stat().st_size
            except OSError:
                size = 0
            out.append({"path": rel, "name": fname, "size": size})
            if len(out) >= max(1, int(limit)) * 4:
                break
        if len(out) >= max(1, int(limit)) * 4:
            break
    out.sort(key=lambda f: (0 if not needle else f["path"].lower().find(needle),
                            len(f["path"]), f["path"].lower()))
    return out[:max(1, int(limit))]


def safe_workspace_path(workspace: str | Path, rel: str | Path) -> Path:
    """Resolve ``rel`` inside the workspace, refusing escapes (editor/files API)."""
    root = Path(workspace).resolve()
    candidate = Path(str(rel or ".")).expanduser()
    if not candidate.is_absolute():
        candidate = root / candidate
    candidate = candidate.resolve()
    try:
        candidate.relative_to(root)
    except ValueError as exc:
        raise ValueError(f"path escapes the workspace: {rel!r}") from exc
    return candidate


_TREE_JUNK_DIRS = {"node_modules", "__pycache__", ".git", ".litecode", ".venv", "venv", "dist", "build"}


def project_tree(workspace: str | Path, max_depth: int = 6,
                 max_nodes: int = 600) -> dict:
    """Nested file tree for the explorer (dirs first, junk/hidden pruned)."""
    root = Path(workspace).resolve()
    counter = {"n": 0}

    def build(directory: Path, rel: str, depth: int) -> dict:
        node = {"name": directory.name or str(directory), "path": rel,
                "type": "dir", "children": []}
        if depth >= max_depth or counter["n"] > max_nodes:
            return node
        try:
            entries = sorted(os.scandir(directory),
                             key=lambda e: (not e.is_dir(follow_symlinks=False),
                                            e.name.lower()))
        except OSError:
            return node
        for entry in entries:
            if counter["n"] > max_nodes:
                break
            if entry.name.startswith(".") or entry.name in _TREE_JUNK_DIRS:
                continue
            child_rel = f"{rel}/{entry.name}" if rel else entry.name
            try:
                is_dir = entry.is_dir(follow_symlinks=False)
            except OSError:
                continue
            counter["n"] += 1
            if is_dir:
                node["children"].append(
                    build(Path(directory) / entry.name, child_rel, depth + 1))
            else:
                node["children"].append({
                    "name": entry.name, "path": child_rel, "type": "file",
                    "size": _entry_size(entry),
                })
        return node

    return {"root": str(root), **build(root, "", 0)}


def _entry_size(entry) -> int:
    try:
        return entry.stat(follow_symlinks=False).st_size
    except OSError:
        return 0


def _run_git(args: list[str], timeout: int) -> subprocess.CompletedProcess:
    return subprocess.run(args, capture_output=True, text=True, timeout=timeout)


def clone_github_workspace(url: str) -> Path:
    """Clone (or fast-forward pull) a GitHub/GitLab/Bitbucket repo workspace."""
    url = (url or "").strip()
    if not _GIT_URL_RE.match(url):
        raise ValueError(
            "clone URL must look like https://github.com/<owner>/<repo> "
            "(GitHub/GitLab/Bitbucket https or git@… ssh form)")
    repo_name = url.rstrip("/").split("/")[-1].split(":")[-1]
    if repo_name.endswith(".git"):
        repo_name = repo_name[:-4]
    repo_name = re.sub(r"[^A-Za-z0-9_.-]", "-", repo_name).strip(".") or "repo"
    parent = Path(os.environ.get("LITECODE_WORKSPACES_DIR")
                  or Path.home() / "litecode-workspaces").expanduser()
    dest = parent / repo_name
    try:
        if dest.is_dir() and (dest / ".git").exists():
            proc = _run_git(["git", "-C", str(dest), "pull", "--ff-only"], timeout=120)
            if proc.returncode != 0:
                raise ValueError(f"git pull failed in existing workspace {dest}")
            return dest
        if dest.exists():
            raise ValueError(f"destination already exists and is not a git clone: {dest}")
        parent.mkdir(parents=True, exist_ok=True)
        proc = _run_git(["git", "clone", "--depth", "1", url, str(dest)], timeout=180)
    except subprocess.TimeoutExpired as exc:
        raise ValueError("git clone timed out after 180s") from exc
    except OSError as exc:
        raise ValueError(f"cannot run git ({type(exc).__name__}: {exc}) — "
                         "install git or clone manually, then /workspace <path>") from exc
    if proc.returncode != 0:
        tail = (proc.stderr or proc.stdout or "").strip().splitlines()
        detail = tail[-1] if tail else "unknown error"
        raise ValueError(f"git clone failed: {detail[:300]}")
    return dest
