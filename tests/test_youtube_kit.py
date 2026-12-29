from src.content_schema import MasterContent
from src.youtube_kit import MAX_HASHTAGS, amounts, build_upload_kit, hashtags_for, numbers_missing_from_post
from tests.test_content import good_data


def content(**over):
    data = good_data()
    data.update(over)
    return MasterContent.model_validate(data)


def test_hashtags_strip_spaces_dedupe_and_keep_channel_tag():
    c = content(focus_keyword="근로 장려금", tags=["근로장려금", "홈택스", "자녀·장려금", "국세청", "세금", "환급"])
    tags = hashtags_for(c)
    assert tags[0] == "#근로장려금" and "#자녀장려금" in tags
    assert len(tags) == MAX_HASHTAGS and tags[-1] == "#잘체크" and len(set(tags)) == len(tags)


def test_kit_has_title_link_reference_and_hashtags_last():
    c = content(tags=["홈택스"])
    kit = build_upload_kit(c, "https://jalcheck.com/a/")
    assert kit.title == c.shorts.title
    assert "https://jalcheck.com/a/" in kit.description
    for text in (kit.description, kit.clip_text):         # "정보 기준: … 기준"으로 겹치지 않게
        assert "정보 기준: 2026년 정기신청(2025년 소득)\n" in text
    assert kit.description.splitlines()[-1] == " ".join(kit.hashtags)


def shorts_content(*narrations, title="연금저축 한도", meta="세액공제 한도 정리", note="2026년 기준"):
    data = good_data()
    data["shorts"]["title"] = title
    data["shorts"]["scenes"] = [dict(data["shorts"]["scenes"][0], narration=n) for n in narrations]
    data.update(meta_description=meta, reference_note=note)
    return MasterContent.model_validate(data)


def test_number_missing_from_post_is_reported_with_place():
    c = shorts_content("총급여 5,400만 원 이하라면 16.5%입니다.", "5,500만 원을 넘으면 13.2%입니다.")
    post = "<p>2026년 기준 총급여 <strong>5,500만 원</strong> 이하는 16.5%, 넘으면 13.2%</p>"
    assert numbers_missing_from_post(c, post) == ["장면 1: 5,400만"]


def test_commas_and_entities_do_not_cause_false_alarm():
    c = shorts_content("최대 148만 5천 원, 총 5,500만 원 기준", note="2026년&nbsp;기준")
    post = "<p>2026년 기준 5500만&nbsp;원 이하, 최대 148만 5천 원</p>"
    assert numbers_missing_from_post(c, post) == []


def test_numbers_inside_tag_attributes_do_not_count():
    c = shorts_content("1,200원을 돌려받습니다.")
    post = '<p>2026년</p><img width="1200" src="/a-1200.jpg">'
    assert numbers_missing_from_post(c, post) == ["장면 1: 1,200"]


def test_single_digit_integers_ignored_but_decimals_checked():
    c = shorts_content("3개월 안에 4.6% 할인")
    assert numbers_missing_from_post(c, "<p>2026년 3개월</p>") == ["장면 1: 4.6"]


def test_title_description_and_reference_are_checked_once_each():
    c = shorts_content("2026년", title="2027 새 기준", meta="2027년 바뀝니다", note="2026년 기준")
    assert numbers_missing_from_post(c, "<p>2026년</p>") == ["쇼츠 제목: 2027", "유튜브 설명: 2027"]


def test_korean_units_match_full_won_amounts_with_rounding():
    c = shorts_content("4인 가구 약 311만 원 이하", "서울 1인 최대 36만 9천 원", "최대 152만 원")
    post = "<td>3,117,474원</td><td>369,000원</td><td>1,525,000원</td><p>2026년</p>"
    assert numbers_missing_from_post(c, post) == []


def test_korean_unit_amount_with_different_value_is_reported():
    c = shorts_content("서울 1인 최대 36만 9천 원")
    assert numbers_missing_from_post(c, "<td>2026년 359,000원</td>") == ["장면 1: 36만 9천"]


def test_amounts_join_bigger_then_smaller_units():
    got = [(a.raw, a.value, a.unit) for a in amounts("최대 1억 2천만 원, 148만 5천 원, 5,500만")]
    assert got == [("1억 2천만", 120000000, 10000000), ("148만 5천", 1485000, 1000), ("5,500만", 55000000, 10000)]


