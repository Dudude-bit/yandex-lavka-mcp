"""Private delivery and payment selections for a single hosted Lavka account."""

from __future__ import annotations

import hashlib
import os
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .browser_session import check_private
from .config import Config, Location, config_dir
from .errors import LavkaConfigError


class _Delivery(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    lat: float = Field(ge=-90, le=90)
    lon: float = Field(ge=-180, le=180)
    address_id: str | None = None
    label: str | None = None
    address: dict[str, str]
    place_id: str
    country: str


class _Choices(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_assignment=True)
    version: Literal[1]
    profile: str
    delivery: _Delivery | None = None
    payment: str | None = None


@dataclass(frozen=True)
class Preferences:
    directory: Path
    profile: str

    @classmethod
    def for_login(cls, directory: Path) -> Preferences:
        # Each verified sign-in atomically replaces state.json. Never read its credentials here.
        state = directory / "state.json"
        check_private(directory, directory=True)
        check_private(state)
        info = state.stat()
        return cls(directory, f"login:{info.st_ino}:{info.st_mtime_ns}")

    @classmethod
    def for_inline(cls) -> Preferences | None:
        inline = os.environ.get("YANDEX_LAVKA_MCP_CONFIG_JSON")
        if not inline:
            return None
        return cls(config_dir(), "inline:" + hashlib.sha256(inline.encode()).hexdigest())

    @property
    def path(self) -> Path:
        return self.directory / "preferences.json"

    def _read(self) -> _Choices:
        try:
            if self.profile.startswith("login:") and self != self.for_login(self.directory):
                raise LavkaConfigError("Server login changed. Please restart Lavka MCP.")
            try:
                self.path.lstat()
            except FileNotFoundError:
                return _Choices(version=1, profile=self.profile)
            check_private(self.directory, directory=True)
            check_private(self.path)
            saved = _Choices.model_validate_json(self.path.read_bytes())
        except (OSError, ValidationError):
            raise LavkaConfigError("Could not read private Lavka preferences.") from None
        return saved if saved.profile == self.profile else _Choices(version=1, profile=self.profile)

    def apply(self, config: Config) -> None:
        saved = self._read()
        if (d := saved.delivery) is not None:
            config.location = Location(lat=d.lat, lon=d.lon, address_id=d.address_id, label=d.label)
            config.context.update(additionalData=d.address, placeId=d.place_id, country=d.country)
        if saved.payment is not None:
            config.context["paymentMethodId"] = saved.payment

    def save(self, config: Config, *, payment: bool) -> None:
        saved = self._read()
        try:
            if payment:
                saved.payment = config.context["paymentMethodId"]
            else:
                saved.delivery = _Delivery(
                    **config.location.to_dict(), address=config.context["additionalData"],
                    place_id=config.context["placeId"], country=config.context["country"],
                )
            self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            check_private(self.directory, directory=True)
            with tempfile.NamedTemporaryFile(dir=self.directory, delete_on_close=False) as tmp:
                tmp.write(saved.model_dump_json(exclude_none=True).encode())
                tmp.flush()
                os.fsync(tmp.fileno())
                os.replace(tmp.name, self.path)
        except (OSError, ValidationError):
            raise LavkaConfigError("Could not save private Lavka preferences.") from None
