"""Signing in to Google through its Picker: what's asked for, where the sign-in is kept, and
what's refused. A fake Google and a fake browser; no network. Every value is made up."""

import http.client
import io
import json
import socket
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request

import pytest

from diffdata import cli
from diffdata.collect import google_signin
from diffdata.collect.google_signin import SCOPE, SignInError, access_token, sign_in

CLIENT = {"installed": {"client_id": "FAKE-CLIENT.apps.example", "client_secret": "FAKE-SECRET"}}
TOKEN = "FAKE-ACCESS-TOKEN-0001"
REFRESH = "FAKE-REFRESH-TOKEN-0001"
DOCS = ["FAKE-DOC-0001", "FAKE-DOC-0002", "FAKE-DOC-0003"]
READONLY = "https://www.googleapis.com/auth/drive.readonly"


@pytest.fixture
def home(tmp_path):
    """~/.diffdata/ with a client file in it, outside any repo."""
    folder = tmp_path / "home" / ".diffdata"
    folder.mkdir(parents=True)
    (folder / "google-client.json").write_text(json.dumps(CLIENT), encoding="utf-8")
    return folder


class FakeGoogle:
    """Answers token requests with the given token, and records every request."""

    def __init__(self, token: dict | None = None, error: int | None = None):
        self.token = token if token is not None else {}
        self.error = error
        self.requests: list[urllib.request.Request] = []

    def __call__(self, request, timeout=None):
        self.requests.append(request)
        if self.error:
            body = io.BytesIO(json.dumps({"error": "invalid_grant", "echo": TOKEN}).encode())
            raise urllib.error.HTTPError(request.full_url, self.error, "refused", {}, body)
        return io.BytesIO(json.dumps(self.token).encode())

    def form(self, n: int = -1) -> dict:
        return dict(urllib.parse.parse_qsl(self.requests[n].data.decode()))


def granted(scope: str = SCOPE) -> dict:
    return {"access_token": TOKEN, "refresh_token": REFRESH, "expires_in": 3600, "scope": scope}


def ask(address: str, target: str, **headers) -> http.client.HTTPResponse:
    """One request to the local page, with no redirect followed. Its body is read."""
    connection = http.client.HTTPConnection(urllib.parse.urlparse(address).netloc, timeout=10)
    try:
        connection.request("GET", target, headers=headers)
        response = connection.getresponse()
        response.body = response.read()
        return response
    finally:
        connection.close()


def browser(answer: dict | None = None, before=None):
    """A fake browser: it opens the local address, reads the Google link it's sent on to, and
    sends Google's answer back to the local page, as Google does after the producer signs in
    and picks. `before` runs between the two, with the address and the link's query. Keeps
    each address it opened, and each link's query."""

    def open_address(address: str) -> None:
        open_address.opened.append(address)
        start = ask(address, urllib.parse.urlparse(address).path)
        link = start.getheader("Location")
        query = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(link).query))
        open_address.start = start
        open_address.links.append(query)
        if before:
            before(address, query)
        if answer is not None:
            reply = {"state": query["state"], **answer}
            ask(address, f"/?{urllib.parse.urlencode(reply)}")

    open_address.opened, open_address.links = [], []
    return open_address


PICKED = {"code": "FAKE-CODE", "picked_file_ids": "FAKE-DOC-0001,FAKE-DOC-0002"}


def test_the_sign_in_link_asks_for_drive_file_only_and_opens_the_picker():
    link = google_signin.sign_in_link(
        CLIENT["installed"], "http://127.0.0.1:1", "FAKE-STATE", "FAKE-CHALLENGE", DOCS
    )
    assert link.startswith("https://accounts.google.com/o/oauth2/v2/auth?")
    query = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(link).query))
    assert query["scope"] == SCOPE
    assert query["trigger_onepick"] == "true"
    assert query["mimetypes"] == "application/vnd.google-apps.document"
    assert (query["code_challenge_method"], query["prompt"]) == ("S256", "consent")


