"""opencc_normalized_title

Revision ID: 0015_opencc_normalized_title
Revises: 0014_add_episode_versions
Create Date: 2026-12-01

``series.normalized_title`` is the fallback identity key: a non-Mikan
title is matched to its series by ``normalize_title(title)``, which runs
opencc's t2s. opencc moved from 1.2.0 to 1.4.2, and 1.4.2 converts 13
characters that 1.2.0 left alone (擡 to 抬, 舖 to 铺, 谿 to 溪, ...), so a
key saved by 1.2.0 would no longer match the same title.

The title a key was made from is not stored (``canonical_title`` is often
another title), so this converts the saved key itself with the installed
opencc, as ``normalize_title`` would now. Four characters went the other
way (1.2.0 turned 甦, 甯, 礆 and 逕 into 苏, 宁, 硷 and 迳; 1.4.2 keeps them
or writes 径); a key cannot show which source character it came from, so
those keys stay as they are.

A non-Mikan series whose new key would equal another non-Mikan series'
key with the same season and cour breaks the fallback unique index. That
row keeps its old key and is logged as a warning; nothing is merged or
deleted. Rerunning is a no-op; downgrade keeps the converted keys.
"""
import logging
import re
from typing import Sequence, Union

import sqlalchemy as sa
from opencc import OpenCC

from alembic import op

revision: str = "0015_opencc_normalized_title"
down_revision: Union[str, Sequence[str], None] = "0014_add_episode_versions"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

logger = logging.getLogger("alembic.runtime.migration")

_DROPPED = re.compile(r"[^\w\u4e00-\u9fff\u3040-\u30ff]+")


def _same_fallback_key(conn, row, key: str) -> bool:
    return conn.execute(
        sa.text(
            "SELECT 1 FROM series WHERE id != :id AND mikan_bangumi_id IS NULL "
            "AND normalized_title = :key AND season = :season "
            "AND cour_part IS :cour LIMIT 1"
        ),
        {"id": row.id, "key": key, "season": row.season, "cour": row.cour_part},
    ).first() is not None


def upgrade() -> None:
    conn = op.get_bind()
    t2s = OpenCC("t2s")
    rows = conn.execute(
        sa.text(
            "SELECT id, mikan_bangumi_id, normalized_title, season, cour_part "
            "FROM series ORDER BY id"
        )
    ).all()
    changed = kept = 0
    for row in rows:
        key = _DROPPED.sub("", t2s.convert(row.normalized_title)).lower().strip()
        if key == row.normalized_title:
            continue
        if row.mikan_bangumi_id is None and _same_fallback_key(conn, row, key):
            kept += 1
            logger.warning(
                "series %s keeps normalized_title %r: %r is another series' key",
                row.id, row.normalized_title, key,
            )
            continue
        conn.execute(
            sa.text("UPDATE series SET normalized_title = :key WHERE id = :id"),
            {"key": key, "id": row.id},
        )
        changed += 1
    logger.info(
        "normalized_title converted with opencc 1.4.2: %d of %d series changed, %d kept on conflict",
        changed, len(rows), kept,
    )


def downgrade() -> None:
    pass
