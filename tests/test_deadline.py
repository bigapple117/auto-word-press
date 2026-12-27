from datetime import date

import pytest

from src.deadline import expired_on


def test_expired_explicit_year_period_and_inline():
    w = date(2026, 12, 1)
    today = date(2026, 12, 27)
    assert expired_on("신청 기간: 2026년 12월 1일 ~ 2026년 12월 20일", w, today) == date(2026, 12, 20)
    assert expired_on("접수 기간: 2026.12.01 ~ 2026.12.20.", w, today) == date(2026, 12, 20)
    assert expired_on("신청 기간: 2026년 12월 1일부터 2026년 12월 20일까지", w, today) == date(2026, 12, 20)
    assert expired_on("2026년 12월 20일(일) 18시까지 온라인 신청해야 합니다.", w, today) == date(2026, 12, 20)
    assert expired_on("신청 마감일: 2026년 12월 20일", w, today) == date(2026, 12, 20)
    assert expired_on("2026년 12월 20일 접수 마감", w, today) == date(2026, 12, 20)


def test_deadline_day_itself_and_future_are_not_expired():
    w = date(2026, 12, 1)
    assert expired_on("신청 기간: 2026년 12월 1일 ~ 2026년 12월 27일", w, date(2026, 12, 27)) is None
    assert expired_on("신청 마감: 2026년 12월 28일", w, date(2026, 12, 27)) is None


def test_year_inferred_from_start_and_year_rollover():
    # 시작일 연도 상속 + 해 넘김
    assert expired_on(
        "신청 기간: 2026년 12월 20일 ~ 1월 7일",
        written=date(2026, 12, 20),
        today=date(2027, 1, 8),
    ) == date(2027, 1, 7)
    assert expired_on(
        "신청 기간: 2026년 12월 20일 ~ 1월 7일",
        written=date(2026, 12, 20),
        today=date(2027, 1, 7),
    ) is None

    # 시작일·마감일 모두 연도 없음 + 해 넘김(written 기준 6개월 이내)
    assert expired_on(
        "신청 기간: 12월 20일 ~ 1월 7일",
        written=date(2026, 12, 20),
        today=date(2027, 1, 8),
    ) == date(2027, 1, 7)
    assert expired_on(
        "1월 7일(목) 오후 6시까지 신청하세요.",
        written=date(2026, 12, 27),
        today=date(2027, 1, 8),
    ) == date(2027, 1, 7)


def test_no_year_more_than_6_months_after_written_is_ambiguous():
    # 6개월 넘게 뒤 -> 애매하므로 None
    assert expired_on(
        "8월 15일까지 신청하세요.",
        written=date(2026, 12, 27),
        today=date(2027, 9, 1),
    ) is None
    # written보다 앞 날짜(연도 없음) -> 다음 해로 넘어가 6개월 초과 -> None
    assert expired_on(
        "12월 20일까지 신청하세요.",
        written=date(2026, 12, 27),
        today=date(2027, 1, 10),
    ) is None
    # 정확히 6개월은 허용, 6개월 + 1일은 None
    assert expired_on(
        "7월 15일까지 신청하세요.",
        written=date(2026, 1, 15),
        today=date(2026, 7, 16),
    ) == date(2026, 7, 15)
    assert expired_on(
        "7월 16일까지 신청하세요.",
        written=date(2026, 1, 15),
        today=date(2026, 7, 20),
    ) is None


def test_multiple_deadlines_returns_latest_or_none_if_any_open():
    w = date(2026, 12, 1)
    text_all_past = "온라인 신청 마감: 2026년 12월 10일. 방문 신청 마감: 2026년 12월 20일."
    assert expired_on(text_all_past, w, date(2026, 12, 27)) == date(2026, 12, 20)

    text_one_open = "온라인 신청 마감: 2026년 12월 10일. 방문 신청 마감: 2026년 12월 27일."
    assert expired_on(text_one_open, w, date(2026, 12, 27)) is None


def test_future_start_date_returns_none():
    w = date(2026, 12, 1)
    assert expired_on("신청 마감: 2026년 12월 20일. 2027년 1월 5일부터 신청 가능합니다.", w, date(2026, 12, 27)) is None
    assert expired_on("신청 마감: 2026년 12월 20일. 신청 시작일: 2027년 1월 2일", w, date(2026, 12, 27)) is None


