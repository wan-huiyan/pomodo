"""The last good read of GitHub, kept in a private Google Cloud Storage bucket: [read] copy_bucket in pomodo.toml.

It is for a board that starts while GitHub can't be read, which would otherwise have nothing to show. The copy is only
a fallback, so everything here has a time limit and nothing here raises: storage that is missing, slow or refusing
must never hold up a board that can read GitHub.
"""
import hashlib
import json
import logging
import threading
from urllib.parse import quote

import github

log = logging.getLogger("pomodo")
TIMEOUT = (3, 10)  # seconds to connect, then to wait for an answer
TOTAL = 15  # seconds for all of it: signing in, every address tried, and a reply that arrives bit by bit
STORAGE = "https://storage.googleapis.com"


def _gcs():
    import google.auth
    from google.auth.transport.requests import AuthorizedSession
    creds, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/devstorage.read_write"])
    return AuthorizedSession(creds)


class SavedCopy:
    """One repo's copy. A copy of another repo is ignored, and so is one read with other queries: it may lack fields
    the board now needs."""

    def __init__(self, bucket, repo):
        self._bucket, self._name = quote(bucket, safe=""), quote(f"last-read/{repo}.json", safe="")
        asked = github.ISSUES_QUERY + github.PULLS_QUERY
        self._kind = {"repo": repo, "queries": hashlib.sha256(asked.encode()).hexdigest()[:16]}
        self._session = None

    def _storage(self):
        if self._session is None:
            self._session = _gcs()
        return self._session

    def _ask(self, call):
        """call(session)'s reply, or TimeoutError after TOTAL seconds."""
        got = []

        def run():
            try:
                got.append((call(self._storage()), None))
            except Exception as e:
                got.append((None, e))

        t = threading.Thread(target=run, name="saved-copy", daemon=True)
        t.start()
        t.join(TOTAL)
        if not got:
            self._session = None  # the thread left behind still uses that one
            raise TimeoutError(f"no answer in {TOTAL} seconds")
        reply, error = got[0]
        if error:
            raise error
        return reply

    def pack(self, data, read_at):
        """What to store, or None when this read can't be written as JSON."""
        try:
            return json.dumps({**self._kind, "read_at": read_at, "data": data}).encode()
        except Exception as e:
            log.warning("Could not pack the GitHub read for its copy: %s", type(e).__name__)
            return None

    def save(self, packed):
        try:
            url = f"{STORAGE}/upload/storage/v1/b/{self._bucket}/o?uploadType=media&name={self._name}"
            r = self._ask(lambda s: s.post(url, data=packed, headers={"Content-Type": "application/json"}, timeout=TIMEOUT))
            r.raise_for_status()
        except Exception as e:
            log.warning("Could not save the copy of the GitHub read: %s", e)

    def load(self):
        """(data, read_at), or None when there is no copy this board can use."""
        try:
            url = f"{STORAGE}/storage/v1/b/{self._bucket}/o/{self._name}"
            r = self._ask(lambda s: s.get(url, params={"alt": "media"}, timeout=TIMEOUT))
            if r.status_code == 404:
                return None
            r.raise_for_status()
            copy = r.json()
            if {k: copy[k] for k in self._kind} != self._kind:
                log.warning("Ignored the saved copy: it is of another repo, or from another version of the board")
                return None
            return copy["data"], float(copy["read_at"])
        except Exception as e:
            log.warning("Could not use the saved copy of the GitHub read: %s", type(e).__name__)
            return None
