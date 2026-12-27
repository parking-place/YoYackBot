"""Announce the actual size of an adapted summary in the server's chosen voice."""

import pytest

from yoyackbot.domain import SummaryMode
from yoyackbot.notice_writer import SQLiteNoticeStore
from yoyackbot.notices import CATALOG, render, unmatched
from yoyackbot.parser import OptionKind
from yoyackbot.scope import RangeScope, shortened_notice
from yoyackbot.tone import SQLiteToneStore
from yoyackbot.tone_presets import PRESETS, preset_notices


@pytest.mark.parametrize(("scope", "subject"), [
    (RangeScope(OptionKind.HOURS, 5), "5시간 전까지"),
    (RangeScope(OptionKind.MINUTES, 37), "37분 전까지"),
    (RangeScope(OptionKind.COUNT, 250), "최근 250개 메시지만"),
])
@pytest.mark.parametrize(("mode", "word"), [
    (SummaryMode.SHORT, ""), (SummaryMode.LONG, "길게 "), (SummaryMode.DETAILED, "자세히 "),
])
def test_shortened_notice_keeps_the_actual_scope_in_every_preset(scope, subject, mode, word):
    notice = shortened_notice(scope, mode)
    assert notice == f"📚 대화가 너무 많으니 {subject} {word}요약하겠소. ✂️"
    assert unmatched(notice) == []
    for preset in PRESETS:
        localized = render(notice, preset_notices(preset.key))
        assert localized != notice and f"{subject} {word}요약" in localized
        assert "다시" not in localized and "{" not in localized
        if preset.key == "marine":
            assert "악! 해병님!" in localized


def test_saved_custom_notices_are_preserved_when_the_catalog_grows(tmp_path):
    path = tmp_path / "settings.sqlite"
    tones, notices = SQLiteToneStore(path), SQLiteNoticeStore(path)
    tone = "정중한 말투"
    version = tones.save(1, tone, expected_version=0)
    added = {
        "summary.shortened_time": "📚 대화량이 많아 {scope} 전까지 {mode}요약합니다. ✂️",
        "summary.shortened_count": "📚 대화량이 많아 최근 {count}개 메시지만 {mode}요약합니다. ✂️",
    }
    prior = {key: item.text for key, item in CATALOG.items() if key not in added}
    prior["summary.busy"] = "⏳ 먼저 요청한 요약을 처리 중입니다."
    assert notices.replace(1, version, prior)
    assert notices.pending() == [(1, version, tone, frozenset(prior))]
    notice = shortened_notice(RangeScope(OptionKind.MINUTES, 21), SummaryMode.LONG)
    assert render(notice, prior) == notice
    assert notices.add(1, version, added)
    assert notices.pending() == [] and notices.current()[1] == prior | added
    assert tones.snapshot(1) == (version, tone)
    assert render(notice, notices.current()[1]) == "📚 대화량이 많아 21분 전까지 길게 요약합니다. ✂️"
