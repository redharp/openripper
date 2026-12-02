import asyncio
import sys

import pytest

from openripper.makemkv import (
    MakeMKVBackend,
    MakeMKVError,
    TitleInfo,
    ambiguous_title_pairs,
    choose_titles,
    fingerprint_disc,
    makemkv_failure,
    parse_drives,
    parse_titles,
    rip_arguments,
    successful_title_scan,
    unique_titles,
)

ROBOT_OUTPUT = """
MSG:1005,0,1,"MakeMKV v1.18.4 linux(x64-release) started","%1 started","MakeMKV"
DRV:0,2,999,1,"PIONEER BD-RW BDR-212U 1.02","DUNE_PART_TWO_2024_UHD","/dev/sr0"
DRV:1,2,999,0,"HL-DT-ST BD-RE WH16NS60 1.03","","/dev/sr1"
DRV:2,256,999,0,"","",""
TINFO:0,2,0,"MainFeature"
TINFO:0,8,0,"17"
TINFO:0,9,0,"2:46:00"
TINFO:0,11,0,"81250000000"
TINFO:0,16,0,"00800.mpls"
TINFO:0,26,0,"510,511,512"
TINFO:0,27,0,"DUNE_PART_TWO_t00.mkv"
TINFO:1,30,0,"Creating the Impossible"
TINFO:1,8,0,"6"
TINFO:1,9,0,"0:22:00"
TINFO:1,11,0,"7200000000"
TINFO:1,16,0,"00120.mpls"
TINFO:1,27,0,"DUNE_PART_TWO_t01.mkv"
"""

SUCCESSFUL_SCAN_WITH_WARNINGS = """
TINFO:0,2,0,"MainFeature"
TINFO:0,9,0,"2:46:00"
MSG:3025,16777216,3,"Short title was skipped","Title skipped","00021.m2ts"
MSG:5011,0,0,"Operation successfully completed","Operation successfully completed"
"""


def test_parse_drive_inventory() -> None:
    drives = parse_drives(ROBOT_OUTPUT)
    assert len(drives) == 2
    assert drives[0].disc_name == "DUNE_PART_TWO_2024_UHD"
    assert drives[0].state == "ready"
    assert drives[1].state == "empty"
    assert drives[0].id.startswith("drive-")


def test_parse_title_metadata() -> None:
    titles = parse_titles(ROBOT_OUTPUT)
    assert len(titles) == 2
    assert titles[0].duration_seconds == 9960
    assert titles[0].size_bytes == 81_250_000_000
    assert titles[0].playlist == "00800.mpls"
    assert titles[0].segment_map == "510,511,512"
    assert titles[1].name == "Creating the Impossible"


def test_smart_mode_selects_movie_main_feature() -> None:
    titles = parse_titles(ROBOT_OUTPUT)
    selected = choose_titles(titles, min_seconds=1200, mode="smart")
    assert [title.index for title in selected] == [0]
    assert titles[0].selected is True
    assert titles[1].selected is False


def test_smart_movie_does_not_replace_the_feature_with_an_extras_cluster() -> None:
    titles = [
        TitleInfo(index=index, duration_seconds=duration)
        for index, duration in enumerate((5100, 1350, 1400, 1450))
    ]
    selected = choose_titles(titles, min_seconds=1200, mode="smart", media_type="movie")
    assert [title.index for title in selected] == [0]


def test_smart_mode_selects_episodic_cluster() -> None:
    titles = parse_titles(ROBOT_OUTPUT)
    for index, seconds in enumerate([2700, 2680, 2750, 2710]):
        copy = type(titles[0])(index=index + 10, duration_seconds=seconds)
        titles.append(copy)
    selected = choose_titles(titles, min_seconds=1200, mode="smart")
    assert {title.index for title in selected} == {10, 11, 12, 13}


def test_fingerprint_is_stable() -> None:
    titles = parse_titles(ROBOT_OUTPUT)
    assert fingerprint_disc("DUNE", titles) == fingerprint_disc("DUNE", titles)
    assert fingerprint_disc("DUNE", titles) != fingerprint_disc("DUNE_2", titles)


