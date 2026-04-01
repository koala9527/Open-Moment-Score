from __future__ import annotations

from datetime import datetime
from typing import Optional

from pydantic import BaseModel, Field


class ConfigUpdate(BaseModel):
    api_key: Optional[str] = None
    base_url: Optional[str] = None
    model: Optional[str] = None
    prompt: Optional[str] = None
    pass_score: Optional[str] = None
    batch_size: Optional[str] = None


class SampleBatch(BaseModel):
    titles: list[str] = Field(default_factory=list)


class SampleCreate(BaseModel):
    title: str
    note: Optional[str] = None


class ScoreRunRequest(BaseModel):
    force_rescore: bool = False
    limit: Optional[int] = None


class SampleOut(BaseModel):
    id: int
    title: str
    note: Optional[str]
    created_at: datetime | str