def test_signing_in_saves_the_token_beside_config_and_reports_counts_only(home, capsys):
    google = FakeGoogle(granted())
    signed = sign_in(DOCS, home, opener=google, browser=browser(PICKED), timeout=10)
    assert signed.picked == {"FAKE-DOC-0001", "FAKE-DOC-0002"}
    assert signed.report.startswith("Signed in. Docs picked: 2 of the 3 listed or approved. The")
    report = signed.report + repr(signed)
    saved = json.loads((home / "google-token.json").read_text("utf-8"))
    assert (saved["access_token"], saved["scope"]) == (TOKEN, SCOPE)
    # One request in all: the code swapped for a token, at Google's sign-in server.
    (request,) = google.requests
    assert (request.get_method(), request.host) == ("POST", "oauth2.googleapis.com")
    assert google.form()["code"] == "FAKE-CODE" and google.form()["code_verifier"]
    # The token is never shown (item 10), and neither are the picked docs' IDs.
    printed = capsys.readouterr()
    shown = report + printed.out + printed.err
    assert TOKEN not in shown and REFRESH not in shown and "FAKE-DOC-0001" not in shown
    assert "FAKE-CODE" not in shown  # the local page doesn't log the request


@pytest.mark.parametrize("scope", [READONLY, f"{SCOPE} {READONLY}", ""])
def test_a_token_that_reaches_more_than_the_picked_docs_is_refused(home, scope):
    # Must-refuse item 2: drive.file only, never alongside anything else.
    google = FakeGoogle(granted(scope))
    with pytest.raises(SignInError, match="isn't limited to the picked docs"):
        sign_in(DOCS, home, opener=google, browser=browser(PICKED), timeout=10)
    assert not (home / "google-token.json").exists()


@pytest.mark.parametrize("error", ["access_denied", "invalid_scope"])
def test_a_sign_in_google_answers_with_an_error_saves_nothing(home, error):
    # Only the first of these is someone cancelling, so the message gives both reasons.
    google = FakeGoogle(granted())
    with pytest.raises(SignInError, match="didn't finish") as stopped:
        sign_in(DOCS, home, opener=google, browser=browser({"error": error}), timeout=10)
    assert "cancelled, or Google refused it" in str(stopped.value)
    assert google.requests == [] and not (home / "google-token.json").exists()


def test_a_sign_in_nobody_finishes_says_it_timed_out_and_saves_nothing(home):
    # Someone who took too long, or closed the tab, isn't told it looks like an attack.
    google = FakeGoogle(granted())
    with pytest.raises(SignInError, match="timed out"):
        sign_in(DOCS, home, opener=google, browser=lambda link: None, timeout=0.2)
    assert google.requests == [] and not (home / "google-token.json").exists()


def test_a_refused_sign_in_never_shows_what_google_sent_back(home):
    # Item 10: Google's error body here even echoes the token, and it's left out.
    google = FakeGoogle(error=400)
    with pytest.raises(SignInError) as refused:
        sign_in(DOCS, home, opener=google, browser=browser(PICKED), timeout=10)
    assert "HTTP 400" in str(refused.value) and TOKEN not in str(refused.value)


def test_google_being_unreachable_saves_nothing(home):
    def unreachable(request, timeout=None):
        raise urllib.error.URLError("no network")

    with pytest.raises(SignInError, match="Couldn't reach Google's sign-in server"):
        sign_in(DOCS, home, opener=unreachable, browser=browser(PICKED), timeout=10)
    assert not (home / "google-token.json").exists()


def test_an_answer_with_no_access_token_saves_nothing(home):
    google = FakeGoogle({"scope": SCOPE})
    with pytest.raises(SignInError, match="held no sign-in"):
        sign_in(DOCS, home, opener=google, browser=browser(PICKED), timeout=10)
    assert not (home / "google-token.json").exists()


def test_a_save_cut_short_leaves_the_old_sign_in_and_no_copy_of_the_token(home, monkeypatch):
    saved(home)
    before = (home / "google-token.json").read_text("utf-8")

    def full_disk(*args):
        raise OSError("No space left")

    monkeypatch.setattr(google_signin.os, "replace", full_disk)
    with pytest.raises(OSError, match="No space left"):
        google_signin.save_token(home, granted(), CLIENT["installed"], 1000.0)
    assert list(home.glob(".saving-*")) == []
    assert (home / "google-token.json").read_text("utf-8") == before