def test_successful_title_scan_requires_completion_and_title_data() -> None:
    assert successful_title_scan(SUCCESSFUL_SCAN_WITH_WARNINGS) is True
    assert successful_title_scan('MSG:5011,0,0,"Operation successfully completed"') is False
    assert successful_title_scan('TINFO:0,2,0,"MainFeature"') is False


def test_rip_uses_same_unfiltered_title_indexes_as_scan(tmp_path) -> None:
    arguments = rip_arguments("/dev/sr0", 20, tmp_path)
    assert "--minlength=0" in arguments
    assert "--progress=-same" in arguments
    assert arguments[-4:] == ("mkv", "dev:/dev/sr0", "20", str(tmp_path))


def test_makemkv_failure_keeps_the_actionable_tail() -> None:
    messages = [f"line {index}" for index in range(20)]
    failure = makemkv_failure(messages, "No MKV was created")
    assert failure.startswith("No MKV was created\nline 8")
    assert failure.endswith("line 19")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("output", "expected"),
    [
        ('MSG:5053,1544,1,"Start evaluation?"\nTCOUNT:0', "MakeMKV activation required"),
        ('MSG:5010,0,0,"Disc read error"\nTCOUNT:0', "Disc read error"),
    ],
)
async def test_empty_scan_exposes_cause(monkeypatch, output, expected):
    backend = MakeMKVBackend("makemkvcon")

    async def capture(*args, **kwargs):
        return output

    monkeypatch.setattr(backend, "_capture", capture)
    with pytest.raises(MakeMKVError, match=expected):
        await backend.scan_disc("/dev/sr0")


@pytest.mark.asyncio
async def test_capture_preserves_a_successful_robot_scan_with_warning_exit():
    python = getattr(sys, "_base_executable", sys.executable)
    backend = MakeMKVBackend(python)
    output = await backend._capture(
        "-c",
        f"print({SUCCESSFUL_SCAN_WITH_WARNINGS!r}); raise SystemExit(1)",
        operation="disc scan",
        timeout=10,
        accept_successful_title_scan=True,
    )
    assert parse_titles(output)[0].name == "MainFeature"


@pytest.mark.asyncio
@pytest.mark.parametrize("stop", ["overflow", "timeout", "cancel"])
async def test_capture_stops_a_real_child_and_keeps_scan_diagnostics(monkeypatch, stop):
    python = getattr(sys, "_base_executable", sys.executable)
    backend = MakeMKVBackend(python)
    native_spawn = asyncio.create_subprocess_exec
    spawned = asyncio.Event()
    child = None

    async def spawn(*args, **kwargs):
        nonlocal child
        child = await native_spawn(*args, **kwargs)
        spawned.set()
        return child

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr("openripper.makemkv.CAPTURE_LIMIT_BYTES", 256 * 1024)
    if stop == "overflow":
        script = (
            "import sys\nwhile True:\n"
            "\tsys.stdout.buffer.write(b'MSG:2003,0,0,\"Disc read error\"\\n' * 2000)\n"
            "\tsys.stdout.buffer.flush()"
        )
    else:
        script = 'import time; print("Drive has not returned", flush=True); time.sleep(20)'

    task = asyncio.create_task(
        backend._capture(
            "-c", script, operation="disc scan", timeout=2 if stop == "timeout" else 10
        )
    )
    if stop == "cancel":
        await asyncio.wait_for(spawned.wait(), timeout=5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=5)
    else:
        message = "too much output" if stop == "overflow" else "timed out"
        evidence = "Disc read error" if stop == "overflow" else "Drive has not returned"
        with pytest.raises(MakeMKVError, match=message) as error:
            await asyncio.wait_for(task, timeout=12)
        assert str(error.value).count(evidence) == 1
        assert len(str(error.value)) < 1000
    assert child is not None and child.returncode is not None


