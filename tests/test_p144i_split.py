"""Topic timestamps stay clickable across Discord message boundaries."""

import pytest

from yoyackbot.summary_format import split_body, utf16_length

URL = "https://discord.com/channels/111111111111111111/222222222222222222/333333333333333333"


@pytest.mark.parametrize("label", ["20:01", "12/25 20:01"])
def test_linked_heading_stays_intact_at_every_cut(label: str) -> None:
    heading = f"### 🥘 저녁 메뉴 [{label}]({URL})"
    budget = utf16_length(heading)
    for prefix in range(budget):
        text = ("가" * prefix + "\n" if prefix else "") + heading + "\n주제의 본문"
        parts = split_body(text, budget)
        assert "".join(parts) == text
        assert all(0 < utf16_length(part) <= budget for part in parts)
        assert sum(heading in part for part in parts) == 1


def test_long_title_can_wrap_but_the_link_must_not() -> None:
    link = f"[12/25 20:01]({URL})"
    budget = utf16_length(link)
    text = "### " + "긴제목" * 72 + f" {link}\n내용"
    parts = split_body(text, budget)
    assert "".join(parts) == text
    assert all(0 < utf16_length(part) <= budget for part in parts)
    assert link in parts


@pytest.mark.parametrize("separator", ["\n\n", "\n", "다. ", ". ", " "])
def test_break_at_budget_does_not_include_an_extra_character(separator: str) -> None:
    text = "🍚" * 8 + separator + "끝"
    budget = 16 + len(separator) - 1
    parts = split_body(text, budget)
    assert "".join(parts) == text
    assert all(0 < utf16_length(part) <= budget for part in parts)
