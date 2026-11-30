"""Release identity read from a title: its version mark and its title without it."""

import re

_NOT_A_TAG_NUMBER = "".join(
    rf"(?<![A-DF-OQ-Za-df-oq-z]\d{{{n}}})(?<![^Ee][Pp]\d{{{n}}})" for n in range(1, 5)
)
RELEASE_VERSION_RE = re.compile(
    rf"(?:(?<=\d){_NOT_A_TAG_NUMBER}|(?<![A-Za-z0-9]))[vV]\d{{1,2}}(?![A-Za-z0-9])"
)
"""A version mark: ``v2`` right after an episode number (``06v2``, ``E06v2``,
``EP06v2``, ``第06集v2``) or on its own (``[v2]``, ``(v2)``, ``_v2``, `` v2``).
Never inside a word or tag (``AV1``, ``Lv2``), nor after a number that a
letter other than an episode marker leads (``x264v2``, ``h265v2``, ``vp9v2``,
``av1v2``): that ``v2`` belongs to a codec tag, not to the episode."""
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
