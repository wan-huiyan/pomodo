"""[read] copy_bucket: the last good read kept in storage, shown when the board starts while GitHub can't be read."""
import logging
import os
import subprocess
import sys
import textwrap
import threading
import time
import tomllib
from pathlib import Path

import pytest
import requests

import config
import github
import main
import saved
from board import build_board
from github import Cache, GitHubError, fetch_repo
from saved import SavedCopy
from test_auth import sign_in
from test_board import NOW, _node
from test_config import GOOD

ROOT = Path(__file__).resolve().parent.parent
SETTINGS = tomllib.loads(GOOD)
# GitHub's real reply on 23 December 2026, recorded while the account's hour was used up. It comes with HTTP 200.
USED_UP = {"type": "RATE_LIMIT", "code": "graphql_rate_limit", "message": "API rate limit already exceeded for user ID 1."}


class Storage:
    """Google's storage, as far as the board uses it: one bucket, "my-board", in memory. It knows only the two
    addresses in Google's reference. `fail` makes every request raise; `stuck` holds each one until it is set."""

    SAVE = "https://storage.googleapis.com/upload/storage/v1/b/my-board/o?uploadType=media&name="
    LOAD = "https://storage.googleapis.com/storage/v1/b/my-board/o/"

    def __init__(self):
        self.files, self.calls, self.fail, self.status, self.stuck = {}, [], None, 200, None

    def _reply(self, status, content=b""):
        r = requests.Response()
        r.status_code, r._content = status, content
        return r

    def _request(self, kind, url, timeout):
        connect, answer = timeout  # a request with no time limit fails here
        assert 0 < connect <= 10 and 0 < answer <= 20
        self.calls.append((kind, url))
        if self.stuck:
            self.stuck.wait(20)
        if self.fail:
            raise self.fail

    def post(self, url, data, headers, timeout):
        self._request("save", url, timeout)
        if self.status == 200:
            self.files[self._name(url, self.SAVE)] = data
        return self._reply(self.status)

    def get(self, url, params, timeout):
        self._request("load", url, timeout)
        assert params == {"alt": "media"}
        name = self._name(url, self.LOAD)
        return self._reply(200, self.files[name]) if name in self.files else self._reply(404)

    @staticmethod
    def _name(url, address):
        assert url.startswith(address) and "/" not in url[len(address):], url
        return url[len(address):]

    def kinds(self):
        return [k for k, _ in self.calls]


@pytest.fixture
def storage(monkeypatch):
    s = Storage()
    monkeypatch.setattr(saved, "_gcs", lambda: s)
    return s


def _raw(title="Written before the restart"):
    return {"issues": [{**_node(1), "title": title}], "pullRequests": []}


def _down():
    raise GitHubError("GitHub returned HTTP 502")


def _cache(loader, t=(1000.0,), repo="o/r", spawn=lambda f: f()):
    return Cache(loader, ttl=300, clock=lambda: t[0], spawn=spawn, saved=SavedCopy("my-board", repo))


def test_a_board_that_starts_while_github_fails_shows_the_last_copy(storage, monkeypatch):
    _cache(_raw).get()  # an earlier run of the board, now gone
    monkeypatch.setattr(main, "cache", _cache(_down, [4600.0]))
    c = main.app.test_client()
    sign_in(c, "ada-demo")
    r = c.get("/")
    html = r.get_data(as_text=True)
    assert r.status_code == 200 and "Written before the restart" in html
    assert "This may be out of date." in html and '<span class="stale-why">GitHub returned HTTP 502</span>' in html
    assert c.get("/api/version").status_code == 200


