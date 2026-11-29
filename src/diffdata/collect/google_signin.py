"""Signing in to Google for the Google Docs fetcher (COL-4), through Google's own file picker.

The producer signs in with their own Google account, on their own computer. Google's
Picker opens during sign-in, filtered to the docs they listed or approved (#167). The
producer picks the docs to share, and the sign-in can reach only those (the `drive.file`
scope). So Google enforces the opt-in, not just our code. The token stays on this computer,
and is sent only to Google. The docs' IDs go to Google in the sign-in address, and can stay
in the browser's history. Which docs were picked is kept only in memory.

Two files, in ~/.diffdata/ beside config.toml, outside any repo:
  google-client.json   the app's OAuth client: a "Desktop app" client from the Google
                       Cloud project, downloaded as JSON
  google-token.json    the sign-in, written by `sign_in()`

What this refuses (from the plan's must-refuse list on #52):
  2   any scope but drive.file, in a new token, a refreshed one, or a saved one
  5   keeping the sign-in inside a git repo, or a folder a cloud service syncs
  10  the token in any output or message, or sent anywhere but Google's sign-in server
And from #167's list:
  1   a picker that isn't filtered: with no docs to show, no sign-in opens
  3   doc IDs or Google's address in any output: only the local page's address is printed
  4   the local page doing more than its job: see LocalPage
The standard library does it all: a local page catches Google's answer, and PKCE keeps
the code useless to anyone who sees it.
"""

import base64
import hashlib
import hmac
import http.client
import http.server
import json
import os
import secrets
import socket
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path

from diffdata.common.config import user_config_file
from diffdata.common.paths import find_git_root, synced_by

SCOPE = "https://www.googleapis.com/auth/drive.file"
AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_DOC = "application/vnd.google-apps.document"
CLIENT_FILE = "google-client.json"
TOKEN_FILE = "google-token.json"
# How long to wait for the producer to finish signing in and picking, in seconds.
WAIT = 300
# How long one connection to the local page can keep it waiting, and how long closing the
# page waits for its threads, in seconds.
CONNECTION_WAIT = 10
CLOSE_WAIT = 2
# The most docs one picker shows, and one export fetches (#167).
LIMIT = 100
SIGN_IN_AGAIN = "Sign in again with: diffdata collect google-docs sign-in"


class SignInError(Exception):
    """The sign-in can't be made or used. The message never holds the token."""


@dataclass(frozen=True)
class SignedIn:
    """A finished sign-in. The IDs stay in memory: they're never saved, and repr=False keeps
    them out of any message that shows this object."""

    shown: frozenset[str] = field(repr=False)  # the docs the picker was filtered to
    picked: frozenset[str] = field(repr=False)  # those of them that were picked
    others: int  # how many other IDs Google sent back, which are never asked for
    path: Path

    @property
    def report(self) -> str:
        """Counts only."""
        others = (
            f" Google also sent back {self.others} other file(s): they're never read."
            if self.others
            else ""
        )
        return (
            f"Signed in. Docs picked: {len(self.picked)} of the {len(self.shown)} listed or "
            f"approved.{others} The sign-in is saved in {self.path}."
        )


def signin_home(home: Path | None = None) -> Path:
    """Where the sign-in lives: ~/.diffdata/, the folder config.toml is in. Refused if
    it's inside a git repo or a synced folder, where the token could leave this computer."""
    home = (home or user_config_file().parent).expanduser().resolve()
    if repo := find_git_root(home):
        raise SignInError(
            f"{home} is inside the git repository at {repo}. The Google sign-in must never "
            "be committed, so it can't be kept there."
        )
    if service := synced_by(home):
        raise SignInError(
            f"{home} looks like it's synced by {service}. The Google sign-in must stay on "
            "this computer, so it can't be kept there."
        )
    return home


