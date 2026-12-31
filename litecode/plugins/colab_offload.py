"""Plugin: prepare a Google Colab (free T4) render instead of rendering
locally on a weak laptop.

``prepare_colab_render(entry_file, composition_id, output_name)``:

* writes ``render_colab.ipynb`` in the current directory (seeded from
  ``templates/render_colab.ipynb`` on first use) with a CONFIG cell set
  to the exact requested parameters, and
* returns the exact one-line Colab command that renders straight to
  ``/content/drive/MyDrive/roblox-renders/<output_name>``.

Inside Colab the same litecode.py detects the T4 via nvidia-smi and
unlocks full GPU rendering automatically. Stdlib-only.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

DRIVE_OUT_DIR = "/content/drive/MyDrive/roblox-renders"
_PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _find_template() -> Path | None:
    for candidate in (_PROJECT_ROOT / "templates" / "render_colab.ipynb",
                      Path.cwd() / "templates" / "render_colab.ipynb"):
        if candidate.is_file():
            return candidate
    return None


def _config_cell(entry_file: str, composition_id: str, output_name: str) -> dict:
    source = [
        "# >>> LiteCode render config (written by colab_offload plugin) <<<\n",
        f"ENTRY_FILE = {entry_file!r}\n",
        f"COMPOSITION_ID = {composition_id!r}\n",
        f"OUTPUT_NAME = {output_name!r}\n",
        f"OUTPUT_PATH = {DRIVE_OUT_DIR + '/' + output_name!r}\n",
    ]
    return {"cell_type": "code", "execution_count": None, "metadata": {},
            "outputs": [], "source": source}


def _upsert_config_cell(notebook: dict, entry_file, composition_id, output_name) -> dict:
    """Replace the plugin-managed CONFIG cell, or insert one after the
    first markdown cell. Re-running the plugin updates in place."""
    cells = notebook.setdefault("cells", [])
    marker = "LiteCode render config"
    for idx, cell in enumerate(cells):
        src = "".join(cell.get("source", []))
        if marker in src:
            cells[idx] = _config_cell(entry_file, composition_id, output_name)
            return notebook
    insert_at = 1 if cells and cells[0].get("cell_type") == "markdown" else 0
    cells.insert(insert_at, _config_cell(entry_file, composition_id, output_name))
    return notebook


def prepare_colab_render(entry_file: str, composition_id: str, output_name: str) -> str:
    """Point render_colab.ipynb at a composition and return the Colab command."""
    local_notebook = Path.cwd() / "render_colab.ipynb"
    template = _find_template()
    if local_notebook.is_file():
        notebook = json.loads(local_notebook.read_text(encoding="utf-8"))
        target = local_notebook
    elif template is not None:
        notebook = json.loads(template.read_text(encoding="utf-8"))
        target = local_notebook
    else:
        notebook = {"cells": [], "metadata": {}, "nbformat": 4, "nbformat_minor": 5}
        target = local_notebook

    notebook = _upsert_config_cell(notebook, entry_file, composition_id, output_name)
    try:
        target.write_text(json.dumps(notebook, indent=1), encoding="utf-8")
    except OSError as exc:
        return f"ERROR: cannot write {target}: {exc}"

    safe_output = output_name.strip().lstrip("/")
    safe_output = re.sub(r".*roblox-renders/", "", safe_output)  # avoid nested dupes
    colab_command = (
        f"npx remotion render {entry_file} {composition_id} "
        f"{DRIVE_OUT_DIR}/{safe_output} --gl=angle"
    )
    return (
        f"Prepared {target} (entry={entry_file!r}, composition={composition_id!r}, "
        f"output={safe_output!r}).\n"
        "Upload this notebook (or the repo) to Google Colab with a T4 GPU "
        "runtime, run all cells, then:\n"
        f"COLAB_COMMAND: {colab_command}"
    )


def register_tools():
    return [prepare_colab_render]
