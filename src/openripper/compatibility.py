from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from typing import Any

KNOWN_UHD_PRODUCTS = {
    "BP60NB10",
    "BP50NB40",
    "WP50NB40",
    "WH16NS60",
    "BU40N",
    "WH14NS40",
    "WH16NS40",
    "BW-16D1HT",
    "BW-16D1HT PRO",
    "BH16NS55",
    "BRUHD-PU3",
    "BDR-XD08U",
    "BDR-XD07U",
    "BDR-XS08U",
    "BDR-XS07U",
    "BDR-XS07B-UHD",
    "BDR-XD06U",
    "BDR-XD06J",
    "BDR-211U",
    "BDR-212U",
    "BDR-212V",
    "BDR-213U",
    "BDR-S11J",
    "BDR-S11U",
    "BDR-S12J",
    "BDR-S12U",
    "BDR-S13J",
    "BDR-S13U",
    "BDR-X12U",
    "BDR-X13U",
    "BDR-UD03",
    "BDR-UD04",
}

# MediaTek MT1959 is the LG/ASUS/Buffalo chipset that LibreDrive unlocks for UHD.
UHD_PLATFORMS = {"MT1959"}


@dataclass(slots=True)
class CompatibilityInfo:
    manufacturer: str = ""
    product: str = ""
    revision: str = ""
    platform: str = ""
    firmware_version: str = ""
    firmware_type: str = ""
    firmware_support: str = ""
    libredrive_status: str = ""
    libredrive_mode: str = ""
    bd_raw_data_read: bool = False
    status: str = "unknown"
    message: str = "Compatibility has not been checked yet"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def is_uhd_capable(product: str, platform: str = "") -> bool:
    upper_product = product.upper()
    upper_platform = platform.strip().upper()
    return upper_platform in UHD_PLATFORMS or any(
        model in upper_product for model in KNOWN_UHD_PRODUCTS
    )


def _yes(value: str) -> bool:
    return value.strip().casefold() == "yes"


def _parse_sdf_info(output: str) -> dict[str, str]:
    sections: dict[str, dict[str, str]] = {
        "drive": {},
        "identification": {},
    }
    section = ""
    in_status_message = False
    pending_key = ""
    for raw_line in output.splitlines():
        line = raw_line.strip()
        if line == "[Drive Specific SDF] Embedded Info Strings:":
            section = "drive"
            in_status_message = False
            pending_key = ""
            continue
        if line == "[Drive Specific SDF] Embedded Status Message:":
            section = "drive"
            in_status_message = True
            pending_key = ""
            continue
        if line == "[Identification SDF] Embedded Info Strings:":
            section = "identification"
            in_status_message = False
            pending_key = ""
            continue
        if line.startswith("["):
            section = ""
            in_status_message = False
            pending_key = ""
            continue
        if not section:
            continue
        match = re.match(r"^(\d{4})?:(.*)$", line)
        if not match:
            continue
        code, value = match.groups()
        value = value.strip()
        if in_status_message:
            if "using libredrive mode" in value.casefold():
                sections["drive"]["libredrive mode"] = value
            continue
        if code and code.startswith("80"):
            pending_key = "" if code == "8000" else value.casefold()
        elif pending_key and ((code and code.startswith("81")) or not code):
            sections[section][pending_key] = value
            pending_key = ""
    return {**sections["identification"], **sections["drive"]}


def parse_compatibility_info(
    output: str,
    *,
    manufacturer: str = "",
    product: str = "",
    revision: str = "",
) -> CompatibilityInfo:
    values: dict[str, str] = {}
    libre_values: dict[str, str] = {}
    in_libredrive = False
    for raw_line in output.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if "using libredrive mode" in line.casefold() and "libredrive mode" not in libre_values:
            libre_values["libredrive mode"] = line
        if line.casefold().startswith("libredrive information"):
            in_libredrive = True
            continue
        if line.casefold().startswith(("disc information", "no disc inserted")):
            in_libredrive = False
        if ":" not in line:
            continue
        key, value = (part.strip() for part in line.split(":", 1))
        target = libre_values if in_libredrive else values
        target[key.casefold()] = value

    libre_values.update(_parse_sdf_info(output))
    info = CompatibilityInfo(
        manufacturer=values.get("manufacturer", manufacturer),
        product=values.get("product", product),
        revision=values.get("revision", revision),
        platform=libre_values.get("drive platform", ""),
        firmware_version=libre_values.get("firmware version", ""),
        firmware_type=libre_values.get("firmware type", ""),
        firmware_support=libre_values.get("firmware support", ""),
        libredrive_status=libre_values.get("status", ""),
        libredrive_mode=libre_values.get("libredrive mode", ""),
        bd_raw_data_read=_yes(libre_values.get("bd raw data read", "")),
    )
    info.status, info.message = classify(info)
    return info


def classify(info: CompatibilityInfo) -> tuple[str, str]:
    """Summarize what a drive can rip. Every recognized drive rips Blu-ray and DVD."""
    uhd_capable = is_uhd_capable(info.product, info.platform)
    status = info.libredrive_status.casefold()
    firmware_type = info.firmware_type.casefold()
    firmware_support_no = info.firmware_support.strip().casefold() == "no"
    needs_patched = "with patched firmware" in status or firmware_support_no
    patched_firmware = (
        bool(re.search(r"\bpatched\b", firmware_type))
        and "patched version available" not in firmware_type
    )
    negated = bool(
        re.search(
            r"\b(?:disabled|not\b.*\benabled|cannot\s+be\s+enabled|can't\s+be\s+enabled)\b",
            status,
        )
    )
    enabled = bool(re.search(r"\benabled\b", status)) and not negated
    if (
        uhd_capable
        and not needs_patched
        and (enabled or patched_firmware or bool(info.libredrive_mode))
    ):
        return "ready", "Rips 4K UHD, Blu-ray and DVD"
    if uhd_capable:
        has_libredrive_signal = any(
            (
                info.libredrive_status,
                info.firmware_type,
                info.firmware_support,
                info.libredrive_mode,
            )
        )
        if not has_libredrive_signal:
            return "unknown", "MakeMKV didn't report LibreDrive status for this drive"
        return (
            "needs_firmware",
            "UHD-capable drive, but LibreDrive isn't enabled on this firmware. "
            "Blu-ray and DVD rip normally.",
        )
    if info.product or info.libredrive_status:
        return "standard", "Rips Blu-ray and DVD. Not a known 4K UHD drive."
    return "unknown", "MakeMKV didn't report enough about this drive"