def load_client(home: Path) -> dict:
    """The app's OAuth client, from google-client.json. It must be a Desktop app client."""
    path = home / CLIENT_FILE
    if not path.is_file():
        raise SignInError(
            f"No {CLIENT_FILE} in {home}. Download the Google Cloud project's Desktop app "
            f"client as JSON and save it there."
        )
    try:
        client = json.loads(path.read_text(encoding="utf-8")).get("installed") or {}
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, AttributeError) as e:
        raise SignInError(f"{path} can't be read as a Google client file.") from e
    if not client.get("client_id"):
        raise SignInError(f"{path} isn't a Desktop app client: it has no installed.client_id.")
    return client


def check_docs(docs: list[str]) -> None:
    """Refuse a sign-in with no docs to show: Google's Picker shows every file when
    `file_ids` is empty (#167, must-refuse 1)."""
    if not docs or not all(docs):
        raise SignInError(
            "There are no listed or approved Google Docs to show, so no sign-in was opened."
        )
    if len(docs) > LIMIT:
        raise SignInError(f"One sign-in shows {LIMIT} docs at most, so none was opened.")


def sign_in_link(
    client: dict, redirect: str, state: str, challenge: str, docs: Iterable[str]
) -> str:
    """Google's sign-in page, asking for drive.file only and opening its Picker on these
    Google Docs only, so the producer picks the docs the sign-in can reach."""
    docs = list(docs)
    check_docs(docs)
    params = {
        "client_id": client["client_id"],
        "redirect_uri": redirect,
        "response_type": "code",
        "scope": SCOPE,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "access_type": "offline",
        "prompt": "consent",
        "state": state,
        "trigger_onepick": "true",
        "allow_multiple": "true",
        "mimetypes": GOOGLE_DOC,
        "file_ids": ",".join(docs),
    }
    return f"{AUTH_URL}?{urllib.parse.urlencode(params)}"


def check_scope(token: dict) -> None:
    """Refuse a token that can reach anything beyond the picked docs (must-refuse item 2)."""
    if set(str(token.get("scope", "")).split()) != {SCOPE}:
        raise SignInError(f"The Google sign-in isn't limited to the picked docs. {SIGN_IN_AGAIN}")


def ask_for_token(opener: Callable, fields: dict) -> dict:
    """Send one form to Google's sign-in server, the only place this sends anything to."""
    request = urllib.request.Request(
        TOKEN_URL,
        data=urllib.parse.urlencode(fields).encode(),
        method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
    )
    try:
        with opener(request, timeout=60) as response:
            token = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        # Google's error body isn't shown: an error message never repeats what was sent.
        raise SignInError(f"Google refused the sign-in (HTTP {e.code}). {SIGN_IN_AGAIN}") from None
    except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError) as e:
        raise SignInError(f"Couldn't reach Google's sign-in server ({type(e).__name__}).") from None
    if not isinstance(token, dict) or not token.get("access_token"):
        raise SignInError(f"Google's answer held no sign-in. {SIGN_IN_AGAIN}")
    return token


def save_token(home: Path, token: dict, client: dict, now: float) -> Path:
    """Write the sign-in to google-token.json, readable only by this user where the system
    allows. A temporary file first, so a save cut short leaves the old one."""
    saved = {
        "access_token": token["access_token"],
        "refresh_token": token.get("refresh_token"),
        "scope": token["scope"],
        "expires_at": now + int(token.get("expires_in", 3600)) - 60,
        "client_id": client["client_id"],
    }
    home.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(dir=home, prefix=".saving-")
    path = home / TOKEN_FILE
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as f:
            json.dump(saved, f)
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)  # it holds the token
        raise
    return path