def test_the_real_board_is_wired_to_its_copy(tmp_path):
    """A fresh process with copy_bucket set, as on a host: GitHub refuses, and the page comes from the bucket."""
    toml = (ROOT / "tests" / "pomodo.test.toml").read_text()
    assert "[read]" not in toml
    (tmp_path / "pomodo.toml").write_text(toml.replace("[[team]]", '[read]\ncopy_bucket = "my-board"\n\n[[team]]', 1))
    code = """
        import sys; sys.path[:0] = [%r, %r]
        import test_saved_copy as t, saved, github
        store = t.Storage(); saved._gcs = lambda: store
        import main
        copy = saved.SavedCopy("my-board", main.REPO); copy.save(copy.pack(t._raw("From the bucket"), 1000.0))
        def down(*a, **k): raise github.GitHubError("GitHub returned HTTP 502")
        main.fetch_repo = down
        c = main.app.test_client(); t.sign_in(c, "ada-demo"); r = c.get("/")
        print(r.status_code, "From the bucket" in r.get_data(as_text=True))
    """ % (str(ROOT), str(ROOT / "tests"))
    env = {**os.environ, "GITHUB_TOKEN": "x", "POMODO_CONFIG": str(tmp_path / "pomodo.toml")}
    out = subprocess.run([sys.executable, "-c", textwrap.dedent(code)], capture_output=True, text=True, timeout=60, env=env)
    assert out.stdout.strip() == "200 True", out.stderr[-1500:]


def test_the_copy_keeps_the_time_it_was_read(storage):
    _cache(_raw).get()
    assert _cache(_down, [9000.0]).get() == (_raw(), 1000.0, "GitHub returned HTTP 502")


def test_the_copy_is_replaced_as_soon_as_github_answers(storage):
    _cache(_raw).get()
    t, works = [9000.0], []
    c = _cache(lambda: _raw("Fresh") if works else _down(), t)
    c.get()
    works.append(1)
    t[0] += Cache.RETRY_AFTER_ERROR - 1
    assert c.get()[2] == "GitHub returned HTTP 502"  # not due yet: GitHub isn't asked again on every page view
    t[0] += 1
    c.get()
    assert c.get() == (_raw("Fresh"), 9060.0, None)
    assert SavedCopy("my-board", "o/r").load() == (_raw("Fresh"), 9060.0)


def test_a_board_that_can_read_github_never_asks_for_the_copy(storage):
    _cache(_raw).get()
    assert _cache(lambda: _raw("Fresh"), [9000.0]).get() == (_raw("Fresh"), 9000.0, None)
    assert storage.kinds() == ["save", "save"]


def test_a_failed_refresh_keeps_the_newer_read_in_memory(storage):
    """Another run of the board may have left an older copy: it must not replace what this one has already read."""
    t, calls = [1000.0], []

    def loader():
        calls.append(1)
        return _raw("Fresh") if len(calls) == 1 else _down()

    c = _cache(loader, t)
    c.get()
    old = SavedCopy("my-board", "o/r")
    old.save(old.pack(_raw("Older"), 500.0))
    t[0] = 1400.0
    c.get()
    assert c.get() == (_raw("Fresh"), 1000.0, "GitHub returned HTTP 502")
    assert "load" not in storage.kinds()


def test_two_repos_share_a_bucket_without_mixing(storage):
    _cache(_raw).get()
    with pytest.raises(GitHubError, match="HTTP 502"):
        _cache(_down, repo="o/other").get()
    storage.files["last-read%2Fo%2Fother.json"] = storage.files["last-read%2Fo%2Fr.json"]  # a copy moved by hand
    with pytest.raises(GitHubError, match="HTTP 502"):
        _cache(_down, repo="o/other").get()


@pytest.mark.parametrize("query", ["ISSUES_QUERY", "PULLS_QUERY"])
def test_a_copy_read_with_other_queries_is_not_used(storage, monkeypatch, query):
    _cache(_raw).get()
    monkeypatch.setattr(github, query, getattr(github, query) + " newField")
    with pytest.raises(GitHubError, match="HTTP 502"):
        _cache(_down).get()


@pytest.mark.parametrize("content", [b"", b"{", b"[]", b"null", b"{}", b'{"repo": "o/r"}', b"\xff\xfe\x00", b"[" * 200_000])
def test_a_broken_copy_gives_the_usual_error_not_a_crash(storage, content):
    storage.files["last-read%2Fo%2Fr.json"] = content
    with pytest.raises(GitHubError, match="HTTP 502"):
        _cache(_down).get()