def episodic_alternates():
    return [
        TitleInfo(
            index=i,
            duration_seconds=seconds,
            size_bytes=size,
            playlist=playlist,
            segment_map=segments,
            chapters=chapters,
        )
        for i, seconds, size, playlist, segments, chapters in [
            (4, 4293, 35_646_842_880, "00801.mpls", "56", 11),
            (11, 4293, 35_646_842_880, "00201.mpls", "56", 11),
            (71, 4293, 35_646_842_880, "00056.m2ts", "", 0),
            (3, 3756, 31_082_194_944, "00802.mpls", "57", 8),
            (74, 3756, 31_082_194_944, "00057.m2ts", "", 0),
            (2, 3232, 26_790_211_584, "00803.mpls", "68", 9),
            (73, 3232, 26_790_211_584, "00068.m2ts", "", 0),
        ]
    ]


def test_smart_tv_selects_authored_episodes_once():
    titles = episodic_alternates()
    selected = choose_titles(titles, min_seconds=1200, media_type="tv")
    assert {t.index for t in selected} == {2, 3, 4}
    assert sum(t.size_bytes for t in selected) == 93_519_249_408
    assert not ambiguous_title_pairs(selected)
    assert {t.index for t in titles if t.selected} == {2, 3, 4}


def test_equal_size_runtime_is_not_proof_of_duplicate_content():
    titles = [
        TitleInfo(index=i, duration_seconds=2700, size_bytes=1000, segment_map=segments)
        for i, segments in enumerate(["1,2", "2,1", "3,4"])
    ]
    assert len(unique_titles(titles)) == 3
    assert not ambiguous_title_pairs(titles)
    titles[0].segment_map = ""
    assert len(unique_titles(titles)) == 3
    assert ambiguous_title_pairs(titles)


def test_missing_maps_preserve_all_alternates_for_review():
    titles = episodic_alternates()
    for title in titles:
        title.segment_map = ""
    selected = choose_titles(titles, min_seconds=1200, media_type="tv")
    assert len(selected) == 7
    assert ambiguous_title_pairs(selected)


def test_all_mode_preserves_alternates_and_tv_can_select_two_episodes():
    assert len(choose_titles(episodic_alternates(), min_seconds=1200, mode="all")) == 7
    episodes = [TitleInfo(index=i, duration_seconds=2700 + i) for i in range(2)]
    assert len(choose_titles(episodes, min_seconds=1200, media_type="tv")) == 2


@pytest.mark.asyncio
async def test_read_errors_are_reported_while_process_is_still_running(tmp_path, monkeypatch):
    stream = asyncio.StreamReader()
    # Distinct current (500) and total (100) prove overall progress uses total / maximum.
    stream.feed_data(b'PRGV:500,100,1000\nMSG:2003,0,0,"Read failed"\n')
    stream.feed_eof()
    reports = []

    class Process:
        stdout = stream
        returncode = None

        async def wait(self):
            assert reports[-1] == (0, "Disc read error; MakeMKV is retrying")
            (tmp_path / "test.mkv").write_bytes(b"video")
            self.returncode = 0
            return 0

    async def spawn(*args, **kwargs):
        return Process()

    async def report(value, message):
        reports.append((value, message))

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    assert (
        await MakeMKVBackend().rip_title("/dev/sr0", 0, tmp_path, report) == tmp_path / "test.mkv"
    )
    assert reports[0] == (0.1, "Ripping title")


def test_parse_titles_survives_embedded_nul_bytes() -> None:
    output = 'TINFO:0,2,0,"Main\x00Feature"\nTINFO:0,9,0,"1:30:00"\n'
    titles = parse_titles(output)
    assert len(titles) == 1
    assert titles[0].name == "MainFeature"
    assert titles[0].duration_seconds == 5400


