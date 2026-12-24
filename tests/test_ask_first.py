"""The board asks GitHub one cheap question first, and reads everything only when the answer has changed."""
import copy
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

import github
import main
from github import CHANGES_QUERY, AskFirst, Cache, GitHubError, fetch_changes, fetch_repo
from saved import SavedCopy
from test_auth import sign_in
from test_board import _node
from test_saved_copy import storage  # noqa: F401 (a fixture)

ROOT = Path(__file__).resolve().parent.parent
FIELDS = {kind: tuple(re.search(kind + r"\(.*?nodes \{ (.*?) \}", CHANGES_QUERY)[1].split())  # what the real question asks for
          for kind in ("issues", "pullRequests")}


class Github:
    """A GitHub with issues and pull requests in memory. It answers the cheap question and the full read, and counts both.
    `old` is what the full read returns instead, for a server that has not caught up. `during` runs in the middle of it."""

    def __init__(self):
        self.items = {"issues": [_node(1), _node(2)], "pullRequests": [_node(3, kind="pr")]}
        self.asked = self.read = 0
        self.down_ask = self.down_read = False
        self.old = self.during = None
        self.other = ({}, None)  # the screenshots, and the first day read

    def touch(self, number, at, **changes):
        for n in self.items["issues"] + self.items["pullRequests"]:
            if n["number"] == number:
                n.update(changes, updatedAt=at)

    def ask(self):
        self.asked += 1
        if self.down_ask:
            raise GitHubError("GitHub: HTTP 502")
        return {kind: {"totalCount": len(self.items[kind]), "nodes": [
            {f: n[f] for f in FIELDS[kind]}
            for n in sorted(self.items[kind], key=lambda n: n["updatedAt"], reverse=True)[:100]]}
            for kind in FIELDS}, copy.deepcopy(self.other)

    def load(self):
        self.read += 1
        if self.down_read:
            raise GitHubError("GitHub: HTTP 502")
        found = copy.deepcopy(self.old or self.items)
        if self.during:
            self.during()
        return found


@pytest.fixture
def gh():
    return Github()


def _board(gh, t, saved=None):
    """A cache on this GitHub whose refreshes run at once, at the time in t[0]."""
    ask_first = AskFirst(gh.ask, gh.load, clock=lambda: t[0])
    return Cache(ask_first, 120, clock=lambda: t[0], spawn=lambda f: f(), saved=saved)


def _check(c, t, seconds=120):
    """Let the copy get old and look at the board twice: the first look starts the check, the second shows its result."""
    t[0] += seconds
    c.get()
    return c.get()


def _title(c, number):
    return next(n["title"] for n in c.get()[0]["issues"] if n["number"] == number)


# --- when it reads everything, and when it does not ---

def test_an_open_board_where_nothing_changes_reads_everything_twice_an_hour(gh):
    t = [1000.0]
    c = _board(gh, t)
    c.get()
    assert (gh.asked, gh.read) == (1, 1)
    for _ in range(60):  # two hours, checked every 2 minutes
        _check(c, t)
    assert (gh.asked, gh.read) == (61, 5)


def test_an_unchanged_check_counts_as_a_new_read(gh):
    t = [1000.0]
    c = _board(gh, t)
    first = c.get()[0]
    data, at, error = _check(c, t)
    assert data is first and at == 1120.0 and error is None and gh.read == 1
    t[0] += 119
    c.get()
    assert gh.asked == 2  # not asked again before the copy is 2 minutes old


@pytest.mark.parametrize("change", [
    lambda gh: gh.touch(1, "2026-10-28T10:00:00Z", title="New"),
    lambda gh: gh.touch(3, "2026-10-28T10:00:00Z", title="New"),
    lambda gh: gh.touch(1, "2026-10-27T10:00:00Z", state="CLOSED"),  # closed within the second it was last updated in
    lambda gh: gh.touch(3, "2026-10-27T10:00:00Z", isDraft=True),
    lambda gh: gh.touch(3, "2026-10-27T10:00:00Z", reviewDecision="APPROVED"),
    lambda gh: gh.items["issues"].append(_node(4)),
    lambda gh: gh.items["issues"].pop(0),  # deleted, or moved to another repository
    lambda gh: setattr(gh, "other", ({"1": ["after.png"]}, None)),  # a new screenshot
    lambda gh: setattr(gh, "other", ({}, "2026-11-01T00:00:00Z")),  # a new month
], ids=["issue", "pull request", "same second", "draft", "review", "new", "gone", "screenshot", "month"])
def test_a_change_is_read_at_the_next_check(gh, change):
    t = [0.0]
    c = _board(gh, t)
    c.get()
    change(gh)
    data, _, _ = _check(c, t)
    assert gh.read == 2 and data == gh.items
    _check(c, t)
    assert gh.read == 2  # and only once


