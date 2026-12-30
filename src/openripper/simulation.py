"""Simulated optical drives and placeholder output for the dashboard demo."""

import asyncio
from dataclasses import dataclass
from pathlib import Path

from .compatibility import CompatibilityInfo
from .ripper import DriveInfo, ProgressCallback, StatsCallback, TitleInfo

_TITLE_BYTES = (81_250_000_000, 7_200_000_000)


@dataclass(frozen=True)
class _Disc:
    drive: str
    title: str
    year: int
    duration: int
    size: int
    transfer_seconds: int

    @property
    def label(self) -> str:
        return f"{self.title.upper().replace(' ', '_')}_{self.year}"


_SHOWCASE = {
    "/dev/sr0": _Disc("PIONEER BD-RW BDR-212U", "Afterlight", 2025, 7416, 44_100_000_000, 140),
    "/dev/sr1": _Disc("HL-DT-ST BD-RE WH16NS60", "Northbound", 2023, 6642, 65_400_000_000, 330),
    "/dev/sr2": _Disc("ASUS BW-16D1HT", "Night Run", 2024, 5889, 38_600_000_000, 184),
}


class SimulationBackend:
    def __init__(self, *, showcase: bool = False):
        self._discs = _SHOWCASE if showcase else {}

    async def list_drives(self) -> list[DriveInfo]:
        if self._discs:
            return [
                DriveInfo(
                    id=f"drive-showcase-{index}",
                    disc_index=index,
                    name=disc.drive,
                    device=device,
                    disc_name=disc.label,
                    state="ready",
                    status_text="Disc ready",
                )
                for index, (device, disc) in enumerate(self._discs.items())
            ]
        return [
            DriveInfo(
                id="drive-demo-pioneer",
                disc_index=0,
                name="PIONEER BD-RW BDR-212U",
                device="/dev/sr0",
                disc_name="DUNE_PART_TWO_2024_UHD",
                state="ready",
                status_text="Disc ready",
            ),
            DriveInfo(
                id="drive-demo-lg",
                disc_index=1,
                name="HL-DT-ST BD-RE WH16NS60",
                device="/dev/sr1",
                disc_name="",
                state="empty",
                status_text="Waiting for a disc",
            ),
        ]

    async def scan_disc(
        self, device: str, progress: ProgressCallback | None = None
    ) -> list[TitleInfo]:
        if progress is not None:
            await progress(0.0, "Opening disc")
            await asyncio.sleep(0.4)
            await progress(0.5, "Scanning titles")
            await asyncio.sleep(0.4)
            await progress(1.0, "Scanning titles")
        else:
            await asyncio.sleep(0.8)
        if disc := self._discs.get(device):
            return [
                TitleInfo(
                    index=0,
                    name=disc.title,
                    duration_seconds=disc.duration,
                    size_bytes=disc.size,
                    chapters=18,
                    playlist="00800.mpls",
                    source_filename="title_00.mkv",
                    recommended=True,
                )
            ]
        return [
            TitleInfo(
                index=0,
                name="MainFeature",
                duration_seconds=9960,
                size_bytes=_TITLE_BYTES[0],
                chapters=17,
                playlist="00800.mpls",
                source_filename="DUNE_PART_TWO_t00.mkv",
            ),
            TitleInfo(
                index=1,
                name="Creating the Impossible",
                duration_seconds=1320,
                size_bytes=_TITLE_BYTES[1],
                chapters=6,
                playlist="00120.mpls",
                source_filename="DUNE_PART_TWO_t01.mkv",
            ),
        ]

    async def rip_title(
        self,
        device: str,
        title_index: int,
        destination: Path,
        progress: ProgressCallback,
        *,
        expected_selection: str | None = None,
        keydb_path: str | None = None,
        on_stats: StatsCallback | None = None,
    ) -> Path:
        destination.mkdir(parents=True, exist_ok=True)
        disc = self._discs.get(device)
        total = disc.size if disc else _TITLE_BYTES[title_index]
        steps, interval = (disc.transfer_seconds * 2, 0.5) if disc else (20, 0.125)
        for step in range(1, steps + 1):
            await asyncio.sleep(interval)
            fraction = step / steps
            phase = "Reading Blu-ray" if step < steps else "Finalizing MKV"
            if on_stats is not None:
                done = round(total * fraction)
                # Each wall second in the showcase represents 12 seconds of optical reads.
                rate = (
                    round(total / (disc.transfer_seconds * 12))
                    if disc
                    else 18_000_000 + 350_000 * step
                )
                await on_stats(
                    {
                        "phase": phase,
                        "fraction": fraction,
                        "bytes_done": done,
                        "total_bytes": total,
                        "bytes_per_sec": rate,
                        "eta_seconds": round((total - done) / rate),
                    }
                )
            await progress(fraction, phase)
        output = destination / f"title_{title_index:02d}.mkv"
        with output.open("xb") as stream:
            stream.write(b"OPENRIPPER SIMULATION\n")
        return output

    async def eject(self, device: str) -> None:
        await asyncio.sleep(0.1)

    async def compatibility_info(self, device: str, product_hint: str = "") -> CompatibilityInfo:
        await asyncio.sleep(0.1)
        if disc := self._discs.get(device):
            manufacturer, product = disc.drive.split(" ", 1)
            return CompatibilityInfo(
                manufacturer=manufacturer,
                product=product,
                status="ready",
                message="Simulated Blu-ray drive",
            )
        if device == "/dev/sr0":
            return CompatibilityInfo(
                manufacturer="PIONEER",
                product="BD-RW BDR-212UBK",
                revision="1.02",
                firmware_version="1.02",
                bd_raw_data_read=True,
                status="ready",
                message="Ready for 4K UHD and Blu-ray",
            )
        return CompatibilityInfo(
            manufacturer="HL-DT-ST",
            product="BD-RE WH16NS60",
            revision="1.05",
            firmware_version="1.05",
            status="needs_firmware",
            message="This demo drive needs compatible firmware for 4K UHD.",
        )