@pytest.mark.asyncio
async def test_rip_title_skips_profile_when_keeping_all_tracks(tmp_path, monkeypatch):
    from openripper.config import Settings

    recorded_args = []

    async def spawn(*args, **kwargs):
        recorded_args.append(args)
        stream = asyncio.StreamReader()
        stream.feed_eof()

        class Process:
            stdout = stream
            returncode = 0

            async def wait(self):
                (tmp_path / f"out_{len(recorded_args)}.mkv").write_bytes(b"video")
                return 0

        return Process()

    async def report(value, message):
        pass

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    all_tracks = MakeMKVBackend(settings=Settings(audio_mode="all", subtitle_mode="all"))
    await all_tracks.rip_title("/dev/sr0", 0, tmp_path, report)
    assert not any(arg.startswith("--profile=") for arg in recorded_args[0])

    filtered = MakeMKVBackend(settings=Settings(audio_mode="all", subtitle_mode="preferred"))
    await filtered.rip_title("/dev/sr0", 0, tmp_path, report)
    assert any(arg.startswith("--profile=") for arg in recorded_args[1])


@pytest.mark.asyncio
async def test_compatibility_info_guards_empty_device_and_uses_product_hint(monkeypatch):
    backend = MakeMKVBackend()
    with pytest.raises(MakeMKVError, match="No optical device"):
        await backend.compatibility_info("")

    sdf_only = """
[Drive Specific SDF] Embedded Info Strings:
8000:LibreDrive Information
8013:Status
8105:Enabled
8001:Drive platform
:RS9330
8006:BD raw data read
8100:Yes
"""

    async def capture(*args, **kwargs):
        return sdf_only

    monkeypatch.setattr(backend, "_capture", capture)
    info = await backend.compatibility_info("F:", product_hint="PIONEER BD-RW BDR-212UBK")
    assert info.status == "ready"
    assert "BDR-212UBK" in info.product


@pytest.mark.asyncio
async def test_eject_converts_missing_binary_to_makemkv_error(monkeypatch):
    async def missing(*args, **kwargs):
        raise FileNotFoundError("eject")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", missing)
    with pytest.raises(MakeMKVError, match="Unable to open the tray"):
        await MakeMKVBackend().eject("/dev/sr0")


@pytest.mark.asyncio
async def test_rip_title_ignores_opening_progress_until_saving_starts(tmp_path, monkeypatch):
    """Opening/analyzing PRGV 100% must not jump rip progress before MKV saving begins."""
    stream = asyncio.StreamReader()
    stream.feed_data(
        b'PRGT:3007,0,"Opening Blu-ray disc"\n'
        b'PRGC:3007,0,"Opening Blu-ray disc"\n'
        b"PRGV:0,0,65536\n"
        b'PRGC:3301,0,"Processing title sets"\n'
        b"PRGV:32768,32768,65536\n"
        b'PRGC:5018,0,"Scanning contents"\n'
        b"PRGV:65536,65536,65536\n"
        b'PRGT:0,0,""\n'
        b'PRGC:0,0,""\n'
        b"PRGV:0,0,65536\n"
        b'PRGT:5015,0,"Saving 1 titles into directory /tmp/stage"\n'
        b'PRGC:5024,0,"Saving to MKV file"\n'
        b"PRGV:0,0,65536\n"
        b"PRGV:16384,16384,65536\n"
        b"PRGV:65536,65536,65536\n"
    )
    stream.feed_eof()
    reports: list[tuple[float, str]] = []

    class Process:
        stdout = stream
        returncode = None

        async def wait(self):
            (tmp_path / "episode.mkv").write_bytes(b"video")
            self.returncode = 0
            return 0

    async def spawn(*args, **kwargs):
        return Process()

    async def report(value: float, message: str):
        reports.append((value, message))

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    await MakeMKVBackend().rip_title("/dev/sr0", 6, tmp_path, report)

    assert reports == [
        (0.0, "Opening Blu-ray disc"),
        (0.0, "Processing title sets"),
        (0.0, "Scanning contents"),
        (0.0, "Saving to MKV file"),
        (0.25, "Ripping title"),
        (1.0, "Ripping title"),
    ]