def test_an_item_deleted_beyond_the_newest_hundred_is_noticed(gh):
    gh.items["issues"] = [_node(n) for n in range(1, 151)]
    for n in gh.items["issues"]:
        n["updatedAt"] = f"2026-10-{1 + n['number'] // 24:02d}T{n['number'] % 24:02d}:00:00Z"
    t = [0.0]
    c = _board(gh, t)
    c.get()
    del gh.items["issues"][0]  # the one updated longest ago
    assert len(_check(c, t)[0]["issues"]) == 149


def test_an_update_that_turns_up_late_is_not_missed(gh):
    """Measured on 23 December 2026: a review comment showed in the update time 14 seconds late, with its own date.
    By then something newer may already be on top, so looking only at the newest update would miss it."""
    t = [0.0]
    c = _board(gh, t)
    gh.touch(2, "2026-10-28T10:00:30Z")
    c.get()
    gh.touch(1, "2026-10-28T10:00:27Z", title="Late")
    _check(c, t)
    assert gh.read == 2 and _title(c, 1) == "Late"


def test_a_change_made_during_the_full_read_is_read_at_the_next_check(gh):
    t = [0.0]
    c = _board(gh, t)
    gh.during = lambda: gh.touch(1, "2026-10-28T10:00:00Z", title="Changed meanwhile")
    c.get()
    gh.during = None
    assert _title(c, 1) == "Item 1"
    _check(c, t)
    assert gh.read == 2 and _title(c, 1) == "Changed meanwhile"


@pytest.mark.parametrize("change", [
    lambda gh: gh.touch(1, "2026-10-28T10:00:00Z", title="New"),
    lambda gh: gh.touch(3, "2026-10-28T10:00:00Z", title="New"),
    lambda gh: gh.items["issues"].append(_node(4)),
    lambda gh: gh.items["pullRequests"].append(_node(4, kind="pr", state="MERGED", closed="2026-10-28T10:00:00Z")),
    lambda gh: gh.touch(1, "2026-10-27T10:00:00Z", state="CLOSED"),
    lambda gh: gh.touch(3, "2026-10-27T10:00:00Z", reviewDecision="APPROVED"),
], ids=["issue", "pull request", "new", "opened and merged", "closed in the same second", "approved in the same second"])
def test_a_full_read_older_than_the_answer_is_done_again(gh, change, caplog):
    t = [0.0]
    c = _board(gh, t)
    c.get()
    gh.old = copy.deepcopy(gh.items)
    change(gh)
    _check(c, t)
    assert gh.read == 2 and c.get()[0] != gh.items and "older than GitHub's list of changes" in caplog.text
    gh.old = None
    _check(c, t)
    assert gh.read == 3 and c.get()[0] == gh.items
    _check(c, t)
    assert gh.read == 3


def test_a_closed_item_missing_from_a_recent_only_read_is_not_read_again_and_again(gh):
    gh.items["issues"].append(_node(9, state="CLOSED", closed="2026-09-30T23:59:59Z"))
    gh.old = {**gh.items, "issues": gh.items["issues"][:2], "since": "2026-10-01T00:00:00Z"}
    t = [0.0]
    c = _board(gh, t)
    c.get()
    _check(c, t)
    assert gh.read == 1
    gh.items["issues"].append(_node(10, state="CLOSED", closed="2026-10-01T00:00:00Z"))  # this one should be in it
    _check(c, t)
    _check(c, t)
    assert gh.read == 3


# --- when GitHub fails ---

