"""Release identity read from a title: its version mark and its title without it."""

import re

RELEASE_VERSION_RE = re.compile(r"(?:(?<=\d)|(?<![A-Za-z0-9]))[vV]\d{1,2}(?![A-Za-z0-9])")
"""A version mark: ``v2`` right after an episode number (``06v2``) or on its
own (``[v2]``, ``_v2``, `` v2``); never inside a word or tag (``AV1``, ``Lv2``)."""
_VERSION_MARK_RE = re.compile(r"_?" + RELEASE_VERSION_RE.pattern)
_EMPTY_BRACKETS_RE = re.compile(r"\[\s*\]|【\s*】|\(\s*\)|（\s*）")
_WHITESPACE_RE = re.compile(r"\s+")


def release_title_key(raw_title: str) -> str:
    """The title of a release with its version mark (``v2``, ``_v2``, ``[v2]``, ``06v2``) removed.

    Two releases of one episode by one group differ only in this mark, so their
    keys are equal; anything else that differs (episode, title, tags) keeps them apart.
    """
    without_version = _VERSION_MARK_RE.sub("", raw_title)
    without_version = _EMPTY_BRACKETS_RE.sub("", without_version)
    return _WHITESPACE_RE.sub(" ", without_version).strip()
