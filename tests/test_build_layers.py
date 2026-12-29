"""The Build pages are drawn from services; the page code reads the form, calls in and renders.

    app/services/build_page.py    the one set of figures every Build step shares, and what each adds
    app/services/build_parts.py   build order, job sheet, tree view, shopping and price lists
    app/services/tool_pages.py    Reactions, Window and Finder
    app/services/background.py    lookups a page starts and does not wait for

This holds the line: those modules know nothing of a request, and the route modules keep no
figure-making helper of their own (a plain function there is a route or a small form helper)."""
import ast
import re
from pathlib import Path

APP = Path(__file__).parent.parent / "app"
MODEL = ("build_page", "build_parts", "tool_pages", "background")
# plain functions a route module may keep: redirects, form reading, thin calls into a service
ALLOWED = {
    "web/routes/planner.py": {"_remember_referer", "_back", "_build_page", "build_ctx", "_step_for", "_current", "_f", "_end_build"},
    "web/routes/workspace.py": {"step_of", "_on_screen"},
    "web/routes/manufacturing/_common.py": {"bind_owner", "_back", "_int", "_float", "_split_days", "_units", "too_big", "_isk_amount"},
    "web/routes/manufacturing/rows.py": set(),
    "web/routes/manufacturing/planning.py": set(), "web/routes/manufacturing/projects.py": set(),
    "web/routes/manufacturing/settings.py": set(), "web/routes/manufacturing/page.py": set(),
}


def test_the_build_models_know_nothing_of_a_request():
    for name in MODEL:
        src = (APP / "services" / f"{name}.py").read_text()
        assert not re.search(r"^\s*(from|import) (fastapi|starlette|app\.web|app\.security)\b", src, re.M), name
        assert "request" not in {a.arg for n in ast.walk(ast.parse(src)) if isinstance(n, ast.FunctionDef) for a in n.args.args}, name


def test_the_page_code_keeps_no_figure_making_helper():
    for rel, allowed in ALLOWED.items():
        tree = ast.parse((APP / rel).read_text())
        plain = {n.name for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and not n.decorator_list}
        assert plain <= allowed, f"{rel}: {sorted(plain - allowed)} belong in a service (or on the list above, if they only read a form)"
        for n in tree.body:
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and not n.decorator_list:
                assert n.end_lineno - n.lineno < 25, f"{rel}: {n.name} is too long for page code"