class LocalPage(http.server.ThreadingHTTPServer):
    """The page on this computer that starts the sign-in and catches Google's answer. It
    listens on 127.0.0.1 only, and answers two requests, once each (#167, must-refuse 4):
      - its random address sends the browser on to Google's sign-in
      - `/` with this sign-in's state is Google's answer, and ends the wait
    Anything else gets a plain "not found": it doesn't end the sign-in, and never shows
    Google's address. Each connection has its own thread, so one that sends nothing (a
    browser may open spare ones) can't hold up the others."""

    daemon_threads = True
    # The port is always a new one, so it's never shared with another program.
    allow_reuse_address = False
    allow_reuse_port = False

    def __init__(self, state: str):
        self.state = state
        self.start_path = f"/{secrets.token_urlsafe(32)}"
        self.link: str | None = None  # Google's sign-in, until it's been used
        self.answer: dict[str, str] | None = None
        self.answered = threading.Event()
        self.lock = threading.Lock()
        self.connections: dict[socket.socket, threading.Thread] = {}
        self.serving: threading.Thread | None = None
        super().__init__(("127.0.0.1", 0), PageRequest)
        self.address = f"http://127.0.0.1:{self.server_port}"

    def start(self, link: str) -> str:
        """Start answering. Returns the one-time address that leads to `link`."""
        self.link = link
        self.serving = threading.Thread(target=self.serve_forever, args=(0.1,), daemon=True)
        self.serving.start()
        return f"{self.address}{self.start_path}"

    def use_link(self) -> str | None:
        with self.lock:
            link, self.link = self.link, None
            return link

    def take_answer(self, query: str) -> bool:
        """Keep Google's answer, if it's the first one with this sign-in's state."""
        found = urllib.parse.parse_qs(query)
        states = found.get("state", [])
        # As bytes: compare_digest refuses text that isn't ASCII.
        if len(states) != 1 or not hmac.compare_digest(states[0].encode(), self.state.encode()):
            return False
        with self.lock:
            if self.answer is not None:
                return False
            self.answer = {k: v[0] for k, v in found.items()}
            return True

    def process_request(self, request, client_address):
        thread = threading.Thread(
            target=self.process_request_thread, args=(request, client_address), daemon=True
        )
        with self.lock:
            self.connections[request] = thread
        thread.start()

    def shutdown_request(self, request):
        with self.lock:
            self.connections.pop(request, None)
        super().shutdown_request(request)

    def handle_error(self, request, client_address):
        pass  # the default prints a traceback

    def close(self) -> None:
        """Stop answering and close every connection, however slow or stuck."""
        if self.serving is not None:
            self.shutdown()
            self.serving.join(CLOSE_WAIT)
        self.server_close()
        with self.lock:
            connections = dict(self.connections)
        for connection in connections:
            try:
                connection.shutdown(socket.SHUT_RDWR)  # ends a read that's waiting
            except OSError:
                pass  # closed already
        deadline = time.monotonic() + CLOSE_WAIT
        for thread in connections.values():
            thread.join(max(0.0, deadline - time.monotonic()))


class PageRequest(http.server.BaseHTTPRequestHandler):
    """One request to the LocalPage."""

    server: LocalPage
    timeout = CONNECTION_WAIT

    def do_GET(self):  # noqa: N802 (the name http.server calls)
        page = self.server
        path, _, query = self.path.partition("?")
        # A site can point its own name at this computer, so the name asked for counts too.
        if f"http://{self.headers.get('Host', '')}" != page.address:
            self.reply(404, "Not found.")
        elif self.path == page.start_path and (link := page.use_link()) is not None:
            self.reply(302, "", link)
        elif path == "/" and page.take_answer(query):
            try:
                # Said before the answer is used, so it doesn't claim the sign-in worked.
                self.reply(
                    200,
                    "diffdata got Google's answer. You can close this tab and check the terminal.",
                )
            finally:
                page.answered.set()  # even if the browser has gone
        else:
            self.reply(404, "Not found.")

    def reply(self, status: int, text: str, location: str | None = None) -> None:
        body = f"<h3>{text}</h3>".encode() if text else b""
        self.send_response(status)
        if location is not None:
            self.send_header("Location", location)
        # Neither kept by the browser, nor sent on: the local address holds a random part,
        # and Google's answer holds the code.
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass  # the request line holds the code, so it's never printed


