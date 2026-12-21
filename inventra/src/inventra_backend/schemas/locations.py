from __future__ import annotations

from typing import Optional, Literal

from pydantic import BaseModel, Field, model_validator

from .validation import Name


class LocationCreateRequest(BaseModel):
    operation_id: str = Field(pattern=r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-7[0-9a-fA-F]{3}-[89abAB][0-9a-fA-F]{3}-[0-9a-fA-F]{12}$", alias="operationId")
    id: str = Field(pattern=r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-7[0-9a-fA-F]{3}-[89abAB][0-9a-fA-F]{3}-[0-9a-fA-F]{12}$")
    kind: Optional[Literal["FREEZER", "FRIDGE", "PANTRY"]] = None
    name: Name

    model_config = {"populate_by_name": True}


class LocationUpdateRequest(BaseModel):
    @model_validator(mode="after")
    def require_update(self):
        if self.name is None and self.kind is None:
            raise ValueError("name or kind is required")
        return self

    operation_id: str = Field(pattern=r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-7[0-9a-fA-F]{3}-[89abAB][0-9a-fA-F]{3}-[0-9a-fA-F]{12}$", alias="operationId")
    kind: Optional[Literal["FREEZER", "FRIDGE", "PANTRY"]] = None
    name: Optional[Name] = None
    version: int

    model_config = {"populate_by_name": True}


class LocationDeleteRequest(BaseModel):
    operation_id: str = Field(pattern=r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-7[0-9a-fA-F]{3}-[89abAB][0-9a-fA-F]{3}-[0-9a-fA-F]{12}$", alias="operationId")
    version: int

    model_config = {"populate_by_name": True}


class LocationResponse(BaseModel):
    id: str
    name: str
    kind: Literal["FREEZER", "FRIDGE", "PANTRY"]
    version: int
    deleted_at: Optional[str] = Field(default=None, alias="deletedAt")

    model_config = {"populate_by_name": True}