@pytest.mark.asyncio
async def test_rip_title_accepts_two_field_prgt_saving_phase(tmp_path, monkeypatch):
    stream = asyncio.StreamReader()
    stream.feed_data(
        b'PRGT:3007,"Opening Blu-ray disc"\n'
        b"PRGV:65536,65536,65536\n"
        b'PRGT:5024,"Saving to MKV file"\n'
        b"PRGV:32768,32768,65536\n"
    )
    stream.feed_eof()
    reports: list[tuple[float, str]] = []

    class Process:
        stdout = stream
        returncode = 0

        async def wait(self):
            (tmp_path / "episode.mkv").write_bytes(b"video")
            return 0

    async def spawn(*args, **kwargs):
        return Process()

    async def report(value: float, message: str):
        reports.append((value, message))

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    await MakeMKVBackend().rip_title("/dev/sr0", 0, tmp_path, report)

    assert reports == [
        (0.0, "Opening Blu-ray disc"),
        (0.5, "Ripping title"),
    ]


@pytest.mark.asyncio
async def test_scan_disc_streams_live_progress_before_process_exit(monkeypatch):
    """Disc scan must pass --progress=-same and stream PRGT/PRGC/PRGV updates before exit."""
    stream = asyncio.StreamReader()
    recorded_args: list[tuple[str, ...]] = []
    reports: list[tuple[float, str]] = []
    saw_live_reports_before_wait = False

    class Process:
        stdout = stream
        returncode = None

        async def wait(self):
            nonlocal saw_live_reports_before_wait
            saw_live_reports_before_wait = len(reports) >= 4
            self.returncode = 0
            return 0

    async def spawn(*args, **kwargs):
        recorded_args.append(args)
        # Split a line across two chunks to verify incremental line assembly.
        stream.feed_data(
            b'MSG:1011,0,1,"Using LibreDrive mode (v06.3 id=1234)"\n'
            b'PRGT:3007,0,"Opening Blu-ray disc"\n'
            b"PRGV:0,0,65536\n"
            b'PRGC:3301,0,"Processing title sets"\n'
            b"PRGV:32768,3276"
        )
        stream.feed_data(
            b"8,65536\n"
            b'PRGC:5018,0,"Scanning contents"\n'
            b"PRGV:65536,65536,65536\n"
            b'PRGT:0,0,""\n'
            b"PRGV:0,0,65536\n"
            b'TINFO:6,2,0,"Game Of Thrones Season 4 Disc 4"\n'
            b'TINFO:6,8,0,"8"\n'
            b'TINFO:6,9,0,"1:05:22"\n'
            b'TINFO:6,11,0,"39820000000"\n'
            b'TINFO:6,16,0,"00800.mpls"\n'
            b'TINFO:6,26,0,"0"\n'
        )
        stream.feed_eof()
        return Process()

    async def on_progress(fraction: float, label: str):
        reports.append((fraction, label))

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    backend = MakeMKVBackend("makemkvcon")
    titles = await backend.scan_disc("/dev/sr99", progress=on_progress)

    assert "--progress=-same" in recorded_args[0]
    assert "--minlength=0" in recorded_args[0]
    assert saw_live_reports_before_wait is True
    assert backend.libredrive_confirmed("/dev/sr99") is True
    assert [title.index for title in titles] == [6]
    assert reports == [
        (0.0, "Opening Blu-ray disc"),
        (0.0, "Processing title sets"),
        (0.5, "Processing title sets"),
        (0.5, "Scanning contents"),
        (1.0, "Scanning contents"),
    ]