@pytest.mark.parametrize("trouble", [requests.Timeout("too slow"), requests.ConnectionError("no route"), RuntimeError("odd"), MemoryError()])
def test_storage_trouble_never_stops_a_board_that_can_read_github(storage, trouble, caplog):
    storage.fail, t = trouble, [1000.0]
    c = _cache(_raw, t)
    with caplog.at_level(logging.WARNING):
        assert c.get() == (_raw(), 1000.0, None)
    assert "Could not save the copy" in caplog.text
    t[0] = 1400.0
    c.get()
    assert c.get()[1] == 1400.0 and c.wait(0)  # it went on reading GitHub


def test_storage_trouble_while_github_fails_gives_the_usual_error(storage):
    storage.fail = requests.Timeout("too slow")
    with pytest.raises(GitHubError, match="HTTP 502"):
        _cache(_down).get()


def test_a_refused_save_is_logged_without_the_boards_text(storage, caplog):
    storage.status = 403
    with caplog.at_level(logging.DEBUG):
        _cache(_raw).get()
    assert "Could not save the copy" in caplog.text and "403" in caplog.text
    assert "Written before the restart" not in caplog.text


def test_the_boards_text_is_never_logged(storage, caplog):
    with caplog.at_level(logging.DEBUG):
        _cache(_raw).get()
        _cache(_down, [9000.0]).get()
    assert storage.kinds() == ["save", "load"] and "Written before the restart" not in caplog.text


def test_it_asks_google_for_permission_to_write(monkeypatch):
    asked = []

    def default(scopes):
        asked.extend(scopes)
        return "me", "project"

    monkeypatch.setattr("google.auth.default", default)
    monkeypatch.setattr("google.auth.transport.requests.AuthorizedSession", lambda who: ("session of", who))
    assert saved._gcs() == ("session of", "me")
    assert asked == ["https://www.googleapis.com/auth/devstorage.read_write"]


@pytest.mark.parametrize("github_works", [True, False])
def test_storage_that_never_finishes_holds_nobody_for_long(storage, monkeypatch, github_works):
    monkeypatch.setattr(saved, "TOTAL", 0.2)
    storage.stuck, t = threading.Event(), [1000.0]
    began = time.monotonic()
    c = _cache(_raw if github_works else _down, t)
    if github_works:
        assert c.get() == (_raw(), 1000.0, None)
        t[0] = 1400.0
        c.get()
        assert c.get()[1] == 1400.0 and c.wait(0)  # it went on reading GitHub
    else:
        with pytest.raises(GitHubError, match="HTTP 502"):
            c.get()
    assert time.monotonic() - began < 5
    storage.stuck.set()


def test_a_bug_in_the_copy_does_not_leave_the_board_waiting(storage):
    c = _cache(_raw)

    def bug(*_):
        raise RuntimeError("a bug")

    c._saved.pack = bug
    with pytest.raises(RuntimeError):
        c.get()
    assert c.wait(0)


def test_no_credentials_does_not_stop_the_board(monkeypatch):
    def none():
        raise RuntimeError("no credentials")
    monkeypatch.setattr(saved, "_gcs", none)
    assert _cache(_raw).get()[2] is None


def test_a_read_that_is_not_json_does_not_stop_the_board(storage):
    data = {"issues": [], "pullRequests": [], "odd": {1, 2}}
    assert _cache(lambda: data).get()[2] is None
    assert storage.calls == []


def test_the_refresh_lasts_until_the_copy_is_saved_and_runs_alone(storage):
    """Cloud Run takes the CPU away once no request waits, so /api/version must still be waiting during the save. And
    a page view during a slow first save must not start a second refresh, which could be overtaken by the first."""
    t, spawned, seen = [1000.0], [], []
    c = _cache(_raw, t, spawn=spawned.append)
    save = c._saved.save

    def slow(packed):
        t[0] += 400  # longer than the ttl
        seen.append((c.wait(0), c.get()[0] == _raw(), len(spawned)))
        save(packed)

    c._saved.save = slow
    c.get()
    assert seen == [(False, True, 0)] and c.wait(0)


