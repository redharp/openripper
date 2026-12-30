from openripper.ripper import (
    TitleInfo,
    ambiguous_title_pairs,
    choose_titles,
    fingerprint_disc,
    unique_titles,
)


def feature_and_extra():
    return [
        TitleInfo(index=0, duration_seconds=9960, size_bytes=81_250_000_000, playlist="00800.mpls"),
        TitleInfo(index=1, duration_seconds=1320, size_bytes=7_200_000_000, playlist="00120.mpls"),
    ]


def test_smart_mode_selects_movie_main_feature() -> None:
    titles = feature_and_extra()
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
    titles = feature_and_extra()
    for index, seconds in enumerate([2700, 2680, 2750, 2710]):
        copy = type(titles[0])(index=index + 10, duration_seconds=seconds)
        titles.append(copy)
    selected = choose_titles(titles, min_seconds=1200, mode="smart")
    assert {title.index for title in selected} == {10, 11, 12, 13}


def test_fingerprint_is_stable() -> None:
    titles = feature_and_extra()
    fingerprint = fingerprint_disc("DUNE", titles)
    titles[0].selected = True
    assert fingerprint_disc("DUNE", titles) == fingerprint
    titles[0].playlist = "00801.mpls"
    assert fingerprint_disc("DUNE", titles) != fingerprint
    assert fingerprint_disc("DUNE", titles) != fingerprint_disc("DUNE_2", titles)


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
