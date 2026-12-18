import pytest

from scripts import jobctl
from src import db, news_gate
from src.pipeline import MAX_SOURCES, PipelineError, gather_sources, gathered_usable
from src.source_fetcher import Source
from tests.test_orchestrator import env  # noqa: F401


GIVEN = [{"url": "https://example.com/faq", "title": "안내", "text": "첫 줄\n둘째 줄"},
         {"url": "http://example.com/help", "title": "문의", "text": "답변"}]


def test_add_given(env, tmp_path, monkeypatch):
    _, svc, conn, _ = env
    monkeypatch.setattr(jobctl, "load_settings", lambda: svc.settings)
    argv = ["jobctl", "add", "고객센터"]
    for i, source in enumerate(GIVEN):
        path = tmp_path / f"{i}.txt"
        path.write_text("{url}\n{title}\n{text}\n".format(**source), encoding="utf-8")
        argv.extend(["--given", str(path)])
    monkeypatch.setattr("sys.argv", argv)
    assert jobctl.main() == 0
    assert db.get_job(conn, 1)["checkpoint"] == {"given_sources": GIVEN, "manual_publish": True}


@pytest.mark.parametrize("data", ["ftp://example.com\n제목\n본문", "https:///path\n제목\n본문",
                                  "https://example.com\n제목\n  ", "https://example.com\n제목\n" + "가" * 20001],
                         ids=["scheme", "host", "empty", "too_long"])
def test_invalid_given(tmp_path, monkeypatch, data):
    path = tmp_path / "faq.txt"
    path.write_text(data, encoding="utf-8")
    monkeypatch.setattr("sys.argv", ["jobctl", "add", "FAQ", "--given", str(path)])
    with pytest.raises(SystemExit) as exc:
        jobctl.main()
    assert exc.value.code == 2


def test_given_numbering_and_cache(env):
    _, svc, _, _ = env
    urls = [f"https://www.nts.go.kr/{i}" for i in range(MAX_SOURCES)]
    svc.find_urls = lambda search, topic: urls[1:]
    svc.fetch = lambda urls, max_sources, fallback: (
        [Source(f"S{i}", url, "제목", "본문") for i, url in enumerate(urls[:max_sources], 1)], [])
    g = gather_sources(svc, "A", urls[:1], GIVEN)
    sources = g["sources"]
    assert g["given"] == [s["url"] for s in GIVEN]
    assert [s["url"] for s in sources] == g["given"] + urls
    assert [s["id"] for s in sources] == [f"S{i}" for i in range(1, len(sources) + 1)]
    assert [s["via"] for s in sources] == ["given", "given"] + ["direct"] * MAX_SOURCES
    assert gathered_usable(g, "A", urls[:1], given=GIVEN)
    assert not gathered_usable(g, "A", urls[:1], given=GIVEN[::-1])
    assert not gathered_usable(g, "A", urls[:1])


def test_given_only(env):
    _, svc, _, _ = env
    svc.fetch = lambda *args, **kwargs: ([], ["읽기 실패"])
    g = gather_sources(svc, "A", given=GIVEN)
    assert [s["text"] for s in g["sources"]] == [s["text"] for s in GIVEN]
    assert news_gate.official_hosts(g["sources"]) == []
    with pytest.raises(PipelineError):
        gather_sources(svc, "A")
