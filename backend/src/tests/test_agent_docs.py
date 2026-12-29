"""The agent instruction files: each CLAUDE.md only imports the AGENTS.md
beside it, what every session loads (the root AGENTS.md, each skill's
description) stays small, every path, Markdown link and top-level doc name
that an AGENTS.md, a doc under docs/agents/ or a skill names exists, and each
TLA+ model names the files it covers."""

import re
import subprocess
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
ROOT_BUDGET = 6 * 1024
DESCRIPTION_BUDGET = 400
PATH = re.compile(r"`([\w.-]+(?:/[\w.*-]+)+/?)`")
TOP_LEVEL = {"backend", "webui", "docs", ".claude", "scripts", ".scratch"}
LINK = re.compile(r"\[[^\]]*\]\(([^)\s]+)\)")
DOC_NAME = re.compile(r"\b([A-Z][A-Z0-9_-]+\.md)\b")


def _tracked(name: str) -> list[Path]:
    out = subprocess.run(
        ["git", "ls-files", f"*{name}", name],
        cwd=REPO, capture_output=True, text=True, check=True,
    ).stdout
    return sorted({REPO / line for line in out.splitlines() if line.endswith(name) and (REPO / line).is_file()})


def test_each_claude_md_only_imports_the_agents_md_beside_it():
    wrong = [
        str(path.relative_to(REPO))
        for path in _tracked("CLAUDE.md")
        if path.read_text(encoding="utf-8") != "@AGENTS.md\n"
        or not (path.parent / "AGENTS.md").is_file()
    ]
    assert not wrong, (
        "AGENTS.md files are the only source of agent instructions. Write the "
        "rule in the AGENTS.md beside it and leave CLAUDE.md as the one line "
        "'@AGENTS.md':\n" + "\n".join(wrong)
    )


def test_root_agents_md_stays_small():
    size = (REPO / "AGENTS.md").stat().st_size
    assert size <= ROOT_BUDGET, (
        f"AGENTS.md is {size} bytes, over {ROOT_BUDGET}. Every session reads it: "
        "move a rule only one subsystem needs into that subsystem's doc under "
        "docs/agents/ and leave one line that says when to read it."
    )


def _description(skill: Path) -> str:
    frontmatter = skill.read_text(encoding="utf-8").split("---\n")[1]
    found = re.search(r"^description:(.*(?:\n[ \t]+.*)*)", frontmatter, re.MULTILINE)
    return found[1].strip() if found else ""


def test_each_skill_description_stays_short():
    sizes = {path: len(_description(path)) for path in _tracked("SKILL.md")}
    wrong = [
        f"{path.relative_to(REPO)}: {size} characters"
        for path, size in sizes.items()
        if not 0 < size <= DESCRIPTION_BUDGET
    ]
    assert not wrong, (
        f"Every session loads every skill description: keep it within "
        f"{DESCRIPTION_BUDGET} characters, what the skill is and when to use it. "
        "List the code a TLA+ model covers in its covers.txt:\n" + "\n".join(wrong)
    )


def _covers(model: Path) -> list[str]:
    path = model / "covers.txt"
    lines = path.read_text(encoding="utf-8").splitlines() if path.is_file() else []
    return [name for line in lines if (name := line.split("#")[0].strip())]


def test_each_model_lists_the_files_it_covers():
    models = {path.parent for path in _tracked(".tla")}
    wrong = [f"{model.relative_to(REPO)}: no covers.txt" for model in models if not _covers(model)]
    wrong += [
        f"{model.relative_to(REPO)}/covers.txt: {name} matches no file"
        for model in models
        for name in _covers(model)
        if not any(path.is_file() for path in REPO.glob(name))
    ]
    assert not wrong, (
        "scripts/formal/check.sh --changed picks the models to run from each "
        "model directory's covers.txt (one path or glob from the repo root per "
        "line). Name the files the model describes:\n" + "\n".join(sorted(wrong))
    )


def _agent_docs() -> list[Path]:
    return sorted(
        set(_tracked("AGENTS.md"))
        | {path for path in _tracked(".md") if path.is_relative_to(REPO / "docs" / "agents")}
        | set(_tracked("SKILL.md"))
    )


def _dead(doc: Path) -> list[str]:
    text = doc.read_text(encoding="utf-8")
    names = {path.name for path in _tracked(".md")}
    dead = [
        name
        for name in PATH.findall(text)
        if name.split("/")[0] in TOP_LEVEL and not list(REPO.glob(name.rstrip("/")))
    ]
    dead += [
        target
        for target in LINK.findall(text)
        if not target.startswith(("http://", "https://", "mailto:", "#"))
        and not (doc.parent / target.split("#")[0]).exists()
    ]
    dead += [name for name in DOC_NAME.findall(text) if name not in names]
    return dead


def test_every_path_an_agent_doc_names_exists():
    missing = [
        f"{doc.relative_to(REPO)}: {name}" for doc in _agent_docs() for name in _dead(doc)
    ]
    assert not missing, (
        "These paths no longer exist. Point the line at the file that holds the "
        "rule now, or delete the line:\n" + "\n".join(missing)
    )