def test_the_sign_in_is_never_kept_inside_a_repo(tmp_path):
    # Must-refuse item 5: a home folder inside a git repo stops everything.
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / ".diffdata").mkdir()
    (repo / ".diffdata" / "google-client.json").write_text(json.dumps(CLIENT), "utf-8")
    opened, google = browser(PICKED), FakeGoogle(granted())
    with pytest.raises(SignInError, match="inside the git repository"):
        sign_in(DOCS, repo / ".diffdata", opener=google, browser=opened, timeout=10)
    assert opened.opened == [] and google.requests == []
    assert not (repo / ".diffdata" / "google-token.json").exists()


def test_the_sign_in_is_never_kept_in_a_synced_folder(tmp_path):
    # Also item 5: a cloud service would copy the token off this computer.
    home = tmp_path / "OneDrive" / ".diffdata"
    home.mkdir(parents=True)
    (home / "google-client.json").write_text(json.dumps(CLIENT), "utf-8")
    opened, google = browser(PICKED), FakeGoogle(granted())
    with pytest.raises(SignInError, match="synced by"):
        sign_in(DOCS, home, opener=google, browser=opened, timeout=10)
    assert opened.opened == [] and google.requests == []
    assert not (home / "google-token.json").exists()
    # A saved sign-in there isn't used either.
    with pytest.raises(SignInError, match="synced by"):
        access_token(home)


def test_a_missing_client_file_says_where_it_goes(tmp_path):
    with pytest.raises(SignInError, match="No google-client.json"):
        sign_in(DOCS, tmp_path / ".diffdata", browser=browser(PICKED), timeout=10)


@pytest.mark.parametrize(
    "content, why",
    [
        (b"{ not json", "can't be read"),
        (b"\xff\xfe", "can't be read"),
        (b"[]", "can't be read"),
        (b'{"web": {"client_id": "FAKE-CLIENT.apps.example"}}', "isn't a Desktop app client"),
    ],
)
def test_a_client_file_that_cant_be_used_is_refused_before_the_browser_opens(home, content, why):
    (home / "google-client.json").write_bytes(content)
    opened = browser(PICKED)
    with pytest.raises(SignInError, match=why):
        sign_in(DOCS, home, opener=FakeGoogle(granted()), browser=opened, timeout=10)
    assert opened.opened == []


def saved(home, scope=SCOPE, expires_at=2000.0, refresh=REFRESH):
    token = {"access_token": TOKEN, "refresh_token": refresh, "scope": scope}
    (home / "google-token.json").write_text(json.dumps(token | {"expires_at": expires_at}))


def test_a_saved_sign_in_is_used_until_it_runs_out(home):
    saved(home)
    google = FakeGoogle()
    assert access_token(home, opener=google, now=lambda: 1000.0) == TOKEN
    assert google.requests == []


def test_a_run_out_sign_in_is_refreshed_and_still_checked(home):
    saved(home)
    google = FakeGoogle({"access_token": "FAKE-ACCESS-TOKEN-0002", "expires_in": 3600})
    assert access_token(home, opener=google, now=lambda: 3000.0) == "FAKE-ACCESS-TOKEN-0002"
    assert google.form()["grant_type"] == "refresh_token"
    stored = json.loads((home / "google-token.json").read_text("utf-8"))
    assert (stored["scope"], stored["refresh_token"]) == (SCOPE, REFRESH)
    # A refresh that comes back wider than drive.file is refused, and not saved.
    google = FakeGoogle({"access_token": "FAKE-ACCESS-TOKEN-0003", "scope": READONLY})
    with pytest.raises(SignInError, match="isn't limited"):
        access_token(home, opener=google, now=lambda: 9e9)
    assert json.loads((home / "google-token.json").read_text("utf-8"))["scope"] == SCOPE


def test_a_saved_sign_in_with_a_wider_scope_is_refused_before_any_request(home):
    saved(home, scope=READONLY)
    google = FakeGoogle(granted())
    with pytest.raises(SignInError, match="isn't limited"):
        access_token(home, opener=google, now=lambda: 3000.0)
    assert google.requests == []


