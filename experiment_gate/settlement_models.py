"""Request models for the revenue settlement ledger.

The order system pushes *complete* order snapshots.  Money is always expressed
in the smallest currency unit as a non-negative integer, and the payment
timestamp must carry an explicit timezone so the attribution look-back window
is computed against a well-defined instant.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .models import VisitorId

OrderId = Annotated[str, Field(min_length=1, max_length=200)]
BatchId = Annotated[str, Field(min_length=1, max_length=200)]
ExperimentKeyList = Annotated[list[str], Field(min_length=1, max_length=100)]


def _reject_bool(value: object) -> object:
    if isinstance(value, bool):
        raise ValueError("must be an integer, not a boolean")
    return value


class SettlementConfigRequest(BaseModel):
    """Enable the single, immutable settlement ledger.

    ``experiment_keys`` names the experiments whose confirmed exposures may
    receive attribution; ``lookback_seconds`` is the pre-payment window
    (inclusive at both ends).  The configuration can never be changed.
    """

    model_config = ConfigDict(extra="forbid")

    experiment_keys: ExperimentKeyList
    lookback_seconds: int = Field(ge=0)

    _lookback_not_bool = field_validator("lookback_seconds", mode="before")(_reject_bool)

    @field_validator("experiment_keys")
    @classmethod
    def _clean_keys(cls, value: list[str]) -> list[str]:
        keys: list[str] = []
        seen: set[str] = set()
        for item in value:
            if not isinstance(item, str):
                raise ValueError("experiment keys must be strings")
            key = item.strip()
            if not key:
                raise ValueError("experiment keys must not be blank")
            if key in seen:
                raise ValueError("experiment keys must be unique")
            seen.add(key)
            keys.append(key)
        return keys


class OrderSnapshotRequest(BaseModel):
    """One complete order revision snapshot from the order system."""

    model_config = ConfigDict(extra="forbid")

    order_id: OrderId
    revision: int = Field(gt=0)
    visitor_id: VisitorId
    paid_at: datetime
    paid_amount: int = Field(ge=0)
    refunded_amount: int = Field(ge=0)

    _revision_not_bool = field_validator("revision", mode="before")(_reject_bool)
    _paid_not_bool = field_validator("paid_amount", mode="before")(_reject_bool)
    _refunded_not_bool = field_validator("refunded_amount", mode="before")(_reject_bool)

    @model_validator(mode="after")
    def _check_snapshot(self) -> "OrderSnapshotRequest":
        if self.paid_at.tzinfo is None or self.paid_at.utcoffset() is None:
            raise ValueError("paid_at must include a timezone offset, e.g. 'Z' or '+08:00'")
        if self.refunded_amount > self.paid_amount:
            raise ValueError("refunded_amount cannot exceed paid_amount")
        return self


class BatchCloseRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    batch_id: BatchId

    @field_validator("batch_id")
    @classmethod
    def _clean_batch_id(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("batch_id must not be blank")
        return value