def test_a_read_newer_than_the_answer_is_not_called_old(gh, caplog):
    newer = copy.deepcopy(gh.items)
    newer["issues"][0].update(updatedAt="2026-10-28T10:00:00Z", state="CLOSED")  # closed between the question and the read
    gh.old = newer
    _board(gh, [0.0]).get()
    assert gh.read == 1 and "older than" not in caplog.text


def test_a_failed_question_shows_the_error_and_does_not_cost_a_full_read(gh):
    t = [1000.0]
    c = _board(gh, t)
    c.get()
    gh.down_ask = True
    _, at, error = _check(c, t)
    assert at == 1000.0 and "HTTP 502" in error and gh.read == 1
    gh.down_ask = False
    assert _check(c, t, 60)[1:] == (1180.0, None) and gh.read == 1


def test_a_change_is_not_lost_when_the_full_read_fails(gh):
    t = [0.0]
    c = _board(gh, t)
    c.get()
    gh.touch(1, "2026-10-28T10:00:00Z", title="New")
    gh.down_read = True
    assert "HTTP 502" in _check(c, t)[2]
    gh.down_read = False
    assert _check(c, t, 60)[2] is None and _title(c, 1) == "New"


def test_a_failed_full_read_is_tried_again_even_when_the_answer_goes_back(gh):
    t = [0.0]
    c = _board(gh, t)
    c.get()
    gh.other, gh.down_read = ({"1": ["after.png"]}, None), True
    _check(c, t)
    gh.other, gh.down_read = ({}, None), False
    _check(c, t, 60)
    assert gh.read == 3


def test_the_first_check_after_showing_the_saved_copy_reads_everything(gh, storage):  # noqa: F811
    _board(gh, [1000.0], SavedCopy("my-board", "acme/widgets")).get()
    after, t = Github(), [2000.0]
    after.down_ask = True
    c = _board(after, t, SavedCopy("my-board", "acme/widgets"))
    assert c.get()[1] == 1000.0 and after.read == 0
    after.down_ask = False
    after.touch(1, "2026-10-28T10:00:00Z", title="Now")
    assert _check(c, t, 60)[1:] == (2060.0, None) and _title(c, 1) == "Now"


def test_only_a_full_read_is_saved(gh, storage):  # noqa: F811
    t = [1000.0]
    c = _board(gh, t, SavedCopy("my-board", "acme/widgets"))
    c.get()
    _check(c, t)
    assert storage.kinds() == ["save"]
    gh.touch(1, "2026-10-28T10:00:00Z")
    _check(c, t)
    assert storage.kinds() == ["save", "save"]


# --- the board's own changes ---

def _rename(raw):
    raw["issues"][0]["title"] = "Changed on the board"


def test_a_change_made_on_the_board_stays_after_an_unchanged_check(gh):
    t = [0.0]
    c = _board(gh, t)
    c.get()
    c.edit(_rename)
    _check(c, t)
    assert gh.read == 1 and _title(c, 1) == "Changed on the board"


def test_a_board_change_made_during_a_full_read_survives_it(gh):
    t = [0.0]
    c = _board(gh, t)
    c.get()
    gh.touch(2, "2026-10-28T10:00:00Z")
    gh.during = lambda: c.edit(_rename)
    _check(c, t)
    gh.during = None
    assert gh.read == 2 and _title(c, 1) == "Changed on the board"
    _check(c, t)  # nothing new: the change is still there
    assert gh.read == 2 and _title(c, 1) == "Changed on the board"


# --- the question itself ---

class _Session:
    def __init__(self, body):
        self.body, self.sent = body, []

    def post(self, url, json, headers, timeout):
        self.sent.append((json, headers, timeout))
        body = self.body
        return type("R", (), {"status_code": 200, "headers": {}, "json": lambda self: body})()


def test_the_question_asks_for_a_hundred_of_each_newest_first():
    lists = re.findall(r"(issues|pullRequests)\((.*?)\)", CHANGES_QUERY)
    assert lists == [(k, "first: 100, orderBy: {field: UPDATED_AT, direction: DESC}") for k in FIELDS]
    assert CHANGES_QUERY.count("totalCount") == 2
    assert FIELDS == {"issues": ("number", "updatedAt", "state", "closedAt"),
                      "pullRequests": ("number", "updatedAt", "state", "closedAt", "isDraft", "reviewDecision")}