def test_decimal_unit_amounts_compare_with_their_precision():
    assert numbers_missing_from_post(shorts_content("최대 1.5억 원"), "<p>2026년 1.5억 원</p>") == []
    assert numbers_missing_from_post(shorts_content("최대 1억 원"), "<p>2026년 1.5억 원</p>") == ["장면 1: 1억"]
    assert numbers_missing_from_post(shorts_content("최대 1.5억 원"), "<p>2026년 150,000,000원</p>") == []


def test_full_won_in_shorts_matches_korean_units_in_post():
    c = shorts_content("서울 1인 최대 369,000원")
    assert numbers_missing_from_post(c, "<p>2026년 36만 9천 원</p>") == []
    assert numbers_missing_from_post(c, "<p>2026년 36만 원</p>") == ["장면 1: 369,000"]


def test_unitless_number_does_not_match_same_digits_with_unit():
    assert numbers_missing_from_post(shorts_content("수수료 36원"), "<p>2026년 36만 원</p>") == ["장면 1: 36"]
    assert numbers_missing_from_post(shorts_content("18개월 이상"), "<p>2026년 18개월</p>") == []


def test_card_and_hook_numbers_are_checked():
    """글을 고친 뒤 화면 카드·위쪽 질문에만 남은 옛 숫자도 잡는다(2026-11-11 검토 반영)."""
    c = shorts_content("기준이 바뀌었습니다.")
    data = c.model_dump()
    data["shorts"]["hook"] = "5,400만 원 이하?"
    data["shorts"]["scenes"][0]["card"] = {"kind": "number", "small": "총급여", "big": "5,400만 원"}
    c = MasterContent.model_validate(data)
    post = "<p>2026년 기준 총급여 5,500만 원 이하</p>"
    assert numbers_missing_from_post(c, post) == ["쇼츠 위쪽 질문: 5,400만", "장면 1 카드: 5,400만"]


def test_man_followed_by_plain_thousands_is_one_amount():
    # '14만 8,000원'은 148,000원 하나다('8,000'을 따로 떼어 글에 없다고 하면 안 됨)
    c = shorts_content("동절기 월 최대 14만 8,000원 감면")
    assert numbers_missing_from_post(c, "<p>2026년</p><td>월 18,000원 ~ 148,000원</td>", all_digits=True) == []
    assert numbers_missing_from_post(c, "<p>2026년</p><td>월 18,000원 ~ 140,000원</td>", all_digits=True) == ["장면 1: 14만 8,000"]
    # 큰 단위의 남은 자리보다 작거나 큰 숫자는 합치지 않는다('5만 3개월', '1만 20,000')
    assert [a.value for a in amounts("월 5만 3개월")] == [50000, 3]
    assert [a.value for a in amounts("1만 20,000")] == [10000, 20000]


def test_video_length_phrase_in_title_is_not_compared():
    def titled(title):
        data = shorts_content("기준이 바뀌었습니다.").model_dump()
        data["shorts"]["title"] = title
        return MasterContent.model_validate(data)
    post = "<p>2026년</p>"
    for title in ("자격 요건 30초 정리", "한도 30초 핵심 체크", "납부 일정 45초 정리"):
        assert numbers_missing_from_post(titled(title), post, all_digits=True) == []
    # 영상 길이가 아닌 숫자는 같은 제목 안에서도 그대로 잡는다
    assert numbers_missing_from_post(titled("만 34세 자격 30초 정리"), post, all_digits=True) == ["쇼츠 제목: 34"]
    assert numbers_missing_from_post(titled("30초 안에 신청"), post, all_digits=True) == ["쇼츠 제목: 30"]


def test_cheon_followed_by_man_is_one_amount():
    # '7천500만'은 7,500만 원 하나다
    assert [a.value for a in amounts("신혼부부 7천500만 원 이하")] == [75_000_000]
    assert numbers_missing_from_post(shorts_content("신혼부부 7천500만 원 이하"), "<p>2026년 7,500만 원</p>", all_digits=True) == []
    assert numbers_missing_from_post(shorts_content("신혼부부 7천500만 원 이하"), "<p>2026년 7,000만 원</p>", all_digits=True) == ["장면 1: 7천500만"]
    # 띄어 쓴 경우와 '3천만'·'5천 원'은 지금처럼
    assert [a.value for a in amounts("3천만 원, 5천 원")] == [30_000_000, 5_000]


