"""Immutable settings; explicit .env path prevents parent-directory discovery."""

import os
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit
from decimal import Decimal

from dotenv import dotenv_values
from pydantic import BaseModel, ConfigDict, Field, SecretStr, model_validator

ROOT = Path(__file__).resolve().parent.parent
DEMO = "https://external-api.demo.kalshi.co"
PROD = "https://external-api.kalshi.com"


def local_path(value: str | Path) -> Path:
    path = (ROOT / value).resolve()
    if not path.is_relative_to(ROOT):
        raise ValueError("Paths must stay within the project folder")
    return path


class Settings(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", allow_inf_nan=False,
                              hide_input_in_errors=True)
    kalshi_env: Literal["demo", "prod"] = "demo"
    trading_enabled: Literal["0", "1"] = "0"
    kalshi_api_key_id: SecretStr = Field(default=SecretStr(""), repr=False)
    kalshi_private_key_path: str = Field(default="", repr=False)
    kalshi_base_url: str = ""
    bankroll_usd: Decimal = Field(default=Decimal("50"), gt=0)
    max_order_usd: Decimal = Field(default=Decimal("5"), gt=0)
    max_total_exposure_usd: Decimal = Field(default=Decimal("50"), gt=0)
    max_daily_loss_usd: Decimal = Field(default=Decimal("10"), gt=0)
    max_drawdown_usd: Decimal = Field(default=Decimal("15"), gt=0)
    max_open_positions: int = Field(default=8, ge=1, le=100)
    edge_threshold: Decimal = Field(default=Decimal("0.05"), gt=0, lt=1)
    min_volume: Decimal = Field(default=Decimal("1000"), ge=0)
    max_spread: Decimal = Field(default=Decimal("0.05"), gt=0, lt=1)
    max_hours_to_expiry: float = Field(default=24, gt=0)
    min_minutes_to_expiry: float = Field(default=15, ge=0)
    forecast_max_age_hours: float = Field(default=24, gt=0)
    forecasts_path: str = "forecasts.json"
    strategies: str = "crypto,favorite"
    poll_interval: float = Field(default=60, ge=5)
    scan_pages: int = Field(default=5, ge=1, le=100)

    @model_validator(mode="after")
    def validate_settings(self):
        url = urlsplit(self.base_url)
        if (url.scheme != "https" or not url.hostname or url.username or url.password
                or url.path or url.query or url.fragment):
            raise ValueError("KALSHI_BASE_URL must be an HTTPS origin without a path")
        if self.kalshi_env == "demo" and url.hostname not in {
            "external-api.demo.kalshi.co", "demo-api.kalshi.co"
        }:
            raise ValueError("Demo configuration must use an official demo host")
        if self.max_order_usd > self.bankroll_usd or self.max_total_exposure_usd > self.bankroll_usd:
            raise ValueError("Order/exposure caps cannot exceed BANKROLL_USD")
        local_path(self.forecasts_path)
        names = self.strategy_names
        if not names or len(names) != len(set(names)) or set(names) - {"crypto", "favorite", "manual"}:
            raise ValueError("STRATEGIES must select crypto, favorite, and/or manual")
        if self.kalshi_private_key_path:
            local_path(self.kalshi_private_key_path)
        return self

    @property
    def base_url(self) -> str:
        return self.kalshi_base_url.rstrip("/") or (DEMO if self.kalshi_env == "demo" else PROD)

    def live_allowed(self, live: bool) -> bool:
        return live and self.kalshi_env == "prod" and self.trading_enabled == "1"

    def write_allowed(self, live: bool) -> bool:
        # Preserve the production three-condition gate; demo has its own gate.
        return self.live_allowed(live) or (live and self.kalshi_env == "demo" and self.trading_enabled == "1")

    @property
    def strategy_names(self) -> tuple[str, ...]:
        return tuple(name.strip().lower() for name in self.strategies.split(","))

    @classmethod
    def load(cls):
        values = {**dotenv_values(ROOT / ".env", interpolate=False), **os.environ}
        return cls(**{field: values[field.upper()] for field in cls.model_fields
                      if values.get(field.upper()) is not None})
