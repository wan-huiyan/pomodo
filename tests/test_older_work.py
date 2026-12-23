"""Work finished before last month: `[done] since` moves the calendar's start back, and `[[past]]` adds work that never
had an issue or a pull request."""
import dataclasses
import re
from datetime import date, datetime, timezone
from pathlib import Path

import pytest

import board
import main
from board import build_board, calendar_start
from config import ConfigError, Past, parse
from test_board import NOW, _cell, _merged, _merged_as, _node, _panel
from test_main import _freeze, client  # noqa: F401  (a fixture)

UTC = timezone.utc
TEAM = {"repo": "acme/widgets", "time": {"zone": "Europe/London"},
        "team": [{"login": "ada-demo", "name": "Ada"}, {"login": "Kofi-Demo", "name": "Kofi"}]}
ENTRY = {"at": "2026-04-14T15:30:00+01:00", "login": "ada-demo", "title": "Set up the first version"}


def _past(at="2026-04-14T15:30:00+01:00", login="ada-demo", title="Set up the first version", url=""):
    return Past(at=datetime.fromisoformat(at), login=login, title=title, url=url)


@pytest.fixture
def older(monkeypatch):
    """Set the two settings as board.py holds them."""
    def use(since=None, *past):
        monkeypatch.setattr(board, "DONE_SINCE", since)
        monkeypatch.setattr(board, "PAST", past)
    return use


def _board(prs=(), issues=(), now=NOW, **kw):
    return build_board({"issues": list(issues), "pullRequests": list(prs)}, now, **kw)


def _keys(cal):
    return [m["key"] for m in cal["months"]]


# --- the settings ---

def test_both_settings_are_off_by_default():
    c = parse(TEAM)
    assert (c.done_since, c.past) == (None, ())


@pytest.mark.parametrize("value", ["2026-04-01", date(2026, 4, 1)])  # quoted, or TOML's own date
def test_since_is_a_day(value):
    assert parse({**TEAM, "done": {"since": value}}).done_since == date(2026, 4, 1)


@pytest.mark.parametrize("value", ["", "April 2026", "2026-13-01", "2026-04", 20260401, True, "2999-01-01", "0026-04-01",
                                   datetime(2026, 4, 1, 9, 0)])
def test_a_bad_or_future_since_is_refused(value):
    with pytest.raises(ConfigError, match=r"done\.since"):
        parse({**TEAM, "done": {"since": value}})


def test_a_past_entry_is_read_with_the_teams_spelling_of_the_login():
    whole = {**ENTRY, "login": "kofi-demo", "url": "https://github.com/acme/widgets/commit/abc123"}
    own = {**ENTRY, "at": datetime(2026, 4, 14, 14, 30, tzinfo=UTC)}  # unquoted: TOML's own date and time
    a, b = parse({**TEAM, "past": [whole, own]}).past
    assert (a.login, a.title, a.url) == ("Kofi-Demo", ENTRY["title"], whole["url"])
    assert a.at == b.at == datetime(2026, 4, 14, 14, 30, tzinfo=UTC) and b.url == ""


@pytest.mark.parametrize("change, message", [
    ({"at": None}, r"past\[0\]\.at is missing"),
    ({"at": "2026-04-14T15:30:00"}, r"past\[0\]\.at .*offset"),
    ({"at": datetime(2026, 4, 14, 15, 30)}, r"past\[0\]\.at .*offset"),
    ({"at": "2026-04-14"}, r"past\[0\]\.at .*offset"),
    ({"at": date(2026, 4, 14)}, r"past\[0\]\.at .*offset"),
    ({"at": "last week"}, r"past\[0\]\.at .*offset"),
    ({"at": "2999-04-14T15:30:00Z"}, r"past\[0\]\.at .*future"),
    ({"login": None}, r"past\[0\]\.login is missing"),
    ({"login": "someone-else"}, r"past\[0\]\.login .*someone-else.*team"),
    ({"title": None}, r"past\[0\]\.title is missing"),
    ({"title": "  "}, r"past\[0\]\.title"),
    ({"url": "https://example.com/x"}, r"past\[0\]\.url .*https://github\.com/"),
    ({"url": "javascript:alert(1)"}, r"past\[0\]\.url"),
    ({"url": "https://github.com.example.com/x"}, r"past\[0\]\.url"),
    ({"number": 3}, r"unknown key past\[0\]\.number"),
])
def test_a_bad_past_entry_is_refused_by_name(change, message):
    entry = {k: v for k, v in {**ENTRY, **change}.items() if v is not None}
    with pytest.raises(ConfigError, match=message):
        parse({**TEAM, "past": [entry]})


@pytest.mark.parametrize("value", [ENTRY, "x", ["x"]])  # [past] instead of [[past]] is the likely slip
def test_past_must_be_repeatable_tables(value):
    with pytest.raises(ConfigError, match="past"):
        parse({**TEAM, "past": value})


# --- the calendar's start ---