def test_a_waiting_page_is_answered_as_soon_as_the_refresh_ends(storage):
    go, waited = threading.Event(), []
    c = _cache(lambda: (go.wait(5), _raw())[1])
    first = threading.Thread(target=c.get)
    first.start()
    while not c._refreshing:
        time.sleep(0.01)

    def visit():
        began = time.monotonic()
        waited.append((c.wait(5), time.monotonic() - began))

    page = threading.Thread(target=visit)
    page.start()
    time.sleep(0.1)
    go.set()
    page.join()
    first.join()
    assert waited[0][0] and waited[0][1] < 2


def test_a_change_made_on_the_board_during_a_read_is_in_the_copy(storage):
    t, made = [1000.0], []

    def loader():
        if made:  # the second read: the change lands while it runs
            made[0].edit(lambda d: d["issues"][0].update(title="Claimed"))
        return _raw()

    c = _cache(loader, t)
    pack = c._saved.pack
    c._saved.pack = lambda *a: (locked.append(c._lock.locked()), pack(*a))[1]
    locked = []
    c.get()
    made.append(c)
    t[0] = 1400.0
    c.get()
    assert SavedCopy("my-board", "o/r").load()[0]["issues"][0]["title"] == "Claimed"
    assert locked == [True, True]  # packed under the lock, so no change can land halfway


def test_the_board_drawn_from_the_copy_is_the_same_board(storage):
    tracker = {**_node(5, labels=["tracker"]), "bodyHTML": '<ul><li><a href="https://github.com/o/r/issues/77">#77</a></li></ul>'}
    raw = {"issues": [tracker], "pullRequests": [_node(6, kind="pr")], "since": "2026-08-01T00:00:00Z",
           "trackedStates": {77: "CLOSED"}, "labelCounts": {}, "shots": {"6": ["1 Page.png"]}}
    _cache(lambda: raw).get()
    copy, _ = SavedCopy("my-board", "o/r").load()
    assert build_board(copy, NOW) == build_board(raw, NOW) and main.fingerprint(copy) == main.fingerprint(raw)


class _Limited:
    def __init__(self, error, headers):
        self.error, self.headers = error, headers

    def post(self, url, json, headers, timeout):
        return type("Reply", (), {"status_code": 200, "headers": self.headers, "json": lambda _: {"errors": [self.error]}})()


@pytest.mark.parametrize("kind", ["RATE_LIMIT", "RATE_LIMITED"])  # what GitHub sent, and what its guide says
@pytest.mark.parametrize("headers, says", [
    ({"x-ratelimit-reset": "1798047352"}, "it resets at 17:35 UTC."),
    ({}, "it resets within the hour."),
    ({"x-ratelimit-reset": "soon"}, "it resets within the hour."),
])
def test_a_used_up_limit_says_so_and_when_it_ends(kind, headers, says):
    with pytest.raises(GitHubError) as e:
        fetch_repo("token", "o/r", session=_Limited({**USED_UP, "type": kind}, headers))
    assert "hourly limit is used up" in str(e.value) and says in str(e.value)
    assert "user ID" not in str(e.value)


def test_a_local_copy_of_the_board_never_touches_the_bucket(monkeypatch):
    monkeypatch.setattr(main, "CONFIG", type("C", (), {"copy_bucket": "my-board"}))
    assert main._saved_copy() is not None
    for name, value in (("DEMO", "1"), ("DEV_FIXTURE", "a.json")):
        with monkeypatch.context() as m:
            m.setenv(name, value)
            assert main._saved_copy() is None


def test_the_setting(monkeypatch):
    assert config.parse(SETTINGS).copy_bucket == ""
    monkeypatch.setattr(main, "CONFIG", config.parse(SETTINGS))
    assert main._saved_copy() is None
    assert config.parse({**SETTINGS, "read": {"copy_bucket": "my-board"}}).copy_bucket == "my-board"
    for bad in ("gs://my-board", "My Board", 3):
        with pytest.raises(config.ConfigError, match="read.copy_bucket"):
            config.parse({**SETTINGS, "read": {"copy_bucket": bad}})


def test_the_container_holds_every_module():
    """The Dockerfile names each file, so a new module that is left out only fails once deployed."""
    copied = (ROOT / "Dockerfile").read_text()
    for f in ROOT.glob("*.py"):
        assert f" {f.name} " in copied, f.name
