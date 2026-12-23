"""CACHE_FILE: the last good read on disk, shown when the board starts while GitHub can't be read."""
import json
import logging
import os

import pytest

import github
import main
from board import build_board
from github import Cache, GitHubError, SavedCopy, fetch_repo
from test_auth import sign_in
from test_board import NOW, _node

# GitHub's real reply on 23 December 2026, recorded while the account's hour was used up. It comes with HTTP 200.
USED_UP = {"errors": [{"type": "RATE_LIMIT", "code": "graphql_rate_limit",
                       "message": "API rate limit already exceeded for user ID 1."}]}


class _Limited:
    def __init__(self, headers):
        self.headers = headers

    def post(self, url, json, headers, timeout):
        reply = type("Reply", (), {"status_code": 200, "headers": self.headers, "json": lambda _: USED_UP})
        return reply()


def _raw(title="Written before the restart"):
    return {"issues": [{**_node(1), "title": title}], "pullRequests": []}


def _down():
    raise GitHubError("GitHub returned HTTP 502")


def _cache(loader, saved, t=(1000.0,)):
    return Cache(loader, ttl=300, clock=lambda: t[0], spawn=lambda f: f(), saved=saved)


@pytest.fixture
def path(tmp_path):
    return str(tmp_path / "last.json")


def test_a_board_that_starts_while_github_fails_shows_the_last_copy(path, monkeypatch):
    _cache(_raw, SavedCopy(path, "o/r")).get()  # an earlier run of the board, now gone
    monkeypatch.setattr(main, "cache", _cache(_down, SavedCopy(path, "o/r"), [1000.0 + 3600]))
    c = main.app.test_client()
    sign_in(c, "ada-demo")
    r = c.get("/")
    html = r.get_data(as_text=True)
    assert r.status_code == 200 and "Written before the restart" in html
    assert "This may be out of date." in html and '<span class="stale-why">GitHub returned HTTP 502</span>' in html
    assert c.get("/api/version").status_code == 200


def test_the_copy_keeps_the_time_it_was_read(path):
    _cache(_raw, SavedCopy(path, "o/r")).get()
    assert _cache(_down, SavedCopy(path, "o/r"), [9000.0]).get() == (_raw(), 1000.0, "GitHub returned HTTP 502")


def test_the_copy_is_replaced_as_soon_as_github_answers(path):
    _cache(_raw, SavedCopy(path, "o/r")).get()
    t, works = [9000.0], []
    c = _cache(lambda: _raw("Fresh") if works else _down(), SavedCopy(path, "o/r"), t)
    c.get()
    works.append(1)
    t[0] += Cache.RETRY_AFTER_ERROR - 1
    assert c.get()[2] == "GitHub returned HTTP 502"  # not due yet: GitHub isn't asked again on every page view
    t[0] += 1
    c.get()
    assert c.get() == (_raw("Fresh"), 9060.0, None)
    assert SavedCopy(path, "o/r").load() == (_raw("Fresh"), 9060.0)


def test_a_board_that_can_read_github_never_shows_the_old_copy(path):
    _cache(_raw, SavedCopy(path, "o/r")).get()
    assert _cache(lambda: _raw("Fresh"), SavedCopy(path, "o/r"), [9000.0]).get() == (_raw("Fresh"), 9000.0, None)


def test_a_failed_refresh_leaves_the_file_alone(path):
    t, calls = [1000.0], []

    def loader():
        calls.append(1)
        return _raw() if len(calls) == 1 else _down()

    c = _cache(loader, SavedCopy(path, "o/r"), t)
    c.get()
    t[0] = 1400.0
    c.get()
    assert SavedCopy(path, "o/r").load() == (_raw(), 1000.0)


def test_a_copy_of_another_repo_is_never_shown(path):
    _cache(_raw, SavedCopy(path, "o/r")).get()
    with pytest.raises(GitHubError, match="HTTP 502"):
        _cache(_down, SavedCopy(path, "o/other")).get()


def test_a_copy_read_with_other_queries_is_not_used(path, monkeypatch):
    _cache(_raw, SavedCopy(path, "o/r")).get()
    monkeypatch.setattr(github, "_PULLS_QUERY", github._PULLS_QUERY + " newField")
    with pytest.raises(GitHubError, match="HTTP 502"):
        _cache(_down, SavedCopy(path, "o/r")).get()


@pytest.mark.parametrize("content", ["", "{", "[]", "null", "{}", '{"repo": "o/r"}', b"\xff\xfe\x00"])
def test_a_broken_file_gives_the_usual_error_not_a_crash(path, content):
    with open(path, "wb") as f:
        f.write(content if isinstance(content, bytes) else content.encode())
    with pytest.raises(GitHubError, match="HTTP 502"):
        _cache(_down, SavedCopy(path, "o/r")).get()


def test_a_disk_that_cannot_be_written_does_not_stop_the_board(tmp_path, caplog):
    with caplog.at_level(logging.WARNING):
        assert _cache(_raw, SavedCopy(str(tmp_path / "missing" / "last.json"), "o/r")).get()[2] is None
    assert "Could not save the copy" in caplog.text


def test_a_read_that_is_not_json_does_not_stop_the_board(path):
    data = {"issues": [], "pullRequests": [], "odd": {1, 2}}
    assert _cache(lambda: data, SavedCopy(path, "o/r")).get()[2] is None
    assert not os.path.exists(path)


def test_a_change_made_on_the_board_during_a_read_is_in_the_copy(path):
    c = None

    def loader():
        if c is not None:  # the second read: the change lands while it runs
            c.edit(lambda d: d["issues"][0].update(title="Claimed"))
        return _raw()

    t = [1000.0]
    c2 = _cache(loader, SavedCopy(path, "o/r"), t)
    c2.get()
    c, t[0] = c2, 1400.0
    c.get()
    assert SavedCopy(path, "o/r").load()[0]["issues"][0]["title"] == "Claimed"


def test_a_trackers_progress_is_the_same_from_the_copy(path):
    tracker = _node(5, labels=["tracker"])
    tracker["bodyHTML"] = '<ul><li><a href="https://github.com/o/r/issues/77">#77</a></li></ul>'
    raw = {"issues": [tracker], "pullRequests": [], "since": "2026-08-01T00:00:00Z", "trackedStates": {77: "CLOSED"}, "labelCounts": {}}
    _cache(lambda: raw, SavedCopy(path, "o/r")).get()
    copy, _ = SavedCopy(path, "o/r").load()
    assert build_board(copy, NOW) == build_board(raw, NOW)


@pytest.mark.parametrize("headers, says", [
    ({"x-ratelimit-reset": "1798047352"}, "it resets at 17:35 UTC."),
    ({}, "it resets within the hour."),
    ({"x-ratelimit-reset": "soon"}, "it resets within the hour."),
])
def test_a_used_up_limit_says_so_and_when_it_ends(headers, says):
    with pytest.raises(GitHubError) as e:
        fetch_repo("token", "o/r", session=_Limited(headers))
    assert "hourly limit is used up" in str(e.value) and says in str(e.value)
    assert "user ID" not in str(e.value)


@pytest.mark.parametrize("env, kept", [
    ({}, False), ({"CACHE_FILE": "/x/last.json"}, True), ({"CACHE_FILE": ""}, False),
    ({"CACHE_FILE": "/x/last.json", "DEMO": "1"}, False), ({"CACHE_FILE": "/x/last.json", "DEV_FIXTURE": "a.json"}, False),
])
def test_only_a_board_that_reads_github_keeps_a_copy(monkeypatch, env, kept):
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    assert (main._saved_copy() is not None) == kept
