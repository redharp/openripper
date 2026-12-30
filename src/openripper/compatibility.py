from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any


@dataclass(slots=True)
class CompatibilityInfo:
    manufacturer: str = ""
    product: str = ""
    revision: str = ""
    platform: str = ""
    firmware_version: str = ""
    firmware_type: str = ""
    firmware_support: str = ""
    drive_init_status: str = ""
    drive_init_mode: str = ""
    bd_raw_data_read: bool = False
    status: str = "unknown"
    message: str = "Compatibility has not been checked yet"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