def test_the_question_uses_only_fields_the_full_read_uses_too():
    """A fine-grained token can fail a whole read on one field it may not see. This one has to work with any token
    that can already run the board."""
    fields = set(re.findall(r"[a-zA-Z]+", CHANGES_QUERY.split("{", 1)[1]))
    known = set(re.findall(r"[a-zA-Z]+", github.ISSUES_QUERY + github.PULLS_QUERY + github.CLOSED_PULLS_QUERY))
    assert fields <= known


def test_two_items_updated_in_the_same_second_may_come_in_any_order():
    def ask(*numbers):
        nodes = [{"number": n, "updatedAt": "2026-10-28T10:00:00Z"} for n in numbers]
        return fetch_changes("secret", "o/r", session=_Session({"data": {"repository": {
            k: {"totalCount": 2, "nodes": list(nodes)} for k in FIELDS}}}))
    assert ask(1, 2) == ask(2, 1) != ask(1, 3)


def test_fetch_changes_returns_what_github_says():
    found = {"issues": {"totalCount": 0, "nodes": []}, "pullRequests": {"totalCount": 0, "nodes": []}}
    s = _Session({"data": {"repository": found}})
    assert fetch_changes("secret", "o/r", session=s) == found
    (body, headers, timeout), = s.sent
    assert body == {"query": CHANGES_QUERY, "variables": {"owner": "o", "name": "r"}}
    assert headers["Authorization"].endswith("secret") and timeout


@pytest.mark.parametrize("body, says", [
    ({"data": {"repository": None}}, "cannot see o/r"),
    ({"errors": [{"type": "RATE_LIMIT", "message": "API rate limit already exceeded for user ID 1."}]}, "limit is used up"),
])
def test_fetch_changes_says_what_is_wrong(body, says):
    with pytest.raises(GitHubError, match=says):
        fetch_changes("secret", "o/r", session=_Session(body))


# --- in the app ---

def test_the_app_asks_first():
    code = ("import main; from github import AskFirst; l = main.cache._loader; "
            "print(type(l).__name__, l._ask is main._ask, l._load is main._load)")
    env = {k: v for k, v in os.environ.items() if k not in ("DEMO", "DEV_FIXTURE")}
    out = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env, capture_output=True, text=True, timeout=60)
    assert out.stdout.split() == ["AskFirst", "True", "True"], out.stderr


def test_a_made_up_board_never_asks_github():
    env = {k: v for k, v in os.environ.items() if k != "DEV_FIXTURE"} | {"DEMO": "1"}
    out = subprocess.run([sys.executable, "-c", "import main; print(main.cache._loader is main._load)"], cwd=ROOT, env=env,
                         capture_output=True, text=True, timeout=60)
    assert out.stdout.strip() == "True", out.stderr


def test_what_the_app_compares(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "secret")
    monkeypatch.setattr(main, "fetch_changes", lambda token, repo: (token, repo))
    monkeypatch.setattr(main.shots, "list_shots", lambda: {"1": ["after.png"]})
    monkeypatch.setattr(main, "_since", lambda: "2026-11-01T00:00:00Z")
    assert main._ask() == (("secret", main.REPO), ({"1": ["after.png"]}, "2026-11-01T00:00:00Z"))
    monkeypatch.delenv("GITHUB_TOKEN")
    with pytest.raises(GitHubError, match="GITHUB_TOKEN is not set"):
        main._ask()


def test_an_open_page_is_offered_a_change_and_nothing_when_there_is_none(gh, monkeypatch):
    t = [0.0]
    monkeypatch.setattr(main, "cache", _board(gh, t))
    c = main.app.test_client()
    sign_in(c, "ada-demo")

    def version():
        t[0] += 120
        c.get("/api/version")
        return c.get("/api/version").get_json()["version"]

    first = version()
    assert version() == first and gh.read == 1
    gh.touch(1, "2026-10-28T10:00:00Z", state="CLOSED", closedAt="2026-10-28T10:00:00Z")
    assert version() != first and gh.read == 2
