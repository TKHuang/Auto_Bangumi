"""Rules about what the backend code may import, call and patch, read from
the source tree. Each failure names the place and what to use instead."""

from __future__ import annotations

import ast
from collections.abc import Iterator
from pathlib import Path

SRC = Path(__file__).resolve().parents[1]
MODULE = SRC / "module"
E2E_CONFTEST = SRC / "tests" / "test_e2e" / "conftest.py"

BCRYPT_HELPERS = {"verify_password", "dummy_verify_password", "hash_password"}
MIKAN_ANSWERS = ["api/v1/mikan.py", "services/subscription.py", "services/mikan_*.py"]


def _files(*patterns: str) -> list[Path]:
    found = {path for pattern in patterns for path in MODULE.glob(pattern)}
    return sorted(path for path in found if path.suffix == ".py")


def _dotted(path: Path) -> str:
    parts = list(path.relative_to(SRC).with_suffix("").parts)
    if parts[-1] == "__init__":
        parts.pop()
    return ".".join(parts)


def _tree(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _where(path: Path, node: ast.AST) -> str:
    return f"{path.relative_to(SRC)}:{node.lineno}"


def _absolute(path: Path, node: ast.ImportFrom) -> str:
    if not node.level:
        return node.module or ""
    package = _dotted(path).split(".")
    if path.name != "__init__.py":
        package.pop()
    base = package[: len(package) - (node.level - 1)]
    return ".".join(base + ([node.module] if node.module else []))


def _imported_modules(path: Path) -> Iterator[tuple[ast.AST, str]]:
    for node in ast.walk(_tree(path)):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield node, alias.name
        elif isinstance(node, ast.ImportFrom):
            source = _absolute(path, node)
            yield node, source
            for alias in node.names:
                yield node, f"{source}.{alias.name}"


def _aliases(tree: ast.Module) -> dict[str, str]:
    """The imported name behind each `from X import name as local`."""
    return {
        alias.asname: alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom)
        for alias in node.names
        if alias.asname
    }


def _name(node: ast.AST, aliases: dict[str, str]) -> str | None:
    if isinstance(node, ast.Name):
        return aliases.get(node.id, node.id)
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


def _calls(path: Path) -> Iterator[tuple[ast.Call, str | None]]:
    """Each call in the file with the imported name it calls."""
    tree = _tree(path)
    aliases = _aliases(tree)
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            yield node, _name(node.func, aliases)


def _reaching(files: list[Path], packages: tuple[str, ...]) -> list[str]:
    below = tuple(f"{package}." for package in packages)
    return sorted({
        f"{_where(path, node)} imports {name}"
        for path in files
        for node, name in _imported_modules(path)
        if name in packages or name.startswith(below)
    })


def test_services_repositories_and_domain_never_speak_http():
    found = _reaching(
        _files("services/**/*", "repositories/**/*", "domain/**/*"),
        ("fastapi", "starlette"),
    )
    assert not found, (
        "Only api/ imports FastAPI. A service returns a ResponseModel (the route "
        "sends it with u_response) or a small dataclass, and the route in "
        "api/v1/ maps it to the response:\n" + "\n".join(found)
    )


def test_downloaders_never_touch_the_database():
    found = _reaching(
        _files("services/downloader/**/*"),
        ("sqlalchemy", "module.database", "module.repositories"),
    )
    assert not found, (
        "A downloader never reads or writes the database. Take each torrent's "
        "save path from the caller as a TrackedTorrent built by TorrentRepository "
        "(tracked, tracked_by_hashes, tracked_with_ownership):\n" + "\n".join(found)
    )


def test_a_bangumi_loads_its_series_in_the_same_select():
    found = [
        _where(path, node)
        for path in _files("**/*")
        for node, name in _calls(path)
        if name == "selectinload"
        and node.args
        and isinstance(node.args[0], ast.Attribute)
        and node.args[0].attr == "series"
    ]
    assert not found, (
        "Load Bangumi.series with joinedload(Bangumi.series, innerjoin=True) "
        "(repositories/bangumi.py _WITH_SERIES), or contains_eager when the "
        "query already joins Series, never selectinload: its second query can "
        "run after another request deleted the series, and Bangumi.title, "
        "season and save_path then raise:\n" + "\n".join(found)
    )


