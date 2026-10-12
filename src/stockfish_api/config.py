import os
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class Clock(Strict):
    white: float = Field(default=600, ge=10, le=3600)
    black: float = Field(default=600, ge=10, le=3600)
    increment: float = Field(default=0, ge=0, le=30)


class Settings(Strict):
    database: str = "data/practice.sqlite3"
    engine_path: str = str(
        Path(__file__).resolve().parents[2] / "stockfish/stockfish-macos-universal"
    )
    workers: int = Field(default=2, ge=1, le=16)
    hash_mb: int = Field(default=32, ge=16, le=256)
    search_seconds: float = Field(default=0.5, gt=0, le=5)
    search_nodes: int = Field(default=100000, ge=1000, le=1000000)
    engine_timeout: float = Field(default=10, ge=6, le=60)
    max_active_sessions: int = Field(default=128, ge=1, le=10000)
    invalid_limit: int = Field(default=3, ge=1, le=10)
    max_plies: int = Field(default=1000, ge=100, le=2000)
    idle_seconds: float = Field(default=900, ge=10, le=86400)
    initial_rating: float = 1200
    rating_k: float = Field(default=32, gt=0, le=100)

    @classmethod
    def from_env(cls):
        values = {}
        for key in cls.model_fields:
            if (value := os.environ.get("STOCKFISH_" + key.upper())) is not None:
                values[key] = value
        return cls.model_validate(values)
