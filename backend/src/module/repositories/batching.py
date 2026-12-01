"""``IN (...)`` over a collection of any size.

SQLite refuses a statement with more bound parameters than its build allows
(32766 here, 250000 on another build, 999 on old ones). A read over ids the
caller does not bound runs once per ``IN_CHUNK`` ids: one statement as long
as there are no more, as before.
"""

from collections.abc import Iterable
from typing import TypeVar

T = TypeVar("T")

IN_CHUNK = 500


def in_chunks(values: Iterable[T], size: int | None = None) -> list[list[T]]:
    """``values`` (duplicates dropped, order kept) in lists of at most ``size``."""
    items = list(dict.fromkeys(values))
    step = size or IN_CHUNK
    return [items[i : i + step] for i in range(0, len(items), step)]
