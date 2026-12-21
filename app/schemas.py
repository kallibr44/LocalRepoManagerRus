from datetime import datetime
from typing import Optional, List
from pydantic import BaseModel, Field, ConfigDict, field_validator

from app.guards import normalize_components


# ========== Mirror ==========

class MirrorBase(BaseModel):
    name: str = Field(..., min_length=1, max_length=100)
    type: str = Field(..., pattern="^(deb|rpm)$")
    description: Optional[str] = None
    source_url: str
    distribution: Optional[str] = None
    components: Optional[str] = None
    architectures: Optional[str] = None
    repoid: Optional[str] = None
    schedule: Optional[str] = None
    enabled: bool = True

    @field_validator("components")
    @classmethod
    def _norm_components(cls, value: Optional[str]) -> Optional[str]:
        """'main, universe' -> 'main,universe': один набор компонентов в одну строку."""
        return normalize_components(value) or value


class MirrorCreate(MirrorBase):
    pass


class MirrorUpdate(BaseModel):
    description: Optional[str] = None
    source_url: Optional[str] = None
    distribution: Optional[str] = None
    components: Optional[str] = None
    architectures: Optional[str] = None
    repoid: Optional[str] = None
    schedule: Optional[str] = None
    enabled: Optional[bool] = None

    @field_validator("components")
    @classmethod
    def _norm_components(cls, value: Optional[str]) -> Optional[str]:
        return normalize_components(value) or value


class MirrorOut(MirrorBase):
    model_config = ConfigDict(from_attributes=True)

    id: int
    local_path: str
    suites: Optional[str] = None  # полный список suite через пробел (distribution — первый)
    status: str
    last_sync: Optional[datetime] = None
    last_error: Optional[str] = None
    size_bytes: Optional[int] = None
    created_at: datetime
    updated_at: datetime


# ========== LocalRepo ==========

class LocalRepoBase(BaseModel):
    name: str = Field(..., min_length=1, max_length=100)
    type: str = Field(..., pattern="^(deb|rpm|files)$")
    description: Optional[str] = None
    distribution: Optional[str] = None
    component: Optional[str] = "main"
    architectures: Optional[str] = None
    gpg_key_id: Optional[str] = None


class LocalRepoCreate(LocalRepoBase):
    pass


class LocalRepoOut(LocalRepoBase):
    model_config = ConfigDict(from_attributes=True)

    id: int
    local_path: str
    created_at: datetime
    updated_at: datetime


# ========== Package ==========

class PackageOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    filename: str
    name: str
    version: str
    architecture: str
    size_bytes: int
    repo_id: int
    uploaded_at: datetime


# ========== Sync ==========

class SyncRequest(BaseModel):
    force: bool = False


class SyncLogOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    mirror_id: int
    started_at: datetime
    finished_at: Optional[datetime] = None
    status: str
    message: Optional[str] = None
