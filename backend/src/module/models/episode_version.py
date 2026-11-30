"""Request bodies of the episode version endpoints."""

from typing import Optional

from pydantic import BaseModel, Field


class SwitchVersion(BaseModel):
    member_id: int = Field(..., description="The version to use and pin")
    slot_version: int = Field(..., description="slot_version as the page read it")


class FollowLatest(BaseModel):
    slot_version: int = Field(..., description="slot_version as the page read it")


class ResolveConflict(BaseModel):
    action: str = Field(..., description="reparse | assign_episode | dismiss | keep_current | use_this | keep_both | recheck")
    member_id: Optional[int] = Field(None, description="The held version to act on")
    episode_key: Optional[str] = Field(None, description="For assign_episode: E04, SP01 or MOVIE")