def sign_in(
    docs: Iterable[str],
    home: Path | None = None,
    opener: Callable = urllib.request.urlopen,
    browser: Callable[[str], object] = webbrowser.open,
    timeout: float = WAIT,
    now: Callable[[], float] = time.time,
) -> SignedIn:
    """Sign in through Google's Picker, showing only `docs`, and save the token. `docs` are
    the ones listed in config.toml or approved at review: the caller reads them again just
    before this. Returns which were picked, in memory only."""
    docs = list(docs)
    check_docs(docs)
    home = signin_home(home)
    client = load_client(home)
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest())
    challenge = challenge.rstrip(b"=").decode()
    state = secrets.token_urlsafe(16)
    page = LocalPage(state)
    deadline = time.monotonic() + timeout
    try:
        redirect = page.address
        start = page.start(sign_in_link(client, redirect, state, challenge, docs))
        print(
            f"Opening Google's sign-in in your browser. In its list, select all {len(docs)} "
            "doc(s), then allow access. If it doesn't open, visit this address on this "
            f"computer (it works once):\n{start}",
            flush=True,
        )
        try:
            browser(start)
        except Exception:  # the printed address still works
            pass
        page.answered.wait(max(0.0, deadline - time.monotonic()))
        answer = page.answer
    finally:
        page.close()
    if answer is None:  # the tab was closed, or it took longer than WAIT
        raise SignInError(f"No answer from the sign-in page: it timed out. {SIGN_IN_AGAIN}")
    if "error" in answer:
        # Someone cancelling is one reason of several, and Google's own words aren't shown.
        raise SignInError(
            f"The sign-in didn't finish: it was cancelled, or Google refused it. {SIGN_IN_AGAIN}"
        )
    if "code" not in answer:
        raise SignInError(f"The sign-in didn't finish. {SIGN_IN_AGAIN}")
    token = ask_for_token(
        opener,
        {
            "code": answer["code"],
            "client_id": client["client_id"],
            "client_secret": client.get("client_secret", ""),
            "redirect_uri": redirect,
            "grant_type": "authorization_code",
            "code_verifier": verifier,
        },
    )
    check_scope(token)
    path = save_token(home, token, client, now())
    came_back = {i for i in answer.get("picked_file_ids", "").split(",") if i}
    shown = frozenset(docs)
    return SignedIn(shown, shown & came_back, len(came_back - shown), path)


def access_token(
    home: Path | None = None,
    opener: Callable = urllib.request.urlopen,
    now: Callable[[], float] = time.time,
) -> str:
    """The saved sign-in's access token, refreshed when it has run out. The scope is checked
    every time, so a token edited by hand or changed by Google is refused."""
    home = signin_home(home)
    path = home / TOKEN_FILE
    if not path.is_file():
        raise SignInError(f"Not signed in to Google yet. {SIGN_IN_AGAIN}")
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as e:
        raise SignInError(f"{path} can't be read. {SIGN_IN_AGAIN}") from e
    usable = (
        isinstance(saved, dict)
        and isinstance(saved.get("access_token"), str)
        and isinstance(saved.get("expires_at", 0), int | float)
    )
    if not usable:
        raise SignInError(f"{path} can't be read. {SIGN_IN_AGAIN}")
    check_scope(saved)
    if now() < saved.get("expires_at", 0):
        return saved["access_token"]
    if not saved.get("refresh_token"):
        raise SignInError(f"The Google sign-in has run out. {SIGN_IN_AGAIN}")
    client = load_client(home)
    token = ask_for_token(
        opener,
        {
            "client_id": client["client_id"],
            "client_secret": client.get("client_secret", ""),
            "refresh_token": saved["refresh_token"],
            "grant_type": "refresh_token",
        },
    )
    token.setdefault("scope", saved["scope"])
    token.setdefault("refresh_token", saved["refresh_token"])
    check_scope(token)
    save_token(home, token, client, now())
    return token["access_token"]