def test_a_run_out_sign_in_with_no_refresh_token_asks_to_sign_in_again(home):
    saved(home, refresh=None)
    google = FakeGoogle(granted())
    with pytest.raises(SignInError, match="has run out"):
        access_token(home, opener=google, now=lambda: 3000.0)
    assert google.requests == []


@pytest.mark.parametrize(
    "content",
    [
        b"{ not json",
        b"\xff\xfe",
        b"[]",
        json.dumps({"scope": SCOPE, "expires_at": 2000.0}).encode(),
        json.dumps({"access_token": TOKEN, "scope": SCOPE, "expires_at": "soon"}).encode(),
    ],
    ids=["not json", "not text", "a list", "no access token", "text in expires_at"],
)
def test_a_saved_sign_in_that_cant_be_used_says_to_sign_in_again(home, content):
    (home / "google-token.json").write_bytes(content)
    google = FakeGoogle(granted())
    with pytest.raises(SignInError, match="can't be read. Sign in again") as refused:
        access_token(home, opener=google, now=lambda: 1000.0)
    assert google.requests == [] and TOKEN not in str(refused.value)


def test_not_signed_in_yet_says_how(home):
    with pytest.raises(SignInError, match="diffdata collect google-docs sign-in"):
        access_token(home)


def hand_run_config(tmp_path, config_file, *docs) -> None:
    config_file.parent.mkdir(parents=True, exist_ok=True)
    config_file.write_text(
        f'[local]\ndata_dir = "{(tmp_path / "data").as_posix()}"\n'
        f"[sources]\ngoogle_docs = {json.dumps(docs)}\n",
        "utf-8",
    )


LISTED = "FAKE-DOC-00000000000000000001"


def test_the_command_reports_a_refusal_without_a_traceback(
    monkeypatch, capsys, tmp_path, no_real_config
):
    def refuse(docs):
        raise SignInError("No google-client.json in FAKE-HOME.")

    hand_run_config(tmp_path, no_real_config, LISTED)
    monkeypatch.setattr(google_signin, "sign_in", refuse)
    assert cli.main(["collect", "google-docs", "sign-in"]) == 1
    assert capsys.readouterr().err == "diffdata: No google-client.json in FAKE-HOME.\n"


def test_must_refuse_167_1_the_hand_run_sign_in_shows_only_listed_and_approved_docs(
    monkeypatch, capsys, tmp_path, no_real_config
):
    shown = []

    def record(docs):
        shown.append(docs)
        return google_signin.SignedIn(frozenset(docs), frozenset(docs[:1]), 0, tmp_path)

    hand_run_config(tmp_path, no_real_config, LISTED)
    rows = [("FAKE-APPROVED-0001", "approved"), ("FAKE-GONE-00000001", "approved")]
    rows.append(("FAKE-GONE-00000001", "withdrawn"))
    (no_real_config.parent / "approvals.jsonl").write_text(
        "".join(
            json.dumps({"key": f"google:{doc}", "decision": said, "at": "x", "answer": "x"}) + "\n"
            for doc, said in rows
        ),
        "utf-8",
    )
    monkeypatch.setattr(google_signin, "sign_in", record)
    assert cli.main(["collect", "google-docs", "sign-in"]) == 0
    assert shown == [[LISTED, "FAKE-APPROVED-0001"]]
    out = capsys.readouterr().out
    assert "Docs picked: 1 of the 2" in out and "FAKE-" not in out


def test_the_hand_run_sign_in_shows_100_of_101_docs_and_says_so(
    monkeypatch, capsys, tmp_path, no_real_config
):
    docs = [f"FAKE-DOC-{n:020}" for n in range(101)]
    shown = []

    def record(asked):
        shown.append(asked)
        return google_signin.SignedIn(frozenset(asked), frozenset(), 0, tmp_path)

    hand_run_config(tmp_path, no_real_config, *docs)
    monkeypatch.setattr(google_signin, "sign_in", record)
    assert cli.main(["collect", "google-docs", "sign-in"]) == 0
    assert shown == [docs[:100]]
    assert "1 doc(s) weren't shown: 100 at most" in capsys.readouterr().out


