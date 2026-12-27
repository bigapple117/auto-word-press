from datetime import datetime, timezone

import pytest

from src import digest

MORNING = datetime(2026, 12, 28, 0, 0, tzinfo=timezone.utc)      # 한국 시간 9시


def test_sent_once_a_day_and_only_when_there_is_news(tmp_path):
    sent = []
    assert not digest.send_if_due(tmp_path, sent.append, MORNING)
    digest.add(tmp_path, "작업 1번 보관")
    assert not digest.send_if_due(tmp_path, sent.append, MORNING.replace(day=27, hour=22))   # 한국 시간 7시
    assert digest.send_if_due(tmp_path, sent.append, MORNING)
    digest.add(tmp_path, "작업 2번 보관")
    assert not digest.send_if_due(tmp_path, sent.append, MORNING)
    assert digest.send_if_due(tmp_path, sent.append, MORNING.replace(day=29))
    assert "작업 1번" in sent[0] and "작업 2번" in sent[1] and "작업 1번" not in sent[1]


def test_failed_send_is_kept_for_next_time(tmp_path):
    digest.add(tmp_path, "작업 1번 보관")

    def broken(text):
        raise RuntimeError("전송 실패")
    with pytest.raises(RuntimeError):
        digest.send_if_due(tmp_path, broken, MORNING)
    sent = []
    assert digest.send_if_due(tmp_path, sent.append, MORNING)
    assert "작업 1번" in sent[0]


def test_news_arriving_while_sending_is_kept(tmp_path):
    digest.add(tmp_path, "첫째")
    digest.send_if_due(tmp_path, lambda text: digest.add(tmp_path, "둘째"), MORNING)
    sent = []
    assert digest.send_if_due(tmp_path, sent.append, MORNING.replace(day=29))
    assert "둘째" in sent[0] and "첫째" not in sent[0]


def test_long_list_fits_one_message(tmp_path):
    for i in range(90):
        digest.add(tmp_path, f"{i}번 " + "가" * 100)
    sent = []
    digest.send_if_due(tmp_path, sent.append, MORNING)
    assert len(sent[0]) < 4096 and "그 밖에" in sent[0]
    digest.send_if_due(tmp_path, sent.append, MORNING.replace(day=29))      # 다 못 실은 것은 다음 날
    assert "89번" not in sent[0] and "89번" in "".join(sent[1:]) + str((tmp_path / "digest.json").read_text())
