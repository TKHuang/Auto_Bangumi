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
OFFLOADERS = {"to_thread", "run_in_executor"}
SECOND_QUERY_LOADERS = {"selectinload", "subqueryload", "immediateload", "joinedload"}
STATUS_ARGUMENTS = {"status", "status_code"}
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


def test_the_card_list_never_reaches_the_downloader():
    found = _reaching(
        _files("services/card_status.py", "domain/card_completion.py"),
        ("module.services.downloader",),
    )
    assert not found, (
        "The card exists to show PikPak errors at a glance, the moment the page "
        "opens: GET /bangumi/get/all reads the database and the last scan only. "
        "Scan the downloader in scheduler/jobs/cloud_status.py and publish "
        "through CLOUD_STATUS.refresh (docs/agents/card-status.md):\n" + "\n".join(found)
    )


def _bangumi_series(node: ast.AST, aliases: dict[str, str]) -> bool:
    return (
        isinstance(node, ast.Attribute)
        and node.attr == "series"
        and isinstance(node.value, ast.Name)
        and _name(node.value, aliases) == "Bangumi"
    )


def _inner_join(node: ast.Call) -> bool:
    return any(
        keyword.arg == "innerjoin"
        and isinstance(keyword.value, ast.Constant)
        and keyword.value.value is True
        for keyword in node.keywords
    )


def test_a_bangumi_loads_its_series_in_the_same_select():
    found = []
    for path in _files("**/*"):
        aliases = _aliases(_tree(path))
        found += [
            f"{_where(path, node)} {name}"
            for node, name in _calls(path)
            if name in SECOND_QUERY_LOADERS
            and node.args
            and _bangumi_series(node.args[0], aliases)
            and not (name == "joinedload" and _inner_join(node))
        ]
    assert not found, (
        "Load Bangumi.series with joinedload(Bangumi.series, innerjoin=True) "
        "(repositories/bangumi.py _WITH_SERIES), or contains_eager when the "
        "query already joins Series. A second query (selectinload) or an outer "
        "join can run after another request deleted the series, and "
        "Bangumi.title, season and save_path then raise:\n" + "\n".join(found)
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


def _offloaded(path: Path) -> set[int]:
    """The calls inside a lambda, or a function of the file, that the file
    hands to asyncio.to_thread or run_in_executor."""
    handed = [arg for node, name in _calls(path) if name in OFFLOADERS for arg in node.args]
    names = {arg.id for arg in handed if isinstance(arg, ast.Name)}
    bodies = [arg for arg in handed if isinstance(arg, ast.Lambda)] + [
        node
        for node in ast.walk(_tree(path))
        if isinstance(node, ast.FunctionDef) and node.name in names
    ]
    return {
        (inner.lineno, inner.col_offset)
        for body in bodies
        for inner in ast.walk(body)
        if isinstance(inner, ast.Call)
    }


def test_bcrypt_runs_off_the_event_loop():
    home = MODULE / "security" / "password.py"
    found = [
        f"{_where(path, node)} calls {name}"
        for path in _files("**/*")
        if path != home
        for node, name in _calls(path)
        if name in BCRYPT_HELPERS
        and (node.lineno, node.col_offset) not in _offloaded(path)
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


# Routes that still commit themselves. Move the write into a service and
# delete the entry; never add one.
ROUTES_THAT_COMMIT = {
    "bangumi.py reset_all",
    "bangumi.py retry_rename_conflict",
    "pending_resolution.py retry_pending",
    "rss.py disable_many_rss",
    "rss.py disable_rss",
    "rss.py enable_many_rss",
}


def _committing_functions(path: Path) -> set[str]:
    return {
        f"{path.name} {function.name}"
        for function in _tree(path).body
        if isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef))
        for node in ast.walk(function)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "commit"
    }


def test_a_route_leaves_the_commit_to_its_service():
    found = set().union(*(_committing_functions(path) for path in _files("api/**/*")))
    assert not found - ROUTES_THAT_COMMIT, (
        "A route parses the request, calls one service function and maps its "
        "result to the response. Move the write and its commit into services/:\n"
        + "\n".join(sorted(found - ROUTES_THAT_COMMIT))
    )
    assert not ROUTES_THAT_COMMIT - found, (
        "These routes no longer commit; delete them from ROUTES_THAT_COMMIT:\n"
        + "\n".join(sorted(ROUTES_THAT_COMMIT - found))
    )


def _is_401(node: ast.AST | None) -> bool:
    return isinstance(node, ast.Constant) and node.value == 401


def _answers_401(node: ast.AST) -> bool:
    """A 401 sent as a status: a status argument, a positional call argument,
    a status variable, a returned 401, a status table's ``(401, ...)`` entry,
    or an HTTP_401_* constant."""
    if isinstance(node, ast.keyword):
        return node.arg in STATUS_ARGUMENTS and _is_401(node.value)
    if isinstance(node, ast.Call):
        return any(_is_401(arg) for arg in node.args)
    if isinstance(node, ast.Dict):
        return any(
            isinstance(value, ast.Tuple) and value.elts and _is_401(value.elts[0])
            for value in node.values
        )
    if isinstance(node, (ast.Assign, ast.AnnAssign)) and _is_401(node.value):
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        return any("status" in (_name(target, {}) or "") for target in targets)
    if isinstance(node, ast.Return):
        return _is_401(node.value)
    return "HTTP_401" in (_name(node, {}) or "")


