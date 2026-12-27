"""Journal of Jellyfin title edits, scoped to one server and library."""

from datetime import datetime

from sqlalchemy.orm import Mapped, mapped_column

from .base import Base


class TitleChange(Base):
    __tablename__ = "jellyfin_title_change"
    __table_args__ = {"sqlite_autoincrement": True}

    id: Mapped[int] = mapped_column(primary_key=True)
    url: Mapped[str]
    library_id: Mapped[str]
    item_id: Mapped[str]
    series: Mapped[str]
    episode: Mapped[str]
    before: Mapped[str]
    after: Mapped[str]
    created_at: Mapped[datetime]
    state: Mapped[str]