def test_must_refuse_167_1_the_hand_run_sign_in_opens_nothing_with_no_docs(
    monkeypatch, capsys, tmp_path, no_real_config
):
    hand_run_config(tmp_path, no_real_config)
    monkeypatch.setattr(google_signin, "LocalPage", lambda *a: pytest.fail("a sign-in started"))
    assert cli.main(["collect", "google-docs", "sign-in"]) == 1
    assert "no listed or approved Google Docs" in capsys.readouterr().err


@pytest.mark.parametrize("step", [["sign-in"], ["build"], []])
def test_must_refuse_167_3_an_unexpected_error_in_a_command_shows_only_its_type(
    monkeypatch, capsys, tmp_path, no_real_config, step
):
    def boom(*args, **kwargs):
        raise OSError(f"can't write /made/up/{LISTED}")

    hand_run_config(tmp_path, no_real_config, LISTED)
    monkeypatch.setattr(google_signin, "sign_in", boom)
    monkeypatch.setattr(cli.google_fetch, "collect", boom)
    monkeypatch.setattr(cli.google_fetch, "build_report", boom)
    assert cli.main(["collect", "google-docs", *step]) == 1
    printed = capsys.readouterr()
    assert printed.err == "diffdata: stopped on an unexpected OSError.\n" and printed.out == ""


# #167, must-refuse 1: the picker shows only the docs it's given, and never opens unfiltered


def test_must_refuse_167_1_the_picker_is_sent_exactly_these_ids(home):
    opened = browser(PICKED)
    sign_in(DOCS, home, opener=FakeGoogle(granted()), browser=opened, timeout=10)
    (query,) = opened.links
    assert query["file_ids"] == "FAKE-DOC-0001,FAKE-DOC-0002,FAKE-DOC-0003"
    assert (query["allow_multiple"], query["scope"]) == ("true", SCOPE)


@pytest.mark.parametrize("docs", [[], [""], ["FAKE-DOC-0001", ""]])
def test_must_refuse_167_1_with_no_docs_to_show_no_sign_in_opens(home, docs):
    opened = browser(PICKED)
    with pytest.raises(SignInError, match="no listed or approved Google Docs"):
        sign_in(docs, home, opener=FakeGoogle(granted()), browser=opened, timeout=10)
    assert opened.opened == []


def test_one_sign_in_shows_100_docs_and_never_101(home):
    docs = [f"FAKE-DOC-{n:04}" for n in range(101)]
    opened = browser(PICKED)
    with pytest.raises(SignInError, match="100 docs at most"):
        sign_in(docs, home, opener=FakeGoogle(granted()), browser=opened, timeout=10)
    assert opened.opened == []
    sign_in(docs[:100], home, opener=FakeGoogle(granted()), browser=opened, timeout=10)
    assert opened.links[0]["file_ids"].split(",") == docs[:100]


def test_the_ids_are_url_encoded_and_cant_add_a_parameter():
    docs = ["FAKE_DOC-1", "FAKE&scope=other#x y"]
    link = google_signin.sign_in_link(CLIENT["installed"], "http://x", "S", "C", docs)
    query = urllib.parse.parse_qs(urllib.parse.urlparse(link).query)
    assert query["file_ids"] == [",".join(docs)] and query["scope"] == [SCOPE]
    assert "file_ids=FAKE_DOC-1%2CFAKE%26scope%3Dother%23x+y" in link


def test_must_refuse_167_2_an_extra_id_google_sends_back_doesnt_count_as_picked(home):
    answer = PICKED | {"picked_file_ids": "FAKE-DOC-0001,FAKE-EXTRA-0009"}
    google = FakeGoogle(granted())
    signed = sign_in(DOCS, home, opener=google, browser=browser(answer), timeout=10)
    assert signed.picked == {"FAKE-DOC-0001"}
    assert "1 of the 3" in signed.report and "1 other file(s): they're never read" in signed.report


def test_no_picks_sent_back_counts_as_none_picked(home):
    google = FakeGoogle(granted())
    signed = sign_in(DOCS, home, opener=google, browser=browser({"code": "X"}), timeout=10)
    assert signed.picked == frozenset() and "0 of the 3" in signed.report


# #167, must-refuse 3: no doc ID and no Google address in any output


