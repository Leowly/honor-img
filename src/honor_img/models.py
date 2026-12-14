"""数据模型。"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Package:
    version_id: int
    model: str
    version: str
    base_version: str
    patch: str
    size: int
    sha256: str
    payload_offset: int
    metadata_size: int
    spath: str
    kernel: str | None = None
    found_at: str | None = None

    @property
    def filename(self) -> str:
        return self.spath.rsplit("/", 1)[-1]