@pytest.mark.parametrize("phrase", [
    "상시 접수 가능합니다.",
    "수시로 신청할 수 있습니다.",
    "연중 신청을 받습니다.",
    "언제든 신청하세요.",
    "예산 소진 전까지 접수합니다.",
    "소진 시 조기 마감됩니다.",
    "매년 신청할 수 있습니다.",
    "매월 1일에 접수합니다.",
    "매달 지원됩니다.",
    "분기별 신청입니다.",
    "정기 신청 대상입니다.",
    "반기 신청도 가능합니다.",
    "기한 후 신청이 가능합니다.",
    "추가 모집이 예정되어 있습니다.",
    "추가 접수가 열립니다.",
    "추가 신청 기간이 있습니다.",
    "2차 접수가 이어집니다.",
    "3차 모집을 기다리세요.",
    "다음 신청을 노려 보세요.",
    "하반기에도 열립니다.",
    "별도 공고를 확인하세요.",
    "기간 연장 가능합니다.",
])
def test_repeat_or_extra_phrases_prevent_expiry(phrase):
    text = f"신청 기간: 2026년 12월 1일 ~ 2026년 12월 20일. {phrase}"
    assert expired_on(text, date(2026, 12, 1), date(2026, 12, 27)) is None


def test_non_application_dates_are_ignored():
    w = date(2026, 11, 1)
    today = date(2026, 12, 27)
    # 사용기간·지급일·서류 보완·발표일만 있으면 마감이 아니다
    non_apply_only = (
        "사용 기간: 2026년 11월 1일 ~ 2026년 12월 10일. "
        "지급일: 2026년 12월 15일. "
        "서류 보완은 2026년 12월 5일까지 접수합니다. "
        "발표일: 2026년 12월 20일."
    )
    assert expired_on(non_apply_only, w, today) is None

    # 신청 기간 뒤에 미래 사용기간·지급일·발표일이 붙어 있어도 신청 마감(12월 20일)만 본다
    mixed = (
        "신청 기간: 2026년 12월 1일 ~ 2026년 12월 20일\n"
        "사용 기간: 2026년 12월 21일 ~ 2027년 3월 31일\n"
        "지급일: 2027년 1월 15일, 결과 발표: 2027년 1월 10일"
    )
    assert expired_on(mixed, w, today) == date(2026, 12, 20)


def test_no_deadline_or_empty_returns_none():
    assert expired_on("", date(2026, 12, 1), date(2026, 12, 27)) is None
    assert expired_on("지원 금액은 30만 원이며 만 19세 이상이 대상입니다.", date(2026, 12, 1), date(2026, 12, 27)) is None


def test_eligibility_condition_is_not_deadline():
    text = "2026년 6월 1일까지 신청한 사람은 6월분부터 받습니다."
    assert expired_on(text, date(2026, 5, 1), date(2026, 12, 27)) is None
    assert expired_on("2026년 6월 1일까지 신청하세요.", date(2026, 5, 1), date(2026, 12, 27)) == date(2026, 6, 1)


@pytest.mark.parametrize("text", [
    "신청 마감일은 2026년 12월 20일에서 12월 31일로 연장됐습니다.",
    "2026년 12월 20일까지 신청하면 연내 지급됩니다. 이후에도 신청할 수 있습니다.",
    "2026년 12월 20일까지 신청하면 연내 지급됩니다.",
    "온라인 신청 마감은 2026년 12월 20일입니다. 방문 접수는 12월 31일까지 가능합니다.",
    "온라인 신청 마감은 2026년 12월 20일입니다. 방문 접수는 12월 말까지 가능합니다.",
    "2026년 12월 20일까지 신청하시면 연내 지급됩니다. 그 뒤에는 내년에 지급됩니다.",
    "신청 기간: 2026년 12월 1일 ~ 12월 20일. 주민센터는 2027년 1월 8일까지 받습니다.",
])
def test_extended_conditional_or_other_channel_is_not_expired(text):
    assert expired_on(text, date(2026, 12, 1), date(2026, 12, 27)) is None
