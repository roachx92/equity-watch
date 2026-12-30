"""Tests for scripts/filing_watch.py - all offline."""
import datetime as dt
import json
import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import filing_watch as fw  # noqa: E402

TODAY = dt.date(2026, 12, 30)
FOLDER = "https://www.sec.gov/Archives/edgar/data/1/000000000126000001"
ROW = {"date": "2026-12-29", "form": "8-K", "accession": "0000000001-26-000001",
       "url": f"{FOLDER}/main.htm"}
CONFIG = {
    "forms": ["8-K"],
    "milestones_list_since": "2026-11-02",
    "questions": [{"id": "rent", "label": "Rent", "question": "?", "terms": ["Barber Lake"]},
                  {"id": "cash", "label": "Cash", "question": "?", "terms": ["unrestricted cash"]}],
    "milestones": [{"date": "2027-01-04", "text": "Deadline passed."}],
}
PAGES = {
    f"{FOLDER}/index.json": json.dumps({"directory": {"item": [
        {"name": "main.htm"}, {"name": "ex99-1.htm"}, {"name": "ex10.htm"}]}}),
    f"{FOLDER}/main.htm": "<p>Rent has not commenced at Barber Lake.</p>",
    f"{FOLDER}/ex99-1.htm": "<p>We held unrestricted cash of $5 million.</p>",
}


@pytest.fixture
def env(tmp_path, monkeypatch):
    root, base = tmp_path / "repo", tmp_path / "watch"
    (root / "tickers" / "CIFR").mkdir(parents=True)
    (root / "tickers" / "CIFR" / "filing-watch.json").write_text(json.dumps(CONFIG))
    monkeypatch.setattr(fw.edgar, "filings", lambda *a, **k: ([ROW], {}))
    monkeypatch.setattr(fw.edgar, "get_text", lambda url: PAGES[url])
    return root, base


def answer(base, rent):
    (base / "work" / "answers.json").write_text(json.dumps({"CIFR": {"rent": rent}}))


def state(base):
    return fw._read_json(fw._state_path(base), {})


def test_new_then_seen(env):
    root, base = env
    pending = fw.check(root, base, TODAY)
    assert pending["tickers"]["CIFR"]["filings"] == [ROW]
    text = (base / "work" / "excerpts.txt").read_text()
    assert "not commenced" in text and "$5 million" in text
    answer(base, {"answer": "No", "quote": "Rent has not commenced at Barber Lake."})
    for path in fw.render(root, base):
        fw.mark(root, base, path.with_suffix(".json"))
    assert fw.check(root, base, TODAY)["tickers"] == {}


def test_missing_state_looks_back_five_days(env, monkeypatch):
    old = {**ROW, "date": "2026-12-20", "accession": "0000000001-26-000000"}
    monkeypatch.setattr(fw.edgar, "filings", lambda *a, **k: ([ROW, old], {}))
    assert fw.check(*env, TODAY)["tickers"]["CIFR"]["filings"] == [ROW]


def test_quiet_mark_keeps_the_start_date_for_missed_days(env, monkeypatch):
    root, base = env
    monkeypatch.setattr(fw.edgar, "filings", lambda *a, **k: ([], {}))
    fw.check(root, base, TODAY)
    fw.mark(root, base)
    monkeypatch.setattr(fw.edgar, "filings", lambda *a, **k: ([ROW], {}))
    later = fw.check(root, base, TODAY + dt.timedelta(days=20))
    assert later["tickers"]["CIFR"]["filings"] == [ROW]


def test_excerpt_limit_and_each_question_keeps_a_share():
    text = "Barber Lake filler. " * 20000 + "our unrestricted cash was $1."
    out = fw.build_excerpt("CIFR", [("a", "d", text)], CONFIG["questions"], 6000)
    assert len(out) <= 6000
    assert "unrestricted cash was" in out and "were cut" in out


def test_made_up_quote_is_dropped(env):
    root, base = env
    fw.check(root, base, TODAY)
    answer(base, {"answer": "Yes", "quote": "Rent has commenced at Barber Lake."})
    body = fw.render(root, base)[0].read_text()
    assert "Yes (unverified)" in body and "Rent has commenced" not in body
    assert f"**Cash:** {fw.NOT_STATED}" in body


def test_milestone_sent_once(env, monkeypatch):
    root, base = env
    monkeypatch.setattr(fw.edgar, "filings", lambda *a, **k: ([], {}))
    day = dt.date(2027, 1, 5)
    fw.check(root, base, day)
    [path] = fw.render(root, base)
    assert "not on file" in path.read_text()
    fw.mark(root, base, path.with_suffix(".json"))
    assert fw.check(root, base, day)["tickers"] == {}


def test_milestone_omits_rent_when_not_asked(env, monkeypatch):
    root, base = env
    cfg = {**CONFIG, "questions": CONFIG["questions"][1:]}
    (root / "tickers" / "CIFR" / "filing-watch.json").write_text(json.dumps(cfg))
    monkeypatch.setattr(fw.edgar, "filings", lambda *a, **k: ([], {}))
    fw.check(root, base, dt.date(2027, 1, 5))
    [path] = fw.render(root, base)
    assert "ent answers" not in path.read_text()


def test_sec_error_fails_the_run(env, monkeypatch, tmp_path):
    def boom(*a, **k):
        raise fw.edgar.EdgarError("SEC returned HTTP 503")
    monkeypatch.setattr(fw.edgar, "filings", boom)
    monkeypatch.setattr(fw, "ROOT", env[0])
    monkeypatch.setenv("EDGAR_IDENTITY", "Test test@example.com")
    assert fw.main(["check", "--dir", str(tmp_path / "x")]) == 1


def test_failed_post_leaves_state_unchanged(env, monkeypatch):
    root, base = env
    fw.check(root, base, TODAY)
    answer(base, None)
    fw.render(root, base)
    monkeypatch.setattr(fw.notify_discord_ticker, "main", lambda argv: 1)
    with pytest.raises(ValueError):
        fw.send(root, base)
    assert state(base) == {}
