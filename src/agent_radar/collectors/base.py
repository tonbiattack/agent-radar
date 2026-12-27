"""Collectors return pure batches of observations plus checkpoints."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from ..config import AppConfig
from ..models import Observation


@dataclass
class CollectionChunk:
    observations: list[Observation] = field(default_factory=list)
    deactivate_ids: list[str] = field(default_factory=list)
    cursor_key: str | None = None
    cursor: dict[str, Any] | None = None
    warnings: list[str] = field(default_factory=list)


@dataclass
class CollectionBatch:
    source_type: str
    chunks: list[CollectionChunk] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors


class Collector(ABC):
    source_type: str

    @abstractmethod
    def collect(
        self,
        cursors: dict[str, dict[str, Any]],
        config: AppConfig,
        now: datetime,
    ) -> CollectionBatch:
        raise NotImplementedError