def test_decimal_with_trailing_zero_is_same_number():
    assert numbers_missing_from_post(shorts_content("연 4.5% 고정금리"), "<p>2026년 연 4.50%</p>", all_digits=True) == []
    assert numbers_missing_from_post(shorts_content("연 4.5% 고정금리"), "<p>2026년 연 4.52%</p>", all_digits=True) == ["장면 1: 4.5"]


def test_equivalent_time_expressions_match_both_ways():
    # 쇼츠 '저녁 6시' <-> 글 '18시' / '18:00' 양방향
    assert numbers_missing_from_post(shorts_content("마감은 저녁 6시까지"), "<p>2026년 마감 18시</p>", all_digits=True) == []
    assert numbers_missing_from_post(shorts_content("마감은 저녁 6시까지"), "<p>2026년 마감 18:00</p>", all_digits=True) == []
    assert numbers_missing_from_post(shorts_content("마감은 18시까지"), "<p>2026년 마감 저녁 6시</p>", all_digits=True) == []
    assert numbers_missing_from_post(shorts_content("마감은 18:00까지"), "<p>2026년 마감 저녁 6시</p>", all_digits=True) == []
    assert numbers_missing_from_post(shorts_content("마감은 18:00까지"), "<p>2026년 마감 18시</p>", all_digits=True) == []
    # 시+분 포함
    assert numbers_missing_from_post(shorts_content("저녁 6시 30분 마감"), "<p>2026년 18:30 마감</p>", all_digits=True) == []
    assert numbers_missing_from_post(shorts_content("저녁 6시 30분 마감"), "<p>2026년 18시 30분 마감</p>", all_digits=True) == []
    assert numbers_missing_from_post(shorts_content("18:30 마감"), "<p>2026년 저녁 6시 30분 마감</p>", all_digits=True) == []
    # 오전·새벽·아침·낮·오후·밤
    assert numbers_missing_from_post(shorts_content("오전 9시 시작"), "<p>2026년 09:00 시작</p>", all_digits=True) == []
    assert numbers_missing_from_post(shorts_content("09:00 시작"), "<p>2026년 아침 9시 시작</p>", all_digits=True) == []
    assert numbers_missing_from_post(shorts_content("새벽 2시 30분 점검"), "<p>2026년 02:30 점검</p>", all_digits=True) == []
    assert numbers_missing_from_post(shorts_content("오전 12시 마감"), "<p>2026년 00:00 마감</p>", all_digits=True) == []
    assert numbers_missing_from_post(shorts_content("낮 12시 발표"), "<p>2026년 12:00 발표</p>", all_digits=True) == []
    assert numbers_missing_from_post(shorts_content("낮 2시 발표"), "<p>2026년 14시 발표</p>", all_digits=True) == []
    assert numbers_missing_from_post(shorts_content("오후 12시 시작"), "<p>2026년 12:00 시작</p>", all_digits=True) == []
    assert numbers_missing_from_post(shorts_content("오후 3시 마감"), "<p>2026년 15:00 마감</p>", all_digits=True) == []
    assert numbers_missing_from_post(shorts_content("밤 11시 마감"), "<p>2026년 23시 마감</p>", all_digits=True) == []
    assert numbers_missing_from_post(shorts_content("밤 12시 마감"), "<p>2026년 24시 마감</p>", all_digits=True) == []
    assert numbers_missing_from_post(shorts_content("밤 12시 마감"), "<p>2026년 00:00 마감</p>", all_digits=True) == []
    assert numbers_missing_from_post(shorts_content("24시 마감"), "<p>2026년 밤 12시 마감</p>", all_digits=True) == []


