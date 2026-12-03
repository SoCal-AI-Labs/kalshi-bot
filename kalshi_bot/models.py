from datetime import UTC, datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

ZERO = Decimal("0")


def usd(value) -> Decimal:
    if isinstance(value, bool):
        raise ValueError("Invalid monetary value")
    amount = Decimal(str(value))
    if not amount.is_finite():
        raise ValueError("Non-finite monetary value")
    return amount


def utcnow() -> datetime:
    return datetime.now(UTC)


def parse_time(value: str) -> datetime:
    if not isinstance(value, str):
        raise ValueError("Timestamp must be a string")
    stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if stamp.tzinfo is None:
        raise ValueError("Timezone required")
    return stamp.astimezone(UTC)


class OrderIntent(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False)
    ticker: str = Field(pattern=r"^[A-Z0-9][A-Z0-9_.-]{0,199}$")
    side: Literal["yes", "no"]
    price: Decimal = Field(gt=0, lt=1, decimal_places=4)
    qty: int = Field(gt=0, le=10000, strict=True)
    reason: str = Field(min_length=1, max_length=500)
    provider: str = "manual"
    model_probability: Decimal | None = Field(default=None, ge=0, le=1)
    edge: Decimal | None = None

    @property
    def notional(self) -> Decimal:
        return self.price * self.qty


class Snapshot(BaseModel):
    model_config = ConfigDict(frozen=True, allow_inf_nan=False)
    cash: Decimal = Field(ge=0)
    equity: Decimal = Field(ge=0)
    exposure: Decimal = Field(ge=0)
    tickers: frozenset[str] = frozenset()
    observed_at: datetime
