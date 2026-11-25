"""Exclusion filter rules.

Filters are exclusion patterns: a torrent whose name matches is rejected.
Matching is a case-insensitive regex search.

A per-bangumi filter is one comma-separated string. The global filter is
the list of rules in ``settings.rss_parser.filter``.
"""

from __future__ import annotations

import re
from collections.abc import Sequence


def bangumi_filter_pattern(bangumi_filter: str) -> str:
    """Join a comma-separated per-bangumi filter into one regex alternation."""
    return bangumi_filter.replace(",", "|")


def excludes_by_filter(name: str, bangumi_filter: str) -> bool:
    """Return True when the per-bangumi filter rejects ``name``.

    An empty filter excludes nothing.
    """
    if not bangumi_filter:
        return False
    return bool(re.search(bangumi_filter_pattern(bangumi_filter), name, re.IGNORECASE))


def global_filter_pattern(rules: Sequence[str]) -> str:
    """Join the non-empty global filter rules into one regex alternation.

    An empty rule would add an empty branch that matches every name.
    """
    return "|".join(rule for rule in rules if rule)


def matching_global_filters(name: str, rules: Sequence[str]) -> tuple[str, ...]:
    """Return the global filter rules that match ``name``, in configured order.

    Each rule is matched on its own, so one rule's syntax cannot change how
    another is read. An empty rule matches nothing.
    """
    return tuple(
        rule for rule in rules if rule and re.search(rule, name, re.IGNORECASE)
    )