@pytest.mark.parametrize("since, start", [
    (None, "2026-09-01"), (date(2026, 4, 1), "2026-04-01"), (date(2026, 4, 20), "2026-04-01"),
    (date(2026, 10, 5), "2026-09-01"),  # never later than last month
])
def test_the_calendar_starts_at_the_month_of_since(older, since, start):
    older(since)
    assert calendar_start(NOW).isoformat() == f"{start}T00:00:00+01:00"
    assert _board()["calendar"]["from"] == f"{start}T00:00:00+01:00"  # board.js: "new since you last looked"


def test_a_recent_read_reaches_back_to_since(older, monkeypatch):
    seen = []
    older(date(2026, 4, 1))
    monkeypatch.setenv("GITHUB_TOKEN", "token")
    monkeypatch.setattr(main, "fetch_repo", lambda *a, **kw: seen.append(kw) or {})
    monkeypatch.setattr(main, "CONFIG", dataclasses.replace(main.CONFIG, recent_only=True))
    main._load()
    assert seen[0]["since"] == "2026-03-31T23:00:00Z"  # midnight in London, summer time


def test_an_older_month_shows_only_when_something_was_finished_in_it(older):
    prs = [_merged(1, "2026-04-14T10:00:00Z"), _merged(2, "2026-07-02T10:00:00Z"), _merged(3, "2026-10-27T10:00:00Z")]
    dropped = _node(4, state="CLOSED", closed="2026-06-10T10:00:00Z", reason="not_planned")  # closed, but not finished work
    assert _keys(_board(prs, [dropped])["calendar"]) == ["2026-09", "2026-10"]  # without the setting: as before
    older(date(2026, 3, 1))
    cal = _board(prs, [dropped])["calendar"]
    assert _keys(cal) == ["2026-04", "2026-07", "2026-09", "2026-10"]  # September as before: quiet, but shown
    assert {p["date"][:7] for p in cal["days"]} == set(_keys(cal))  # no timeline for a month that is left out
    assert [m["total"] for m in cal["months"]] == [1, 1, 0, 1]
    assert _cell(cal, "2026-04-13")["state"] == "before" and _cell(cal, "2026-04-14")["state"] == "open"
    assert _cell(cal, "2026-07-01")["state"] == "open"


def test_an_older_month_with_only_docs_shows_under_everything(older):
    older(date(2026, 4, 1))
    prs = [_merged_as(1, "2026-05-14T10:00:00Z", labels=["documentation"]), _merged_as(2, "2026-10-27T10:00:00Z")]
    assert "2026-05" not in _keys(_board(prs)["calendar"])
    assert "2026-05" in _keys(_board(prs, done="all")["calendar"])


def test_a_recent_read_greys_out_older_days_too_and_leaves_last_month_as_it_was(older):
    older(date(2026, 4, 1))
    raw = {"issues": [], "pullRequests": [_merged(1, "2026-07-14T10:00:00Z")], "since": "2026-03-31T23:00:00Z"}
    cal = build_board(raw, NOW)["calendar"]
    assert _keys(cal) == ["2026-07", "2026-09", "2026-10"]
    assert _cell(cal, "2026-07-13")["state"] == "before" and _cell(cal, "2026-07-14")["state"] == "open"
    raw["pullRequests"] = [_merged(1, "2026-10-20T10:00:00Z")]
    assert _cell(build_board(raw, NOW)["calendar"], "2026-09-02")["state"] == "open"  # as without the setting


def test_a_month_of_another_year_says_which_year(older):
    older(date(2025, 4, 1))
    cal = _board([_merged(1, "2025-10-14T10:00:00Z"), _merged(2, "2026-04-14T10:00:00Z")])["calendar"]
    assert [m["name"] for m in cal["months"]] == ["October 2025", "April", "September", "October"]
    assert _panel(cal, "2025-10-14")["title"] == "Tuesday 14 Oct 2025"
    assert _cell(cal, "2025-10-14")["says"][""]["label"].startswith("Tuesday 14 October 2025: 1 finished")
    january = _board([_merged(1, "2026-12-14T10:00:00Z")], now=datetime(2027, 1, 5, 12, 0, tzinfo=UTC))["calendar"]
    assert january["months"][0]["name"] == "December"  # last month reads as it always has


# --- work added by hand ---

def test_a_past_entry_is_a_finished_row_on_its_day(older):
    older(date(2026, 4, 1), _past(login="kofi-demo", url="https://github.com/o/r/commit/abc"))
    b = _board([_merged(1, "2026-10-27T10:00:00Z")])
    cal = b["calendar"]
    april = cal["months"][0]
    assert (april["key"], april["total"], april["by"]) == ("2026-04", 1, {"kofi-demo": 1})
    assert _cell(cal, "2026-04-13")["state"] == "before"  # it can be the oldest finished thing on the board
    row, = _panel(cal, "2026-04-14")["rows"]
    assert (row["title"], row["verb"], row["done"], row["who"]["name"]) == (
        "Set up the first version", "finished this, added by hand", True, "Kofi")
    assert (row["item"]["number"], row["item"]["url"]) == (None, "https://github.com/o/r/commit/abc")
    assert row["item"]["closed_at"] == "2026-04-14T14:30:00+00:00"  # UTC, as the board compares times as text
    assert b["stats"]["finished"]["total"] == 1  # far older than 14 days
    assert _cell(cal, "2026-04-14")["says"]["ada-demo"]["n"] == 0


