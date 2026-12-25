"""A collection ("pack"): one torrent whose manifest holds videos of two or
more episodes, shown and decided as one thing in the version center.

Pure: names, sizes and a stored Season-folder audit only.
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Mapping, Sequence
from typing import Any, Optional

from module.domain.file_classify import AttemptFile, Episode, attempt_classifier
from module.domain.ledger_states import FileKind

_HEVC = re.compile(r"(?<![a-z0-9])(?:hevc|[xh]\.?265)(?![a-z0-9])", re.IGNORECASE)
_AVC = re.compile(r"(?<![a-z0-9])(?:avc|[xh]\.?264)(?![a-z0-9])", re.IGNORECASE)
_TEN_BIT = re.compile(r"(?<![a-z0-9])(?:10[\s_-]?bits?|hi10p?|ma10p|main10)(?![a-z0-9])", re.IGNORECASE)
_EIGHT_BIT = re.compile(r"(?<![a-z0-9])8[\s_-]?bits?(?![a-z0-9])", re.IGNORECASE)


def codec_label(*names: Optional[str]) -> Optional[str]:
    """``HEVC 10-bit``, ``AVC 8-bit``, ``HEVC`` or ``10-bit``: the codec and
    bit depth the first of ``names`` that writes either says; else None."""
    for name in names:
        if not name:
            continue
        codec = "HEVC" if _HEVC.search(name) else "AVC" if _AVC.search(name) else None
        bits = "10-bit" if _TEN_BIT.search(name) else "8-bit" if _EIGHT_BIT.search(name) else None
        if codec or bits:
            return " ".join(part for part in (codec, bits) if part)
    return None


def pack_videos(files: Sequence[AttemptFile], title: str, season: Optional[int]) -> dict[int, Episode]:
    """``{file_ref: episode}`` of each full video (never a preview) a source
    names an episode for, when they hold two or more episodes; else empty."""
    found = {
        v.file_ref: v.episode
        for v in attempt_classifier(list(files), title, season=season)({}).verdicts
        if v.kind is FileKind.VIDEO and v.episode is not None and not v.extra
    }
    return found if len(set(found.values())) >= 2 else {}


def hash_named(name: str, size: Optional[int], info_hash: str, sizes: Sequence[Optional[int]]) -> bool:
    """A file PikPak named by the download's info-hash whose size is that of
    exactly one manifest entry (``sizes``): proof enough that the download
    made it, though no path names it."""
    return name.lower() == info_hash.lower() and bool(size) and list(sizes).count(size) == 1


def guess_by_size(missing: Mapping[int, Optional[int]], unmatched: Sequence[Optional[int]]) -> set[int]:
    """The missing manifest videos (``{file_ref: size}``) that a file whose
    name matches nothing could be: its size is that of exactly one of them.
    For display only; nothing is ever placed by it."""
    by_size: dict[int, list[int]] = defaultdict(list)
    for ref, size in missing.items():
        if size:
            by_size[size].append(ref)
    return {refs[0] for size in set(unmatched) if size and len(refs := by_size.get(size, [])) == 1}


def bind_choice(audit: Optional[Mapping[str, Any]]) -> tuple[Optional[Mapping[str, Any]], Optional[str]]:
    """Of a stored Season-folder audit (``legacy_binding.audit``) of an old
    version with no confirmed file: the one file that may be bound with the
    replace, or why none may (``not_audited``, the audit's reason,
    ``blocked``, ``size_mismatch``, ``id_mismatch``)."""
    if audit is None:
        return None, "not_audited"
    if audit["reason"] != "candidate" or len(audit["candidates"]) != 1:
        return None, audit["reason"]
    (found,) = audit["candidates"]
    if found.get("blocked"):
        return None, "blocked"
    if found.get("size_match") is False:
        return None, "size_mismatch"
    if found.get("id_match") is False:
        return None, "id_mismatch"
    return found, None