@pytest.mark.parametrize("ends", ["success", "timeout", "wrong answer", "refused", "unexpected"])
def test_must_refuse_167_3_nothing_shown_or_saved_holds_an_id_or_googles_address(home, capfd, ends):
    google, answer, before = FakeGoogle(granted()), PICKED, None
    if ends == "timeout":
        answer = None
    elif ends == "wrong answer":
        answer = {"state": "FAKE-OTHER", **PICKED}
    elif ends == "refused":
        google = FakeGoogle(error=400)
    elif ends == "unexpected":

        def before(address, query):
            raise RuntimeError("FAKE-DOC-0001 https://accounts.google.com/x")

    opened = browser(answer, before)
    shown = ""
    try:
        shown = sign_in(DOCS, home, opener=google, browser=opened, timeout=1).report
    except SignInError as e:
        shown = "".join(traceback.format_exception(e))
    out, err = capfd.readouterr()
    assert opened.opened[0] in out  # the printed backup is the local address, as opened
    for value in ("FAKE-DOC", "google.com", "file_ids", "FAKE-CODE", "FAKE-OTHER", TOKEN):
        assert value not in shown + out + err
    assert opened.links[0]["state"] not in shown + out + err
    for path in home.iterdir():
        assert "FAKE-DOC" not in path.read_text("utf-8")
    assert {p.name for p in home.iterdir()} <= {"google-client.json", "google-token.json"}


def test_a_browser_that_wont_open_leaves_the_printed_address_working(home, capsys):
    google = FakeGoogle(granted())

    def broken(address):
        threading.Timer(0.2, browser(PICKED), [address]).start()
        raise OSError("FAKE-DOC-0001")

    assert sign_in(DOCS, home, opener=google, browser=broken, timeout=10).picked
    assert "FAKE-DOC" not in capsys.readouterr().out


# #167, must-refuse 4: the local page does only its two things, once each


@pytest.fixture
def page():
    local = google_signin.LocalPage("FAKE-STATE")
    local.url = local.start(f"https://accounts.google.com/FAKE?file_ids={DOCS[0]}")
    local.path = urllib.parse.urlparse(local.url).path
    yield local
    local.close()


def ignored(page, response) -> None:
    assert response.status == 404 and response.getheader("Location") is None
    assert b"google" not in response.body.lower() and b"FAKE" not in response.body
    assert page.answer is None and not page.answered.is_set()


def test_must_refuse_167_4_the_page_listens_on_this_computer_only(page):
    assert page.server_address[0] == "127.0.0.1"
    assert len(page.path) > 40 and page.url.startswith("http://127.0.0.1:")


def test_must_refuse_167_4_the_address_redirects_once_and_leaks_nothing(page):
    first = ask(page.url, page.path)
    assert first.status == 302
    assert first.getheader("Location").startswith("https://accounts.google.com/")
    assert first.getheader("Cache-Control") == "no-store"
    assert first.getheader("Referrer-Policy") == "no-referrer"
    assert first.body == b""
    ignored(page, ask(page.url, page.path))


@pytest.mark.parametrize(
    "target",
    [
        "/",
        "/favicon.ico",
        "/wrong",
        "//x/",
        "/[",
        "/?code=X",
        "/?state=FAKE-OTHER&code=X",
        "/?state=FAKE-OTHER&error=access_denied",
        "/?state=&code=X",
        "/?state=%C3%A9&code=X",
        "/?state=FAKE-STATE&state=FAKE-OTHER&code=X",
        "/favicon.ico?state=FAKE-STATE&code=X",
    ],
)
def test_must_refuse_167_4_a_stray_request_neither_ends_the_sign_in_nor_shows_the_link(
    page, target, capfd
):
    ignored(page, ask(page.url, target))
    ignored(page, ask(page.url, target))
    # The sign-in still works after it.
    assert ask(page.url, page.path).status == 302
    assert ask(page.url, "/?state=FAKE-STATE&code=X").status == 200
    assert page.answered.wait(5) and page.answer["code"] == "X"
    assert capfd.readouterr() == ("", "")