def test_a_past_entry_follows_the_after_hours_rule_on_the_persons_own_clock(older):
    older(date(2026, 4, 1), _past(at="2026-04-14T17:30:00+01:00", login="kofi-demo"))  # 18:30 in Rome
    says = _panel(_board()["calendar"], "2026-04-14")["says"][""]
    assert says["late"] == 1 and "after hours" in says["foot"]


def test_an_entry_before_the_calendar_starts_changes_nothing(older):
    prs = [_merged(1, "2026-10-27T10:00:00Z")]
    before = _board(prs)
    older(None, _past())
    assert _board(prs) == before
    older(date(2026, 4, 1), _past(at="2026-04-01T00:30:00+02:00"))  # still March on the board's clock
    assert _keys(_board(prs)["calendar"]) == _keys(before["calendar"])


def test_a_recent_entry_counts_in_the_14_day_stat_and_only_there(older):
    prs = [_merged(1, "2026-10-28T10:00:00Z")]
    before = _board(prs)
    older(None, _past(at="2026-10-28T10:00:00Z"), _past(at="2026-10-28T10:00:00Z", title="Two at once"))  # the same second as #1
    b = _board(prs)
    assert b["stats"]["finished"]["total"] == 3 and b["stats"]["finished"]["by"] == {"ada-demo": 3}
    assert {**b["stats"], "finished": 0} == {**before["stats"], "finished": 0}  # not an issue, not a pull request
    assert _panel(b["calendar"], "2026-10-28")["rows"][0]["when"] == "8 hours ago"


def test_a_past_row_has_the_persons_photo(older):
    pr = _merged(1, "2026-10-27T10:00:00Z")
    pr["author"]["avatarUrl"] = "https://avatars.githubusercontent.com/u/1?v=4"
    older(date(2026, 4, 1), _past())
    row, = _panel(_board([pr])["calendar"], "2026-04-14")["rows"]
    assert row["who"]["avatar"] == "https://avatars.githubusercontent.com/u/1?v=4"


# --- the page ---

def _page(client, monkeypatch, *prs):
    _freeze(monkeypatch, "2026-10-28T18:00:00+00:00")
    return client(lambda: {"issues": [], "pullRequests": list(prs)})


def _row(html, day):
    return re.search(rf'<section class="tl[^>]*id="tl-{day}".*?</section>', html, re.S).group(0)


def test_the_page_shows_a_past_row_without_a_number_or_buttons(client, monkeypatch, older):  # noqa: F811
    older(date(2026, 4, 1), _past(url="https://github.com/o/r/commit/a?x=1&y=\"2"), _past(at="2026-04-15T10:00:00Z", title="No link"))
    c = _page(client, monkeypatch, _merged(1, "2026-10-27T10:00:00Z"))
    html = c.get("/").get_data(as_text=True)
    row = _row(html, "2026-04-14")
    assert '<a href="https://github.com/o/r/commit/a?x=1&amp;y=&#34;2" target="_blank" rel="noopener noreferrer">Set up the first version</a>' in row
    assert "finished this, added by hand" in row and 'class="work-who">Ada<' in row
    assert "#" not in re.sub(r"&#\d+;", "", re.search(r'<p class="work-title">.*?</p>', row, re.S).group(0))
    assert "None" not in row and "<button" not in row and 'class="new-badge"' in row  # board.js marks every row through it
    assert "No link" in _row(html, "2026-04-15") and "<a " not in _row(html, "2026-04-15")
    assert "<button" in _row(html, "2026-10-27")  # a pull request still has its tick
    assert 'aria-label="Previous month: April 2026"' in html and "the board starts on 14 April" in html
    data = c.get("/api/board.json")
    assert data.status_code == 200
    assert [r["item"]["number"] for d in data.get_json()["done_days"] for r in d["rows"]] == [1, None, None]
    assert c.get("/api/version").get_json()["version"]


def test_a_past_title_is_escaped(client, monkeypatch, older):  # noqa: F811
    older(date(2026, 4, 1), _past(title='<img src=x onerror="alert(1)"> & co'))
    html = _page(client, monkeypatch).get("/").get_data(as_text=True)
    assert "<img src=x" not in html
    assert "&lt;img src=x onerror=&#34;alert(1)&#34;&gt; &amp; co" in html


def test_the_script_crosses_skipped_months_and_names_a_month_as_the_page_does(client, monkeypatch, older):  # noqa: F811
    older(date(2025, 4, 1), _past(at="2025-04-14T10:00:00Z"))
    html = _page(client, monkeypatch).get("/").get_data(as_text=True)
    assert 'data-month="2025-04" data-name="April 2025"' in html
    js = (Path(main.__file__).parent / "static" / "board.js").read_text()
    assert 'wrap.getAttribute("data-name")' in js  # "Nothing by Kofi in April 2025."
    assert "days[days.indexOf(b) + step]" in js  # the next day on show, however many months lie between