def test_different_or_ambiguous_times_are_still_reported():
    # 정말 다른 시각
    assert numbers_missing_from_post(shorts_content("저녁 7시 마감"), "<p>2026년 18시 마감</p>", all_digits=True) == ["장면 1: 7"]
    assert numbers_missing_from_post(shorts_content("저녁 6시 30분 마감"), "<p>2026년 18시 마감</p>", all_digits=True) == [
        "장면 1: 6", "장면 1: 30"]
    assert numbers_missing_from_post(shorts_content("18:30 마감"), "<p>2026년 저녁 6시 마감</p>", all_digits=True) == [
        "장면 1: 18", "장면 1: 30"]
    assert numbers_missing_from_post(shorts_content("오전 6시 마감"), "<p>2026년 18시 마감</p>", all_digits=True) == ["장면 1: 6"]
    # 'N시 반'은 뒤에 조사가 붙어도 정각(18시)으로 보지 않고 30분으로 본다
    assert numbers_missing_from_post(shorts_content("저녁 6시 반 마감"), "<p>2026년 18시 마감</p>", all_digits=True) == ["장면 1: 6"]
    assert numbers_missing_from_post(shorts_content("저녁 6시 반까지 마감"), "<p>2026년 18시 마감</p>", all_digits=True) == ["장면 1: 6"]
    assert numbers_missing_from_post(shorts_content("저녁 6시 반에 마감"), "<p>2026년 18시 마감</p>", all_digits=True) == ["장면 1: 6"]
    assert numbers_missing_from_post(shorts_content("저녁 6시 반엔 마감"), "<p>2026년 18시 마감</p>", all_digits=True) == ["장면 1: 6"]
    # 앞말 없는 '6시'는 18시와 같다고 보지 않음(양방향)
    assert numbers_missing_from_post(shorts_content("6시 마감"), "<p>2026년 18시 마감</p>", all_digits=True) == ["장면 1: 6"]
    assert numbers_missing_from_post(shorts_content("18시 마감"), "<p>2026년 6시 마감</p>", all_digits=True) == ["장면 1: 18"]


def test_half_past_time_and_non_half_words():
    # 'N시 반'(+조사) = 30분(18:30 / 18시 30분과 양방향 일치)
    assert numbers_missing_from_post(shorts_content("저녁 6시 반 마감"), "<p>2026년 18:30 마감</p>", all_digits=True) == []
    assert numbers_missing_from_post(shorts_content("저녁 6시 반까지"), "<p>2026년 18시 30분까지</p>", all_digits=True) == []
    assert numbers_missing_from_post(shorts_content("저녁 6시 반에 시작"), "<p>2026년 18:30 시작</p>", all_digits=True) == []
    assert numbers_missing_from_post(shorts_content("18:30 마감"), "<p>2026년 저녁 6시 반까지</p>", all_digits=True) == []
    assert numbers_missing_from_post(shorts_content("18시 30분 시작"), "<p>2026년 저녁 6시 반에 시작</p>", all_digits=True) == []
    assert numbers_missing_from_post(shorts_content("18시 반부터"), "<p>2026년 저녁 6시 30분부터</p>", all_digits=True) == []
    # '반드시'·'반납'·'반도체'처럼 다른 낱말이면 정각(18:00)
    assert numbers_missing_from_post(shorts_content("저녁 6시 반드시 확인"), "<p>2026년 18시 확인</p>", all_digits=True) == []
    assert numbers_missing_from_post(shorts_content("저녁 6시 반납 마감"), "<p>2026년 18:00 마감</p>", all_digits=True) == []
    assert numbers_missing_from_post(shorts_content("저녁 6시 반도체 발표"), "<p>2026년 18시 발표</p>", all_digits=True) == []
    assert numbers_missing_from_post(shorts_content("저녁 6시 반드시 확인"), "<p>2026년 18:30 확인</p>", all_digits=True) == ["장면 1: 6"]


def test_non_time_numbers_do_not_match_times():
    # 글의 18세·18만 원·18시간은 저녁 6시의 근거가 되지 않는다
    post = "<p>2026년 만 18세 이상, 지원금 18만 원, 처리 18시간 이내</p>"
    assert numbers_missing_from_post(shorts_content("저녁 6시 마감"), post, all_digits=True) == ["장면 1: 6"]
    # '6시간'·'저녁 6시간'은 시각이 아니다
    assert numbers_missing_from_post(shorts_content("6시간 이내 처리"), "<p>2026년 18시 마감</p>", all_digits=True) == ["장면 1: 6"]
    assert numbers_missing_from_post(shorts_content("저녁 6시간 운영"), "<p>2026년 18시 마감</p>", all_digits=True) == ["장면 1: 6"]
