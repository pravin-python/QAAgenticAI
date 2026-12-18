"""`ui/app.py` is a Streamlit script (no app-level tests run it), but this one regression is cheap to lock in
statically: the stage-flow strip (render_task_flow / render_catalogue_flow) must never be gated on the run folder
already existing on disk.

Why: the run folder is only created once the Context stage finishes (`run_dir()` runs at the end of
`run_task_context`, not at the start), so a run can be minutes into Context with no folder yet. A `if d.is_dir():`
guard around the strip call made it show nothing at all for that whole stretch, instead of "Context is running"
(seen live: a product-details run, 3+ minutes in, 20 researcher tool calls done, strip entirely blank). `task_flow`
and `catalogue_flow` already read every stage's file through `Path.exists()` / a guarded `read_json`, both of which
quietly report "not done" against a missing folder, so the guard was never needed for safety -- only for display,
and the wrong way around.
"""
from __future__ import annotations

import ast
from pathlib import Path

APP_SRC = (Path(__file__).resolve().parent.parent / "ui" / "app.py").read_text(encoding="utf-8")
TARGET_CALLS = {"render_task_flow", "render_catalogue_flow"}


def _calls_in(node: ast.AST):
    for n in ast.walk(node):
        if isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id in TARGET_CALLS:
            yield n


def test_stage_flow_strip_is_never_gated_on_the_run_folder_existing():
    tree = ast.parse(APP_SRC)
    offenders = []

    class Visitor(ast.NodeVisitor):
        def visit_If(self, node: ast.If) -> None:  # noqa: N802 - ast visitor naming
            test_src = ast.unparse(node.test)
            if "is_dir" in test_src:
                for stmt in node.body:
                    for call in _calls_in(stmt):
                        offenders.append((node.lineno, test_src, call.func.id))  # type: ignore[union-attr]
            self.generic_visit(node)

    Visitor().visit(tree)
    assert offenders == [], (
        "a render_task_flow / render_catalogue_flow call is gated behind an is_dir() check again: "
        f"{offenders} -- the run folder does not exist yet while Context is still running, so this hides the "
        "stage flow for the first few minutes of every run instead of showing Context as current"
    )


def test_stage_flow_calls_still_present():
    """Guards the test above against a rename/removal silently making it vacuously pass (0 offenders because there
    are 0 calls left to check)."""
    tree = ast.parse(APP_SRC)
    n_calls = sum(1 for node in ast.walk(tree) for _ in _calls_in(node))
    assert n_calls >= 4  # Tasks, Cases (task + catalogue), Catalogue
