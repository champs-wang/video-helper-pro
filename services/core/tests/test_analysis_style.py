"""Tests for AI analysis style customization."""

import pytest

from core.app.pipeline.analysis_style import (
    DEFAULT_STYLE,
    VALID_STYLES,
    normalize_style,
    style_prefix,
)
from core.app.pipeline.llm_plan import build_plan_request


def test_valid_styles_are_expected():
    assert set(VALID_STYLES) == {"balanced", "academic", "casual", "key_points"}
    assert DEFAULT_STYLE == "balanced"


@pytest.mark.parametrize(
    "raw, expected",
    [
        (None, "balanced"),
        ("", "balanced"),
        ("  ACADEMIC  ", "academic"),
        ("key_points", "key_points"),
        ("Key Points", "balanced"),
        ("bogus", "balanced"),
    ],
)
def test_normalize_style(raw, expected):
    assert normalize_style(raw) == expected


def test_balanced_has_no_prefix():
    assert style_prefix("balanced") == ""


@pytest.mark.parametrize(
    "style, needle",
    [
        ("academic", "Use precise, formal language"),
        ("casual", "plain everyday language"),
        ("key_points", "key-point extraction"),
    ],
)
def test_non_balanced_styles_have_prefix(style, needle):
    prefix = style_prefix(style)
    assert prefix.startswith(" Analysis style:")
    assert needle in prefix


def test_build_plan_request_injects_style_into_system_prompt():
    request = build_plan_request(
        transcript={"segments": [{"text": "hello world"}]},
        analysis_style="key_points",
    )
    system_msg = request["messages"][0]["content"]
    assert "key-point extraction" in system_msg


def test_build_plan_request_default_is_balanced():
    request = build_plan_request(transcript={"segments": [{"text": "hello world"}]})
    system_msg = request["messages"][0]["content"]
    assert " Analysis style:" not in system_msg