def test_bangumi_read_is_built_only_from_a_row():
    home = MODULE / "models" / "bangumi.py"
    found = []
    for path in _files("**/*"):
        if path == home:
            continue
        aliases = _aliases(_tree(path))
        found += [
            _where(path, node)
            for node, name in _calls(path)
            if (isinstance(node.func, ast.Name) and name == "BangumiRead")
            or (
                isinstance(node.func, ast.Attribute)
                and _name(node.func.value, aliases) == "BangumiRead"
                and isinstance(node.func.value, ast.Name)
                and node.func.attr != "from_row"
            )
        ]
    assert not found, (
        "Build a BangumiRead only with BangumiRead.from_row(row), and never "
        "return an ORM row to a response_model:\n" + "\n".join(found)
    )


def test_bcrypt_runs_off_the_event_loop():
    home = MODULE / "security" / "password.py"
    found = [
        f"{_where(path, node)} calls {name}"
        for path in _files("**/*")
        if path != home
        for node, name in _calls(path)
        if name in BCRYPT_HELPERS
    ]
    assert not found, (
        "Pass bcrypt helpers to asyncio.to_thread (await asyncio.to_thread("
        "verify_password, plain, hashed)) instead of calling them: one bcrypt "
        "round takes about 180 ms of CPU and stalls every request:\n"
        + "\n".join(found)
    )


def _patched_in_e2e() -> set[str]:
    return {
        node.args[0].value
        for node, name in _calls(E2E_CONFTEST)
        if name == "patch"
        and node.args
        and isinstance(node.args[0], ast.Constant)
        and isinstance(node.args[0].value, str)
    }


def _network_classes() -> dict[str, tuple[Path, ast.ClassDef]]:
    """RequestContent and every class in module/ built on it, by name."""
    found: dict[str, tuple[Path, ast.ClassDef]] = {}
    grew = True
    while grew:
        grew = False
        for path in _files("**/*"):
            tree = _tree(path)
            aliases = _aliases(tree)
            for node in ast.walk(tree):
                if (
                    isinstance(node, ast.ClassDef)
                    and node.name not in found
                    and any(
                        _name(base, aliases) in {"RequestContent", *found}
                        for base in node.bases
                    )
                ):
                    found[node.name] = (path, node)
                    grew = True
    return found


def _lookups(path: Path, names: set[str]) -> Iterator[tuple[ast.ImportFrom, str]]:
    tree = _tree(path)
    top_level = {id(node) for node in tree.body}
    for node in ast.walk(tree):
        if not isinstance(node, ast.ImportFrom):
            continue
        for alias in node.names:
            if alias.name not in names:
                continue
            where = _dotted(path) if id(node) in top_level else _absolute(path, node)
            yield node, f"{where}.{alias.asname or alias.name}"


def test_e2e_patches_each_network_and_downloader_name_where_it_is_looked_up():
    patched = _patched_in_e2e()
    subclasses = _network_classes()
    names = {"create_downloader", "RequestContent", *subclasses}
    wanted = {
        (_where(path, node), f"{_dotted(path)}.{name}")
        for name, (path, node) in subclasses.items()
    } | {
        (_where(path, node), target)
        for path in _files("**/*")
        for node, target in _lookups(path, names)
    }
    missing = sorted(
        f"{where}: patch(\"{target}\", ...)" for where, target in wanted if target not in patched
    )
    assert not missing, (
        "A module-level `from X import name` binds the name in the importing "
        "module, so patching X alone misses it, and a subclass of RequestContent "
        "keeps the real one as its base (patch it with a fixture subclass like "
        "FixtureSearchTorrent). Add these to the patches in "
        "tests/test_e2e/conftest.py:\n" + "\n".join(missing)
    )


def test_mikan_answers_never_use_401():
    found = [
        _where(path, node)
        for path in _files(*MIKAN_ANSWERS)
        for node in ast.walk(_tree(path))
        if (isinstance(node, ast.Constant) and node.value == 401)
        or (isinstance(node, ast.Attribute) and "401" in node.attr)
        or (isinstance(node, ast.Name) and "401" in node.id)
    ]
    assert not found, (
        "Answer a Mikan problem with 409 (login) or 502 (unreachable): the "
        "WebUI logs out of AutoBangumi on any 401:\n" + "\n".join(found)
    )