def test_mikan_answers_never_use_401():
    found = [
        _where(path, node)
        for path in _files(*MIKAN_ANSWERS)
        for node in ast.walk(_tree(path))
        if _answers_401(node)
    ]
    assert not found, (
        "Answer a Mikan problem with 409 (login) or 502 (unreachable): the "
        "WebUI logs out of AutoBangumi on any 401:\n" + "\n".join(found)
    )


# method -> the only files that may call it, and why.
ONLY_CALLED_FROM = {
    "forget_task": (
        {"services/inbox.py"},
        "Only InboxService forgets a PikPak task, and only one proven its own "
        "(_forgettable). No other automatic path and no owner action may: the "
        "owner removes the task in PikPak",
    ),
    "torrents_delete": (
        {"services/download_removal.py", "services/bangumi_download.py"},
        "Delete torrents with their files through remove_downloads "
        "(services/download_removal.py): with PikPak it trashes only files the "
        "ledger holds, by ID",
    ),
}


def test_guarded_downloader_calls_stay_in_their_service():
    found = [
        f"{_where(path, node)} calls {name}: {ONLY_CALLED_FROM[name][1]}"
        for path in _files("**/*")
        for node, name in _calls(path)
        if name in ONLY_CALLED_FROM
        and path.relative_to(MODULE).as_posix() not in ONLY_CALLED_FROM[name][0]
    ]
    assert not found, "\n".join(found)


def test_only_the_owners_bind_records_an_owner_confirmed_file():
    found = [
        _where(path, keyword.value)
        for path in _files("**/*")
        if path != MODULE / "services" / "legacy_binding.py"
        for node, _ in _calls(path)
        for keyword in node.keywords
        if keyword.arg == "origin" and _name(keyword.value, {}) == "OWNER_CONFIRMED"
    ]
    assert not found, (
        "Bind an old video only on the owner's explicit choice "
        "(services/legacy_binding.py), never by a match of name, size or "
        "folder:\n" + "\n".join(found)
    )


# add_feed takes the URL the owner typed; no saved feed can hold a masked one.
TAKES_A_NEW_URL = {"add_rss"}


def test_a_route_that_takes_a_feed_back_restores_its_masked_url():
    found = []
    for path in _files("api/**/*"):
        for route in _tree(path).body:
            if not isinstance(route, ast.AsyncFunctionDef) or route.name in TAKES_A_NEW_URL:
                continue
            takes_feed = any(
                _name(part, {}) in {"RSSItem", "BangumiCandidate"}
                for arg in [*route.args.args, *route.args.kwonlyargs]
                if arg.annotation
                for part in ast.walk(arg.annotation)
            )
            restores = any(
                isinstance(node, ast.Call) and _name(node.func, {}) == "restore_masked_urls"
                for node in ast.walk(route)
            )
            if takes_feed and not restores:
                found.append(f"{_where(path, route)} {route.name}")
    assert not found, (
        "Pages get feed URLs with the MyBangumi token masked. Restore them with "
        "rss_feeds.restore_masked_urls and answer 422 when no feed has it:\n"
        + "\n".join(found)
    )


# DELETE routes that do not say what their page showed: a log, and the gaps
# the owner accepted (docs/agents/mikan.md I9 and I10). Never add one.
DELETES_UNSEEN = {"clear_log", "remove_pending_bangumi", "reset_all"}


def test_a_delete_route_takes_what_its_page_showed():
    found = [
        f"{_where(path, route)} {route.name}"
        for path in _files("api/**/*")
        for route in _tree(path).body
        if isinstance(route, ast.AsyncFunctionDef)
        and route.name not in DELETES_UNSEEN
        and any(
            isinstance(mark, ast.Call) and _name(mark.func, {}) == "delete"
            for mark in route.decorator_list
        )
        and not any(
            _name(part, {}) == "Shown"
            for arg in [*route.args.args, *route.args.kwonlyargs]
            if arg.annotation
            for part in ast.walk(arg.annotation)
        )
    ]
    assert not found, (
        "A page may be out of date. Take `shown: Shown | None`, mark the route "
        "@answers_stale_view, and in the service call shown_check.require in the "
        "same queue turn as the write (services/shown.py, "
        "docs/agents/stale-view.md). A card the page did not show is never "
        "deleted:\n" + "\n".join(found)
    )


def _in_the_shows_turn(path: Path) -> set[tuple[int, int]]:
    """The calls inside an `async with _one_show(...)` block of the file."""
    return {
        (inner.lineno, inner.col_offset)
        for block in ast.walk(_tree(path))
        if isinstance(block, ast.AsyncWith)
        and any(
            isinstance(item.context_expr, ast.Call)
            and _name(item.context_expr.func, {}) == "_one_show"
            for item in block.items
        )
        for inner in ast.walk(block)
        if isinstance(inner, ast.Call)
    }


def test_a_mikan_command_is_sent_in_its_shows_turn():
    found = [
        f"{_where(path, node)} {name}"
        for path in _files("services/**/*")
        for node, name in _calls(path)
        if name in {"subscribe_bangumi", "unsubscribe_bangumi"}
        and (node.lineno, node.col_offset) not in _in_the_shows_turn(path)
    ]
    assert not found, (
        "Send a Mikan subscribe or unsubscribe inside `async with _one_show(...)` "
        "with its own _Intent (services/subscription.py), and add its action to "
        "the mikan-intent model: requests of one show otherwise reach Mikan out "
        "of order:\n" + "\n".join(found)
    )