def test_must_refuse_167_3_an_error_inside_the_page_prints_nothing(page, monkeypatch, capfd):
    def boom(self, *args):
        raise RuntimeError(f"{self.server.link} {self.path}")

    monkeypatch.setattr(google_signin.PageRequest, "reply", boom)
    with pytest.raises((http.client.HTTPException, OSError)):
        ask(page.url, "/favicon.ico")
    page.close()  # the request has ended
    assert capfd.readouterr() == ("", "")
    assert not page.answered.is_set()


def test_must_refuse_167_4_another_name_for_this_computer_is_ignored(page):
    ignored(page, ask(page.url, page.path, Host="example.org"))
    ignored(page, ask(page.url, "/?state=FAKE-STATE&code=X", Host="example.org"))
    assert ask(page.url, page.path).status == 302


def test_must_refuse_167_4_only_the_first_answer_counts(page):
    assert ask(page.url, "/?state=FAKE-STATE&code=FIRST").status == 200
    second = ask(page.url, "/?state=FAKE-STATE&code=SECOND")
    assert second.status == 404 and page.answer["code"] == "FIRST"


def test_the_answer_page_isnt_cached_and_sends_no_referrer(page):
    answer = ask(page.url, "/?state=FAKE-STATE&code=FAKE-CODE")
    assert answer.getheader("Cache-Control") == "no-store"
    assert answer.getheader("Referrer-Policy") == "no-referrer"
    assert b"FAKE" not in answer.body


def test_stray_requests_during_a_real_sign_in_dont_end_it(home):
    def stray(address, query):
        for target in ("/favicon.ico", "/", urllib.parse.urlparse(address).path):
            assert ask(address, target).status == 404
        assert ask(address, "/?state=FAKE-OTHER&code=WRONG").status == 404

    google = FakeGoogle(granted())
    sign_in(DOCS, home, opener=google, browser=browser(PICKED, stray), timeout=10)
    assert google.form()["code"] == "FAKE-CODE"


def test_a_wrong_state_waits_until_the_time_limit_and_asks_for_no_token(home):
    google = FakeGoogle(granted())
    wrong = browser({"state": "FAKE-OTHER", **PICKED})
    with pytest.raises(SignInError, match="timed out"):
        sign_in(DOCS, home, opener=google, browser=wrong, timeout=0.5)
    assert google.requests == [] and not (home / "google-token.json").exists()


def stuck(address: str) -> list[socket.socket]:
    """Connections that send nothing, half a request, and half its headers."""
    where = urllib.parse.urlparse(address)
    opened = []
    for sent in (b"", b"GET /?state", b"GET / HTTP/1.1\r\nHost: x"):
        connection = socket.create_connection((where.hostname, where.port), timeout=10)
        connection.sendall(sent)
        opened.append(connection)
    return opened


def local_threads() -> list[threading.Thread]:
    return [t for t in threading.enumerate() if "process_request" in t.name or "serve" in t.name]


def test_stuck_connections_dont_hold_up_the_sign_in(home):
    held = []
    google = FakeGoogle(granted())
    opened = browser(PICKED, lambda address, query: held.extend(stuck(address)))
    started = time.monotonic()
    assert sign_in(DOCS, home, opener=google, browser=opened, timeout=30).picked
    assert time.monotonic() - started < 8  # under one connection's own time limit
    assert local_threads() == []
    for connection in held:
        connection.close()


def test_stuck_connections_cant_outlast_the_time_limit(home):
    held, ports = [], []

    def hold(address):
        ports.append(urllib.parse.urlparse(address).port)
        held.extend(stuck(address))

    started = time.monotonic()
    with pytest.raises(SignInError, match="timed out"):
        sign_in(DOCS, home, browser=hold, timeout=1)
    assert time.monotonic() - started < 8
    assert local_threads() == []
    with pytest.raises(OSError):
        socket.create_connection(("127.0.0.1", ports[0]), timeout=2)
    for connection in held:
        connection.close()


def test_a_long_browser_start_counts_towards_the_time_limit(home):
    started = time.monotonic()
    with pytest.raises(SignInError, match="timed out"):
        sign_in(DOCS, home, browser=lambda a: time.sleep(1.5), timeout=1.5)
    assert time.monotonic() - started < 2.8
