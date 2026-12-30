import pytest

from openripper.output import render_name, validate_template


@pytest.mark.parametrize("template", ["../{title}", "{title.__class__}", "{missing}", "{title!r}"])
def test_naming_rejects_paths_and_unsupported_expressions(template):
    with pytest.raises(ValueError):
        validate_template(template)


def test_naming_formats_episodes_and_sanitizes_source():
    assert (
        render_name("{title} - S{season:02d}E{episode:02d}", title="My:Show", season=2, episode=3)
        == "My - Show - S02E03"
    )
    validate_template("{disc}")
    assert (
        render_name("{disc}", disc="HARRY_POTTER_CHAMBER_SECRETS") == "HARRY_POTTER_CHAMBER_SECRETS"
    )