def test_smart_tv_single_episode_finale_disc_selects_uhd_episode_over_bonuses() -> None:
    """GOTUHD_S4_D4_B5: 1 UHD finale + 1080p bonuses & bare .m2ts must select only the episode."""
    titles = [
        TitleInfo(
            index=6,
            duration_seconds=3922,
            size_bytes=39_820_000_000,
            chapters=8,
            playlist="00800.mpls",
            segment_map="0",
        ),
        TitleInfo(
            index=7,
            duration_seconds=3163,
            size_bytes=6_790_000_000,
            chapters=16,
            playlist="00305.mpls",
            segment_map="61,62,63,64,65,66,67,68,69,70,71,72,73,74,75,76",
        ),
        TitleInfo(
            index=8,
            duration_seconds=1502,
            size_bytes=3_340_000_000,
            chapters=3,
            playlist="00300.mpls",
            segment_map="1",
        ),
        TitleInfo(
            index=34,
            duration_seconds=1777,
            size_bytes=3_830_000_000,
            chapters=0,
            playlist="00060.m2ts",
            segment_map="60",
        ),
        TitleInfo(
            index=36,
            duration_seconds=2231,
            size_bytes=4_820_000_000,
            chapters=0,
            playlist="00059.m2ts",
            segment_map="59",
        ),
        TitleInfo(
            index=48,
            duration_seconds=3922,
            size_bytes=39_820_000_000,
            chapters=0,
            playlist="00000.m2ts",
            segment_map="0",
        ),
    ]
    selected = choose_titles(titles, min_seconds=1200, mode="smart", media_type="tv")
    assert [title.index for title in selected] == [6]
    assert [title.index for title in titles if title.selected] == [6]

    # Even if a low-bitrate bonus documentary is longer than the UHD finale, keep the episode.
    longer_bonus_disc = [
        TitleInfo(
            index=6,
            duration_seconds=3300,
            size_bytes=33_000_000_000,
            chapters=8,
            playlist="00800.mpls",
            segment_map="0",
        ),
        TitleInfo(
            index=7,
            duration_seconds=4500,
            size_bytes=8_000_000_000,
            chapters=12,
            playlist="00305.mpls",
            segment_map="10,11",
        ),
    ]
    selected_longer = choose_titles(
        longer_bonus_disc, min_seconds=1200, mode="smart", media_type="tv"
    )
    assert [title.index for title in selected_longer] == [6]


def test_smart_tv_multi_episode_uhd_disc_keeps_all_episodes_and_excludes_bonuses() -> None:
    """Multi-episode UHD discs must keep every main episode while dropping lower-tier extras."""
    three_ep_disc = [
        TitleInfo(
            index=1,
            duration_seconds=3495,
            size_bytes=33_100_000_000,
            chapters=10,
            playlist="00800.mpls",
            segment_map="1",
        ),
        TitleInfo(
            index=2,
            duration_seconds=3416,
            size_bytes=32_300_000_000,
            chapters=8,
            playlist="00802.mpls",
            segment_map="2",
        ),
        TitleInfo(
            index=3,
            duration_seconds=3157,
            size_bytes=30_500_000_000,
            chapters=8,
            playlist="00801.mpls",
            segment_map="3",
        ),
        TitleInfo(
            index=9,
            duration_seconds=2100,
            size_bytes=4_500_000_000,
            chapters=4,
            playlist="00300.mpls",
            segment_map="20",
        ),
        TitleInfo(
            index=10,
            duration_seconds=1800,
            size_bytes=3_900_000_000,
            chapters=0,
            playlist="00021.m2ts",
            segment_map="21",
        ),
    ]
    selected = choose_titles(three_ep_disc, min_seconds=1200, mode="smart", media_type="tv")
    assert [title.index for title in selected] == [1, 2, 3]

    # 2-episode UHD disc where 3 lower-bitrate bonuses outnumber the real episodes.
    two_ep_disc = [
        TitleInfo(
            index=1,
            duration_seconds=3500,
            size_bytes=34_000_000_000,
            chapters=9,
            playlist="00800.mpls",
            segment_map="1",
        ),
        TitleInfo(
            index=2,
            duration_seconds=3300,
            size_bytes=32_000_000_000,
            chapters=8,
            playlist="00801.mpls",
            segment_map="2",
        ),
        TitleInfo(
            index=7,
            duration_seconds=1900,
            size_bytes=4_100_000_000,
            chapters=5,
            playlist="00301.mpls",
            segment_map="10",
        ),
        TitleInfo(
            index=8,
            duration_seconds=1850,
            size_bytes=3_900_000_000,
            chapters=4,
            playlist="00302.mpls",
            segment_map="11",
        ),
        TitleInfo(
            index=9,
            duration_seconds=1950,
            size_bytes=4_200_000_000,
            chapters=0,
            playlist="00012.m2ts",
            segment_map="12",
        ),
    ]
    selected_two = choose_titles(two_ep_disc, min_seconds=1200, mode="smart", media_type="tv")
    assert [title.index for title in selected_two] == [1, 2]
