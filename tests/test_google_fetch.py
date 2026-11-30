"""Fetching the listed Google Docs: what's asked for, what's saved, and what's refused. A fake
Google that answers every request and records it; no network. Every value is made up."""

import email.message
import http.client
import io
import json
import urllib.error
import urllib.parse
import urllib.request
import urllib.response
from datetime import UTC, datetime

import pytest

from diffdata import cli
from diffdata.collect import google_doc, google_fetch, google_signin
from diffdata.collect.google_doc import read_fetches
from diffdata.collect.google_fetch import A_FOLDER, NO_ACCESS, NOT_A_DOC, NOT_FOUND, FetchError
from diffdata.common.config import Config
from diffdata.common.documents import document_dir, documents_dir
from diffdata.discover import references

DOC = "FAKE-DOC-00000000000001"
OTHER = "FAKE-DOC-00000000000002"
UNLISTED = "FAKE-DOC-00000000000003"
TOKEN = "FAKE-ACCESS-TOKEN-0001"
TITLE = "Distinctive Made-Up Title"
TEXT = "Distinctive made-up text.\n"
NAME = "Alex Distinctive"
WHEN = datetime(2026, 10, 10, 9, 0, tzinfo=UTC)
LATER = datetime(2026, 10, 11, 9, 0, tzinfo=UTC)


def changelog(last: int = 2, skip: int | None = None) -> str:
    entries = []
    for rev in range(1, last + 1):
        if rev != skip:
            op = {"ty": "is", "ibi": rev, "s": TEXT[rev - 1]}
            entries.append([op, 1791500000000 + rev, "111", rev, "A", rev])
    return ")]}'\n" + json.dumps({"chunkedSnapshot": [], "changelog": entries})


def slice_of(text: str, query: dict) -> str:
    """The revisions a changelog request asks for, as Google answers it."""
    if not text.startswith(")]}'"):
        return text
    found = json.loads(text.removeprefix(")]}'\n"))
    wanted = range(int(query["start"]), int(query["end"]) + 1)
    found["changelog"] = [e for e in found["changelog"] if e[3] in wanted]
    return ")]}'\n" + json.dumps(found)


class FakeGoogle:
    """Answers like Drive and Docs from `docs`, by doc ID. Records every request. A doc's
    `fail` maps part of a URL to the HTTP status to answer it with."""

    def __init__(self, **docs):
        self.docs = docs
        self.requests = []
        self.fail: dict[str, list[int]] = {}

    def doc(self, doc_id: str = DOC, **changes) -> dict:
        return {
            "mimeType": google_fetch.GOOGLE_DOC,
            "modifiedTime": "2026-10-09T09:00:00.000Z",
            "comments": [
                {
                    "id": "c1",
                    "createdTime": "2026-10-09T09:00:00.000Z",
                    "author": {"displayName": NAME, "permissionId": "p1"},
                    "content": "A comment.",
                }
            ],
            "revisions": [{"id": "2", "modifiedTime": "2026-10-09T09:00:00.000Z"}],
            "changelog": changelog(),
            **changes,
        }

    def __call__(self, request, timeout=None):
        url = request.full_url
        self.requests.append(request)
        for part, statuses in self.fail.items():
            if part in url and statuses:
                status, body = statuses.pop(0), b"body"
                if isinstance(status, tuple):
                    status, body = status
                raise urllib.error.HTTPError(url, status, "no", {}, io.BytesIO(body))
        parts = urllib.parse.urlparse(url)
        query = dict(urllib.parse.parse_qsl(parts.query))
        doc_id = parts.path.split("/")[4 if "/drive/" in parts.path else 3]
        doc = self.docs.get(doc_id)
        if doc is None:
            raise urllib.error.HTTPError(url, 404, "no", {}, io.BytesIO(b"body"))
        if "/revisions/load" in parts.path:
            return io.BytesIO(slice_of(doc["changelog"], query).encode("utf-8"))
        if parts.path.endswith("/comments"):
            pages = doc.get("comment_pages")
            if pages:
                return io.BytesIO(json.dumps(pages[int(query.get("pageToken", 0))]).encode())
            return io.BytesIO(json.dumps({"comments": doc["comments"]}).encode())
        if parts.path.endswith("/revisions"):
            return io.BytesIO(json.dumps({"revisions": doc["revisions"]}).encode())
        if parts.path.endswith("/export"):
            return io.BytesIO(TEXT.encode("utf-8"))
        meta = {"id": doc_id, "name": TITLE, "createdTime": "2026-10-01T09:00:00.000Z"}
        return io.BytesIO(
            json.dumps(
                meta | {k: doc[k] for k in ("mimeType", "modifiedTime") if k in doc}
            ).encode()
        )

    def urls(self) -> list[str]:
        return [r.full_url for r in self.requests]


def config_for(tmp_path, *docs) -> Config:
    return Config(tmp_path, (), google_docs=docs, path=tmp_path / "config.toml")


def run(tmp_path, google, *docs, now=WHEN) -> str:
    config = config_for(tmp_path, *(docs or (DOC,)))
    return google_fetch.collect(config, opener=google, token=TOKEN, pause=lambda _: None, now=now)


def fetches(tmp_path, doc_id=DOC):
    found, _, _ = read_fetches(document_dir(tmp_path, "google-doc", doc_id))
    return found


def fake() -> FakeGoogle:
    google = FakeGoogle()
    google.docs[DOC] = google.doc()
    return google


def test_a_full_run_saves_the_raw_files_and_builds_the_doc(tmp_path):
    report = run(tmp_path, fake())
    (fetch,) = fetches(tmp_path)
    assert set(fetch.files) == {
        "metadata.json",
        "comments.json",
        "revisions.json",
        "export.txt",
        "changelog.json",
    }
    assert fetch.route == "google-login"
    # Saved as Google sent it, prefix and all.
    assert fetch.files["changelog.json"].read_text("utf-8").startswith(")]}'")
    assert (
        "1 doc(s) to fetch (1 listed, 0 approved at review): 1 with new history" in report
        and "Built 1 doc(s)" in report
    )
    folder = document_dir(tmp_path, "google-doc", DOC)
    assert (folder / "events.jsonl").is_file() and (folder / "comments.md").is_file()
    assert list((documents_dir(tmp_path) / "current").glob(f"*{DOC}.md"))


def test_an_unchanged_doc_gets_only_its_metadata_and_comments(tmp_path):
    google = fake()
    run(tmp_path, google)
    google.requests.clear()
    report = run(tmp_path, google, now=LATER)
    assert len(google.requests) == 2
    assert all("/revisions" not in u and "/export" not in u for u in google.urls())
    newest = fetches(tmp_path)[-1]
    assert set(newest.files) == {"metadata.json", "comments.json"}
    assert "1 unchanged" in report


def test_a_changed_doc_gets_its_history_again(tmp_path):
    google = fake()
    run(tmp_path, google)
    google.docs[DOC] |= {"modifiedTime": "2026-10-10T12:00:00.000Z", "changelog": changelog(3)}
    google.docs[DOC]["revisions"] = [{"id": "3", "modifiedTime": "2026-10-10T12:00:00.000Z"}]
    run(tmp_path, google, now=LATER)
    assert "changelog.json" in fetches(tmp_path)[-1].files


def test_a_list_drive_sends_in_pages_is_saved_a_page_a_file(tmp_path):
    google = fake()
    google.docs[DOC]["comment_pages"] = [
        {"comments": google.docs[DOC]["comments"], "nextPageToken": "1"},
        {"comments": []},
    ]
    run(tmp_path, google)
    assert {"comments.json", "comments-2.json"} <= set(fetches(tmp_path)[0].files)


def test_a_rate_limit_is_tried_again(tmp_path):
    google = fake()
    google.fail["/export"] = [429, 503]
    run(tmp_path, google)
    assert "export.txt" in fetches(tmp_path)[0].files


def test_a_rate_limit_drive_answers_as_403_isnt_no_access(tmp_path):
    google = fake()
    google.fail[f"files/{DOC}"] = [(403, b'{"error": {"reason": "userRateLimitExceeded"}}')]
    report = run(tmp_path, google)
    assert "changelog.json" in fetches(tmp_path)[0].files
    assert "1 with new history" in report


def test_a_rate_limit_that_never_lifts_fails_the_doc_and_isnt_no_access(tmp_path):
    google = fake()
    limited = (403, b'{"error": {"reason": "rateLimitExceeded"}}')
    google.fail[f"files/{DOC}"] = [limited] * google_fetch.ATTEMPTS
    report = run(tmp_path, google)
    assert "Entry 1: Google kept asking to wait." in report
    assert "0 couldn't be read" in report
    assert not (document_dir(tmp_path, "google-doc", DOC) / "raw").exists()


def test_a_connection_cut_while_reading_a_403_fails_that_doc_only(tmp_path):
    google = fake()
    google.docs[OTHER] = google.doc()

    class CutBody(io.BytesIO):
        def read(self, *args):
            raise http.client.IncompleteRead(b"partial")

    def cut(request, timeout=None):
        if request.full_url.split("?")[0].endswith(DOC):
            raise urllib.error.HTTPError(request.full_url, 403, "no", {}, CutBody())
        return google(request, timeout)

    report = google_fetch.collect(
        config_for(tmp_path, DOC, OTHER), opener=cut, token=TOKEN, pause=lambda _: None, now=WHEN
    )
    assert "Entry 1: Google kept asking to wait." in report
    assert fetches(tmp_path) == []
    assert "changelog.json" in fetches(tmp_path, OTHER)[0].files


def test_a_changelog_too_big_for_one_request_is_joined_from_chunks(tmp_path, monkeypatch):
    # The one changelog saved that Google didn't send whole, so it's checked by replaying it.
    monkeypatch.setattr(google_fetch, "CHUNK", 2)
    google = fake()
    google.docs[DOC] |= {"changelog": changelog(5), "revisions": [{"id": "5"}]}
    google.fail["start=1&end=5"] = [400]
    run(tmp_path, google)
    (fetch,) = fetches(tmp_path)
    joined = json.loads(fetch.files["changelog.json"].read_text("utf-8"))
    assert [entry[3] for entry in joined["changelog"]] == [1, 2, 3, 4, 5]
    counts = google_doc.build(tmp_path)
    assert counts["replay warnings"] == 0 and counts["failed"] == 0
    (clean,) = (documents_dir(tmp_path) / "current").glob(f"*{DOC}.md")
    assert TEXT[:5] in clean.read_text("utf-8")


def test_a_changelog_that_failed_is_tried_again_though_the_doc_hasnt_changed(tmp_path):
    google = fake()
    google.fail["/revisions/load"] = [403]
    report = run(tmp_path, google)
    assert "changelog.json" not in fetches(tmp_path)[0].files
    assert "no whole changelog, so it has no suggestions yet" in report
    report = run(tmp_path, google, now=LATER)
    assert "changelog.json" in fetches(tmp_path)[-1].files
    assert "1 with new history" in report


def test_a_changelog_that_keeps_failing_doesnt_grow_raw_until_the_doc_changes(tmp_path):
    google = fake()
    google.docs[DOC]["revisions"] = [
        {
            "id": "2",
            "exportLinks": {"text/plain": f"https://docs.google.com/document/d/{DOC}/export"},
        }
    ]
    google.fail["/revisions/load"] = [403] * 3
    run(tmp_path, google)
    first = fetches(tmp_path)[0]
    assert {"export.txt", "revisions.json", "revision-2.txt"} <= set(first.files)

    report = run(tmp_path, google, now=LATER)
    assert set(fetches(tmp_path)[-1].files) == {"metadata.json", "comments.json"}
    assert "no whole changelog, so it has no suggestions yet" in report

    google.docs[DOC]["modifiedTime"] = "2026-10-11T12:00:00.000Z"
    run(tmp_path, google, now=datetime(2026, 10, 12, 9, 0, tzinfo=UTC))
    assert "export.txt" in fetches(tmp_path)[-1].files
    assert "changelog.json" not in fetches(tmp_path)[-1].files


def test_a_full_disk_on_one_doc_leaves_the_next_doc_and_the_build_going(tmp_path, monkeypatch):
    google = fake()
    google.docs[OTHER] = google.doc()
    saving = google_fetch.save_fetch

    def full_disk(data, doc_id, *args):
        if doc_id == DOC:
            raise OSError(f"No space left, saving {data / doc_id}")
        return saving(data, doc_id, *args)

    monkeypatch.setattr(google_fetch, "save_fetch", full_disk)
    report = run(tmp_path, google, DOC, OTHER)
    assert "Entry 1: it couldn't be saved." in report and DOC not in report
    assert "changelog.json" in fetches(tmp_path, OTHER)[0].files
    assert "Built 1 doc(s)" in report


def test_a_connection_cut_mid_answer_fails_that_doc_only(tmp_path):
    google = fake()
    google.docs[OTHER] = google.doc()

    def cut(request, timeout=None):
        if f"{DOC}/export" in request.full_url:
            raise http.client.IncompleteRead(b"partial")
        return google(request, timeout)

    report = google_fetch.collect(
        config_for(tmp_path, DOC, OTHER), opener=cut, token=TOKEN, pause=lambda _: None, now=WHEN
    )
    assert "Entry 1: Couldn't reach Google (IncompleteRead)." in report
    assert "changelog.json" in fetches(tmp_path, OTHER)[0].files


def test_must_refuse_1_a_picked_doc_that_isnt_listed_gets_no_request(tmp_path):
    google = fake()
    google.docs[UNLISTED] = google.doc()  # picked: the token could reach it
    run(tmp_path, google, DOC)
    assert not any(UNLISTED in url for url in google.urls())
    assert not document_dir(tmp_path, "google-doc", UNLISTED).exists()


# Approved at review (#97): the approvals file sits next to config.toml, which config_for puts
# in tmp_path. Every row is made up, and none is ever written outside tmp_path.
CANVAS_KEY = "slack-file:F00000099"


def decide(tmp_path, *rows: tuple[str, str]) -> None:
    """Add made-up decisions to the approvals file, in order: the latest per key wins."""
    lines = [
        json.dumps({"key": key, "decision": decision, "at": "2026-10-10T09:00:00Z", "answer": "x"})
        for key, decision in rows
    ]
    with (tmp_path / "approvals.jsonl").open("a", encoding="utf-8") as f:
        f.write("".join(line + "\n" for line in lines))


def fetch_all(tmp_path, google, *listed) -> str:
    config = config_for(tmp_path, *listed)
    return google_fetch.collect(config, opener=google, token=TOKEN, pause=lambda _: None, now=WHEN)


def test_a_doc_approved_at_review_is_fetched_without_being_listed(tmp_path):
    google = fake()
    decide(tmp_path, (f"google:{DOC}", "approved"))
    report = fetch_all(tmp_path, google)
    (fetch,) = fetches(tmp_path)
    assert "metadata.json" in fetch.files
    assert "1 doc(s) to fetch (0 listed, 1 approved at review): 1 with new history" in report
    assert DOC not in report and TITLE not in report


@pytest.mark.parametrize("decision", ["skipped", "withdrawn"])
def test_must_refuse_1_a_picked_doc_skipped_or_withdrawn_at_review_gets_no_request(
    tmp_path, decision
):
    google = fake()
    google.docs[UNLISTED] = google.doc()  # picked: the token could reach it
    decide(tmp_path, (f"google:{UNLISTED}", "approved"), (f"google:{UNLISTED}", decision))
    fetch_all(tmp_path, google, DOC)
    assert not any(UNLISTED in url for url in google.urls())
    assert not document_dir(tmp_path, "google-doc", UNLISTED).exists()


def test_a_doc_both_listed_and_approved_is_fetched_once_as_its_entry(tmp_path):
    google = fake()
    decide(tmp_path, (f"google:{DOC}", "approved"))
    report = fetch_all(tmp_path, google, DOC)
    metadata = [u for u in google.urls() if u.split("?")[0].endswith(f"/files/{DOC}")]
    assert len(metadata) == 1
    assert "1 doc(s) to fetch (1 listed, 0 approved at review)" in report


def test_an_approved_doc_is_named_by_its_letter_in_withdraw(tmp_path):
    # withdraw lists every approved key in order: google:DOC (a), google:OTHER (b), then the
    # canvas (c). DOC is listed, so OTHER is the only approved item fetched, as item b.
    google = fake()  # OTHER isn't in it, so it answers 404, as for a doc not picked at sign-in
    decide(tmp_path, (f"google:{DOC}", "approved"), (f"google:{OTHER}", "approved"))
    decide(tmp_path, (CANVAS_KEY, "approved"))
    report = fetch_all(tmp_path, google, DOC)
    assert (
        "Approved item b: not found. If it's a Google Doc and yours to share, pick it at "
        "sign-in. Other Google files aren't fetched." in report
    )
    assert OTHER not in report
    # Its reason is saved, so the reference log can mark it unreachable (#97).
    assert google_fetch.last_reason(document_dir(tmp_path, "google-doc", OTHER)) == NOT_FOUND
    # A canvas isn't a Google file: it's neither counted nor asked for.
    assert "1 doc(s) to fetch" not in report and "(1 listed, 1 approved at review)" in report
    assert "Approved item c" not in report
    assert not any("F00000099" in url for url in google.urls())


def test_with_the_approvals_file_unreadable_only_listed_docs_are_fetched(tmp_path):
    google = fake()
    google.docs[OTHER] = google.doc()
    (tmp_path / "approvals.jsonl").write_text("not JSON\n", encoding="utf-8")
    report = fetch_all(tmp_path, google, DOC)
    assert not any(OTHER in url for url in google.urls())
    assert "Couldn't read the approvals file next to config.toml" in report
    assert "1 doc(s) to fetch (1 listed, 0 approved at review)" in report


def test_must_refuse_3_every_request_is_a_get_to_google(tmp_path):
    google = fake()
    google.docs[OTHER] = google.doc()
    run(tmp_path, google, DOC, OTHER)
    assert {r.get_method() for r in google.requests} == {"GET"}
    assert {r.host for r in google.requests} == google_fetch.HOSTS
    assert all(r.data is None for r in google.requests)


def test_must_refuse_4_a_data_folder_in_a_repo_stops_before_signing_in_or_fetching(
    tmp_path, monkeypatch, capsys, no_real_config
):
    (tmp_path / ".git").mkdir()
    no_real_config.parent.mkdir(parents=True, exist_ok=True)
    no_real_config.write_text(f'[local]\ndata_dir = "{tmp_path.as_posix()}/data"\n', "utf-8")

    def never(*args, **kwargs):
        raise AssertionError("it went ahead")

    monkeypatch.setattr(google_signin, "sign_in", never)
    monkeypatch.setattr(google_fetch, "collect", never)
    assert cli.main(["collect", "google-docs", "sign-in"]) == 1
    assert cli.main(["collect", "google-docs"]) == 1
    assert "inside the git repository" in capsys.readouterr().err


def test_must_refuse_6_a_changelog_that_fails_halfway_leaves_no_changelog(tmp_path, monkeypatch):
    # One request fails, so it's asked for in chunks, and the second chunk fails too.
    monkeypatch.setattr(google_fetch, "CHUNK", 1)
    google = fake()
    link = f"https://docs.google.com/feeds/download/documents/export/Export?id={DOC}"
    google.docs[DOC]["revisions"] = [
        {"id": "2", "exportLinks": {"text/plain": link}, "modifiedTime": "2026-10-09T09:00:00Z"}
    ]
    google.fail["start=1&end=2"] = [400]
    google.fail["start=2&end=2"] = [400]
    original = FakeGoogle.__call__

    def with_export(self, request, timeout=None):
        if "/feeds/download/" in request.full_url:
            self.requests.append(request)
            return io.BytesIO(b"A revision's text.\n")
        return original(self, request, timeout)

    monkeypatch.setattr(FakeGoogle, "__call__", with_export)
    run(tmp_path, google)
    (fetch,) = fetches(tmp_path)
    assert "changelog.json" not in fetch.files
    assert fetch.files["revision-2.txt"].read_text("utf-8") == "A revision's text.\n"


@pytest.mark.parametrize(
    "partial",
    [changelog(3, skip=2), changelog(1), ")]}'\n" + json.dumps({"changelog": []}), "not json"],
    ids=["a gap", "cut short", "empty", "not JSON"],
)
def test_must_refuse_6_a_changelog_with_revisions_missing_isnt_saved(tmp_path, partial):
    google = fake()
    google.docs[DOC]["changelog"] = partial
    google.docs[DOC]["revisions"] = [{"id": "3"}]
    run(tmp_path, google)
    assert "changelog.json" not in fetches(tmp_path)[0].files


@pytest.mark.parametrize(
    "revisions", [[], [{"id": "FAKE-REV"}]], ids=["no revisions", "no numbered revision"]
)
def test_must_refuse_6_without_the_newest_revisions_number_no_changelog_is_asked_for(
    tmp_path, revisions
):
    google = fake()
    google.docs[DOC]["changelog"] = changelog(1)  # would pass as whole if end=1 were guessed
    google.docs[DOC]["revisions"] = revisions
    report = run(tmp_path, google)
    assert not any("/revisions/load" in url for url in google.urls())
    (fetch,) = fetches(tmp_path)
    assert "changelog.json" not in fetch.files and "export.txt" in fetch.files
    assert "1 without a whole changelog" in report


def test_must_refuse_7_output_never_shows_a_doc_even_when_one_fails(tmp_path, capsys):
    google = fake()
    google.docs[OTHER] = google.doc()
    google.fail[f"{OTHER}/comments"] = [400]
    report = run(tmp_path, google, DOC, OTHER, UNLISTED)
    printed = capsys.readouterr()
    shown = report + printed.out + printed.err
    for value in (DOC, OTHER, UNLISTED, TITLE, TEXT.strip(), NAME, "docs.google.com", "body"):
        assert value not in shown
    assert "Entry 2:" in report and "Entry 3:" in report


@pytest.mark.parametrize("status, reason", [(403, NO_ACCESS), (404, NOT_FOUND)])
def test_must_refuse_8_a_doc_the_login_cant_open_is_recorded_and_the_run_carries_on(
    tmp_path, status, reason
):
    google = fake()
    google.docs[OTHER] = google.doc()
    google.fail[f"files/{DOC}"] = [status]
    report = run(tmp_path, google, DOC, OTHER)
    (fetch,) = fetches(tmp_path)
    assert set(fetch.files) == {"access.json"}
    assert json.loads(fetch.files["access.json"].read_text("utf-8")) == {"reason": reason}
    assert "changelog.json" in fetches(tmp_path, OTHER)[0].files
    assert f"Entry 1: {reason}. If it's yours to share, pick it at sign-in." in report
    # Only an approved item can be a Sheet or Slides file, so a listed doc isn't told that.
    assert "Other Google files" not in report


def test_a_listed_doc_that_wasnt_picked_is_recorded_once(tmp_path):
    # Google says 404 for a doc the sign-in can't reach. It's asked again on every run, but a
    # new fetch is saved only when the reason changes.
    google = FakeGoogle()
    run(tmp_path, google, DOC)
    run(tmp_path, google, DOC, now=LATER)
    assert len(fetches(tmp_path)) == 1


def test_must_refuse_9_only_the_listed_ids_are_ever_asked_for(tmp_path):
    google = fake()
    run(tmp_path, google)
    for url in google.urls():
        path = urllib.parse.urlparse(url).path
        assert path.startswith((f"/drive/v3/files/{DOC}", f"/document/d/{DOC}/"))


def test_must_refuse_10_the_token_never_shows_even_in_a_failing_run(tmp_path, capsys):
    google = fake()
    google.fail["/comments"] = [400]
    report = run(tmp_path, google)
    printed = capsys.readouterr()
    assert TOKEN not in report + printed.out + printed.err


def test_must_refuse_10_a_link_to_another_host_is_refused_before_its_sent(tmp_path):
    google = fake()
    link = "https://example.org/export"
    google.docs[DOC]["revisions"] = [{"id": "2", "exportLinks": {"text/plain": link}}]
    google.docs[DOC]["changelog"] = "not json"
    report = run(tmp_path, google)
    assert not any("example.org" in url for url in google.urls())
    # That revision's text is left out. What was fetched is still saved, and the run says so.
    (fetch,) = fetches(tmp_path)
    assert "export.txt" in fetch.files and "revision-2.txt" not in fetch.files
    assert "no whole changelog" in report


@pytest.mark.parametrize(
    "url",
    [
        "https://example.org/x",
        "http://www.googleapis.com/x",
        "https://www.googleapis.com.example.org/x",
        "https://evil@example.org/x",
        "http://doc-00.googleusercontent.com/x",
        "https://googleusercontent.com.example.org/x",
    ],
)
def test_must_refuse_10_a_redirect_to_another_host_is_refused(url):
    handler = google_fetch.SameHostRedirects()
    request = urllib.request.Request("https://www.googleapis.com/drive/v3/files/x")
    with pytest.raises(FetchError, match="somewhere other than Google"):
        handler.redirect_request(request, None, 302, "Found", {}, url)


def test_a_revision_exports_signed_link_is_followed_without_the_token():
    handler = google_fetch.SameHostRedirects()
    headers = {"Authorization": f"Bearer {TOKEN}"}
    request = urllib.request.Request("https://docs.google.com/feeds/x", headers=headers)
    url = "https://doc-00-0a-docstext.googleusercontent.com/export/y?sig=FAKE"
    followed = handler.redirect_request(request, None, 307, "Found", {}, url)
    assert followed.full_url == url
    assert not followed.has_header("Authorization")


def test_a_redirect_within_google_keeps_going():
    handler = google_fetch.SameHostRedirects()
    request = urllib.request.Request("https://www.googleapis.com/drive/v3/files/x")
    url = "https://docs.google.com/y"
    assert handler.redirect_request(request, None, 302, "Found", {}, url).full_url == url


START = "https://www.googleapis.com/drive/v3/files/x"
SIGNED = "https://doc-00-0a-docstext.googleusercontent.com/export/y?sig=FAKE"


def through_the_real_opener(monkeypatch, hops: dict[str, str | None]) -> list[tuple]:
    """Swap only the network out of the real OPENER: each URL in `hops` answers with a 302 to
    the next, or 200 for None. Everything else, the redirect handler included, is the real
    one. Returns each request that reached the network: its URL and Authorization header."""
    sent = []

    class Network(urllib.request.BaseHandler):
        def https_open(self, request):
            return network(request)

    def network(request):
        url = request.full_url
        sent.append((url, request.get_header("Authorization")))
        headers = email.message.Message()
        if hops[url] is not None:
            headers["Location"] = hops[url]
        code = 200 if hops[url] is None else 302
        response = urllib.response.addinfourl(io.BytesIO(b"FAKE-BODY"), headers, url, code)
        response.msg = "OK" if code == 200 else "Found"
        return response

    # Fails, as it should, if OPENER isn't an opener built here, such as plain urlopen.
    director = google_fetch.OPENER.__self__
    monkeypatch.setitem(director.handle_open, "https", [Network()])
    return sent


def test_must_refuse_10_the_real_opener_drops_the_token_on_the_signed_hop(monkeypatch):
    hops = {START: "https://docs.google.com/a", "https://docs.google.com/a": SIGNED, SIGNED: None}
    sent = through_the_real_opener(monkeypatch, hops)
    assert google_fetch.Google(TOKEN).get(START) == "FAKE-BODY"
    bearer = f"Bearer {TOKEN}"
    assert sent == [(START, bearer), ("https://docs.google.com/a", bearer), (SIGNED, None)]


@pytest.mark.parametrize(
    "hops",
    [
        {START: "https://docs.google.com/a", "https://docs.google.com/a": "https://example.org/b"},
        {START: SIGNED, SIGNED: "https://example.org/b"},
        {
            START: "https://docs.google.com/a",
            "https://docs.google.com/a": SIGNED,
            SIGNED: "https://www.googleapis.com.example.org/b",
        },
    ],
    ids=["after-two-google-hops", "after-the-signed-hop", "look-alike-after-three-hops"],
)
def test_must_refuse_10_the_real_opener_refuses_a_chain_that_ends_outside_google(monkeypatch, hops):
    sent = through_the_real_opener(monkeypatch, hops)
    with pytest.raises(FetchError, match="somewhere other than Google"):
        google_fetch.Google(TOKEN).get(START)
    assert [url for url, _ in sent] == list(hops)  # the last hop is never sent
    assert all(token is None for url, token in sent if url == SIGNED)


@pytest.mark.parametrize(
    "mime_type, reason",
    [
        (google_fetch.FOLDER, A_FOLDER),
        ("application/vnd.openxmlformats-officedocument.wordprocessingml.document", NOT_A_DOC),
        ("application/vnd.google-apps.spreadsheet", NOT_A_DOC),
    ],
)
def test_must_refuse_11_a_folder_or_other_file_gets_its_metadata_read_and_nothing_else(
    tmp_path, mime_type, reason
):
    google = fake()
    google.docs[DOC]["mimeType"] = mime_type
    report = run(tmp_path, google)
    (request,) = google.requests
    assert urllib.parse.urlparse(request.full_url).path == f"/drive/v3/files/{DOC}"
    (fetch,) = fetches(tmp_path)
    assert json.loads(fetch.files["access.json"].read_text("utf-8")) == {"reason": reason}
    assert "couldn't be read" in report and TITLE not in report


def test_a_sign_in_google_no_longer_accepts_stops_the_run(tmp_path):
    google = fake()
    google.fail[f"files/{DOC}"] = [401]
    with pytest.raises(google_signin.SignInError, match="sign-in"):
        run(tmp_path, google)
    assert fetches(tmp_path) == []


def test_a_failure_partway_saves_nothing_for_that_doc(tmp_path):
    google = fake()
    google.fail["/export"] = [500] * google_fetch.ATTEMPTS
    report = run(tmp_path, google)
    assert fetches(tmp_path) == []
    assert "Entry 1: Google answered HTTP 500. Nothing was saved for it." in report


def test_a_doc_too_big_to_export_still_gets_its_comments_and_changelog(tmp_path):
    google = fake()
    google.fail["/export"] = [(403, b'{"reason": "exportSizeLimitExceeded"}')]
    report = run(tmp_path, google)
    (fetch,) = fetches(tmp_path)
    assert {"metadata.json", "comments.json", "changelog.json"} <= set(fetch.files)
    assert "export.txt" not in fetch.files
    assert "1 with new history" in report
    assert "Entry 1: its text export couldn't be fetched, so the rest was saved" in report


def test_comments_google_refuses_dont_stop_the_rest_being_saved(tmp_path):
    google = fake()
    google.fail["/comments"] = [403]
    report = run(tmp_path, google)
    (fetch,) = fetches(tmp_path)
    assert "comments.json" not in fetch.files and "changelog.json" in fetch.files
    assert "Entry 1: its comments couldn't be fetched" in report


def test_a_view_only_doc_whose_revision_list_is_refused_still_gets_its_text(tmp_path):
    # Google gives the revision list to editors only, so a doc the producer can only view or
    # comment on answers 403 there. "/revisions?" is the list, not the changelog's
    # "/revisions/load?".
    google = fake()
    google.fail["/revisions?"] = [403]
    report = run(tmp_path, google)
    (fetch,) = fetches(tmp_path)
    assert {"metadata.json", "comments.json", "export.txt"} <= set(fetch.files)
    assert "revisions.json" not in fetch.files and "changelog.json" not in fetch.files
    # With no newest revision number, no changelog is asked for (must-refuse 6).
    assert not any("/revisions/load" in url for url in google.urls())
    assert "1 without a whole changelog" in report
    assert "Entry 1: its revision list couldn't be fetched, so the rest was saved" in report


def drive_refuses_the_sign_in_check(monkeypatch):
    """Make Drive answer 401 to check_sign_in's request, as it does for a sign-in that ran out."""
    original = FakeGoogle.__call__

    def refuse(self, request, timeout=None):
        if request.full_url.endswith(f"files/{DOC}?fields=id"):
            self.requests.append(request)
            raise urllib.error.HTTPError(request.full_url, 401, "no", {}, io.BytesIO(b"body"))
        return original(self, request, timeout)

    monkeypatch.setattr(FakeGoogle, "__call__", refuse)


# A changelog asked for whole fails for good, so it's asked for in chunks, and then the first
# chunk answers 401.
WHOLE_THEN_CHUNK = [500] * google_fetch.ATTEMPTS + [401]


@pytest.mark.parametrize("fails", [[401], WHOLE_THEN_CHUNK], ids=["whole", "chunk"])
def test_a_sign_in_that_runs_out_during_the_changelog_stops_the_run(tmp_path, monkeypatch, fails):
    google = fake()
    google.fail["/revisions/load"] = list(fails)
    drive_refuses_the_sign_in_check(monkeypatch)
    with pytest.raises(google_signin.SignInError, match="sign-in"):
        run(tmp_path, google)
    assert fetches(tmp_path) == []


@pytest.mark.parametrize("fails", [[401], WHOLE_THEN_CHUNK], ids=["whole", "chunk"])
def test_a_changelog_that_refuses_the_token_while_drive_takes_it_isnt_a_sign_in_problem(
    tmp_path, fails
):
    google = fake()
    google.fail["/revisions/load"] = list(fails)
    report = run(tmp_path, google)
    assert "1 without a whole changelog" in report
    assert any(url.endswith(f"files/{DOC}?fields=id") for url in google.urls())


def test_the_sign_in_is_read_again_for_each_doc_so_a_long_run_gets_a_fresh_token(
    tmp_path, monkeypatch
):
    tokens = iter(["FAKE-ACCESS-TOKEN-0001", "FAKE-ACCESS-TOKEN-0002"])
    monkeypatch.setattr(google_signin, "access_token", lambda: next(tokens))
    google = fake()
    google.docs[OTHER] = google.doc(OTHER)
    config = config_for(tmp_path, DOC, OTHER)
    google_fetch.collect(config, opener=google, pause=lambda _: None, now=WHEN)
    used = {
        r.full_url.split("?")[0].rsplit("/", 1)[-1]: r.get_header("Authorization")
        for r in google.requests
        if "/drive/v3/files/" in r.full_url and r.full_url.count("/") == 6
    }
    assert used == {DOC: "Bearer FAKE-ACCESS-TOKEN-0001", OTHER: "Bearer FAKE-ACCESS-TOKEN-0002"}


@pytest.mark.parametrize(
    "revisions", [{"id": "2"}, ["not a revision"]], ids=["not a list", "not an object"]
)
def test_an_answer_in_an_unexpected_shape_fails_that_doc_only(tmp_path, revisions):
    google = fake()
    google.docs[OTHER] = google.doc(OTHER)
    google.docs[DOC]["revisions"] = revisions
    report = run(tmp_path, google, DOC, OTHER)
    assert "Entry 1: Google's answer wasn't in the shape expected." in report
    assert fetches(tmp_path) == [] and len(fetches(tmp_path, OTHER)) == 1
    assert "Built 1 doc(s)" in report


def test_with_nothing_listed_nothing_is_fetched_or_signed_in(tmp_path, monkeypatch):
    def never():
        raise AssertionError("it asked for the sign-in")

    monkeypatch.setattr(google_signin, "access_token", never)
    report = google_fetch.collect(config_for(tmp_path), opener=FakeGoogle())
    assert "nothing was fetched" in report


def test_the_build_step_rebuilds_without_fetching(tmp_path, monkeypatch, no_real_config, capsys):
    run(tmp_path, fake())
    no_real_config.parent.mkdir(parents=True, exist_ok=True)
    no_real_config.write_text(f'[local]\ndata_dir = "{tmp_path.as_posix()}"\n', "utf-8")
    monkeypatch.setattr(google_fetch, "OPENER", None)
    assert cli.main(["collect", "google-docs", "build"]) == 0
    assert "Built 1 doc(s)" in capsys.readouterr().out


def test_a_saved_fetch_reads_back_in_the_reader(tmp_path):
    # What the fetcher saves is what the reader takes: one version, the comment, no failures.
    run(tmp_path, fake())
    counts = google_doc.build(tmp_path)
    assert counts["docs"] == 1 and counts["failed"] == 0 and counts["replay warnings"] == 0


# #167: one filtered sign-in, with a result for each doc


def log_types(tmp_path, **types) -> None:
    """A made-up reference log, giving each file ID a type."""
    place = dict.fromkeys(references.PLACE_FIELDS) | {
        "place": "message:C00000001:1.0",
        "at": "2026-10-01T09:00:00Z",
        "via": ["link"],
        "latest": True,
    }
    rows = [
        dict.fromkeys(references.SOURCE_FIELDS)
        | {"key": f"google:{doc}", "type": kind, "places": [place]}
        for doc, kind in types.items()
    ]
    path = references.log_dir(tmp_path) / "references.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


SHEET, SLIDES = "FAKE-SHEET-0000000000001", "FAKE-SLIDES-000000000001"


@pytest.mark.parametrize(
    "doc, kind", [(SHEET, "google-sheet"), (SLIDES, "google-slides")], ids=["Sheet", "Slides"]
)
def test_a_known_sheet_or_slides_file_is_left_out_and_said(tmp_path, doc, kind):
    google = fake()
    decide(tmp_path, (f"google:{DOC}", "approved"), (f"google:{doc}", "approved"))
    log_types(tmp_path, **{DOC: "google-doc", doc: kind})
    wanted = google_fetch.to_fetch(config_for(tmp_path))
    assert [d for d, _ in wanted.docs] == [DOC] and wanted.not_docs == {doc}
    report = fetch_all(tmp_path, google)
    assert not any(doc in url for url in google.urls())
    assert "1 file(s) left out: not a Google Doc" in report and doc not in report


def test_a_file_of_unknown_type_is_still_fetched(tmp_path):
    decide(tmp_path, (f"google:{DOC}", "approved"), (f"google:{OTHER}", "approved"))
    log_types(tmp_path, **{DOC: "google-file"})  # OTHER isn't in the log at all
    wanted = google_fetch.to_fetch(config_for(tmp_path))
    assert {d for d, _ in wanted.docs} == {DOC, OTHER} and not wanted.not_docs


def test_a_log_that_cant_be_read_leaves_nothing_out(tmp_path):
    decide(tmp_path, (f"google:{SHEET}", "approved"))
    log_types(tmp_path, **{SHEET: "google-sheet"})
    path = references.log_dir(tmp_path) / "references.jsonl"
    path.write_text(path.read_text("utf-8") + "not JSON\n", encoding="utf-8")
    wanted = google_fetch.to_fetch(config_for(tmp_path))
    assert [d for d, _ in wanted.docs] == [SHEET] and not wanted.not_docs


@pytest.mark.parametrize("approved", [True, False], ids=["listed and approved", "listed"])
@pytest.mark.parametrize("readable", [True, False], ids=["approvals read", "unreadable"])
def test_a_known_sheet_is_left_out_once_even_if_its_listed(tmp_path, approved, readable):
    if approved:
        decide(tmp_path, (f"google:{SHEET}", "approved"))
    if not readable:
        (tmp_path / "approvals.jsonl").write_text("not JSON\n", encoding="utf-8")
    log_types(tmp_path, **{SHEET: "google-sheet"})
    config = config_for(tmp_path, SHEET, DOC)  # DOC isn't in the log: listed, so it stays
    wanted = google_fetch.to_fetch(config)
    assert wanted.docs == [(DOC, "Entry 2")] and wanted.not_docs == {SHEET}
    google = fake()
    report = fetch_all(tmp_path, google, SHEET, DOC)
    assert "1 file(s) left out: not a Google Doc" in report
    assert not any(SHEET in url for url in google.urls())


def test_a_left_out_file_keeps_its_letter_in_withdraw(tmp_path):
    later = "FAKE-T-00000000000000001"
    decide(tmp_path, (f"google:{SHEET}", "approved"), (f"google:{later}", "approved"))
    log_types(tmp_path, **{SHEET: "google-sheet"})
    assert google_fetch.to_fetch(config_for(tmp_path)).docs == [(later, "Approved item b")]


def many(count: int) -> list[tuple[str, str]]:
    return [(f"FAKE-DOC-{n:020}", f"Entry {n}") for n in range(1, count + 1)]


def save_read(tmp_path, doc: str, day: int, **files) -> None:
    at = f"2026-10-{day:02}T09:00:00Z"
    files = files or {"export.txt": TEXT}
    files = {name.replace("_json", ".json"): text for name, text in files.items()}
    google_doc.save_fetch(tmp_path, doc, f"202610{day:02}T090000Z", at, "google-login", files)


def test_exactly_100_docs_are_all_chosen_as_listed(tmp_path):
    docs = many(100)
    save_read(tmp_path, docs[0][0], 1)
    assert google_fetch.first_docs(tmp_path, docs) == docs


def test_with_101_docs_the_never_read_come_first_then_the_ones_read_longest_ago(tmp_path):
    docs = many(101)
    assert google_fetch.first_docs(tmp_path, docs) == docs[:100]  # none read yet
    save_read(tmp_path, docs[0][0], 1)
    assert google_fetch.first_docs(tmp_path, docs) == docs[1:]
    save_read(tmp_path, docs[1][0], 2)
    chosen = google_fetch.first_docs(tmp_path, docs)
    assert chosen == [*docs[2:], docs[0]]  # docs[1] was read more recently
    # A fetch that only says why a doc couldn't be read doesn't count as reading it.
    save_read(tmp_path, docs[2][0], 3, access_json='{"reason": "not found"}')
    assert google_fetch.first_docs(tmp_path, docs) == chosen


def saved_at(modified: str) -> str:
    return json.dumps({"modifiedTime": f"2026-10-{modified}T00:00:00Z"})


def test_past_100_docs_a_fetch_with_no_text_doesnt_count_as_read(tmp_path):
    docs = many(101)
    last = docs[-1][0]
    save_read(tmp_path, last, 1, metadata_json=saved_at("01"), comments_json="[]")
    assert google_fetch.last_read(tmp_path, last) is None
    assert google_fetch.ever_fetched(tmp_path, last)  # but it isn't "never fetched"
    save_read(tmp_path, docs[0][0], 2)  # its text was read, so it waits instead
    assert google_fetch.first_docs(tmp_path, docs) == docs[1:]


@pytest.mark.parametrize("text", ["export_txt", "revision-2_txt", "changelog_json"])
def test_a_fetch_that_finds_the_doc_unchanged_counts_as_a_read(tmp_path, text):
    doc = many(1)[0][0]
    files = {text.replace("_txt", ".txt"): "{}", "metadata_json": saved_at("01")}
    # The newest listed revision is the current one, so its text or changelog is current.
    files["revisions_json"] = json.dumps([{"id": "2", "modifiedTime": "2026-10-01T00:00:00Z"}])
    save_read(tmp_path, doc, 1, **files)
    save_read(tmp_path, doc, 2, metadata_json=saved_at("01"))  # unchanged
    save_read(tmp_path, doc, 3, metadata_json=saved_at("03"))  # changed, and no text
    save_read(tmp_path, doc, 4, access_json='{"reason": "not found"}')
    assert google_fetch.last_read(tmp_path, doc) == datetime(2026, 10, 2, 9, tzinfo=UTC)


def test_never_fetched_means_only_reasons_were_saved(tmp_path):
    doc = many(1)[0][0]
    assert not google_fetch.ever_fetched(tmp_path, doc)
    save_read(tmp_path, doc, 1, access_json='{"reason": "not found"}')
    assert not google_fetch.ever_fetched(tmp_path, doc)


def test_the_hand_run_fetch_keeps_to_100_and_says_what_is_left(tmp_path):
    google = FakeGoogle()
    docs = [doc for doc, _ in many(101)]
    report = run(tmp_path, google, *docs)
    assert len(google.requests) == 100 and not any(docs[-1] in url for url in google.urls())
    assert "100 doc(s) to fetch" in report
    assert "1 doc(s) left for a later run: 100 at most" in report
    google.requests.clear()
    report = run(tmp_path, google, *docs[:100], now=LATER)
    assert len(google.requests) == 100 and "left for a later run" not in report


def test_only_the_docs_asked_for_that_are_still_approved_are_fetched(tmp_path):
    # Must-refuse 2: an ID from anywhere else, such as Google's answer, gets no request.
    google = fake()
    google.docs[OTHER] = google.docs[UNLISTED] = google.doc()
    config, outcomes = config_for(tmp_path, DOC, OTHER), {}

    def collect(only):
        return google_fetch.collect(
            config, google, TOKEN, lambda _: None, WHEN, only=only, outcomes=outcomes
        )

    collect([DOC, UNLISTED])
    assert outcomes == {DOC: google_fetch.NEW}
    assert all(DOC in url for url in google.urls())
    google.requests.clear()
    assert "None of these docs" in collect([UNLISTED]) and google.requests == []


@pytest.mark.parametrize(
    "outcome, picked, result",
    [
        (google_fetch.NEW, False, "read"),  # an earlier pick can still count
        (google_fetch.UNCHANGED, None, "read"),
        (google_fetch.NO_CHANGELOG, True, "read"),
        (NOT_FOUND, False, "not picked at sign-in"),
        (NOT_FOUND, True, "picked, but Google said not found"),
        (NOT_FOUND, None, google_fetch.MAYBE_NOT_PICKED),
        (NO_ACCESS, False, "not picked at sign-in"),
        (NO_ACCESS, True, "no permission"),
        (NO_ACCESS, None, "no permission"),
        (NOT_A_DOC, True, "not a Google Doc"),
        (A_FOLDER, None, "not a Google Doc"),
        (google_fetch.FAILED, False, "failed for another reason"),
        (google_fetch.NO_TEXT, True, "failed for another reason"),
    ],
)
def test_each_result_says_only_what_is_known(outcome, picked, result):
    assert google_fetch.result_of(outcome, picked) == result


def test_after_a_sign_in_the_report_says_if_a_doc_was_picked(tmp_path):
    report = google_fetch.collect(
        config_for(tmp_path, DOC, OTHER),
        FakeGoogle(),
        TOKEN,
        now=WHEN,
        picked=lambda doc: doc == DOC,
    )
    assert "Entry 1: picked, but Google said not found." in report
    assert "Entry 2: not picked at sign-in." in report
    assert "pick it at sign-in" not in report


def test_must_refuse_167_6_a_fetch_with_no_text_doesnt_count_as_read(tmp_path):
    google = fake()
    google.fail |= {"/export": [403], "/revisions?": [403]}
    outcomes = {}
    report = google_fetch.collect(
        config_for(tmp_path, DOC), google, TOKEN, now=WHEN, outcomes=outcomes
    )
    assert outcomes == {DOC: google_fetch.NO_TEXT}
    assert "1 failed" in report and "0 without a whole changelog" in report
    assert "so it doesn't count as read" in report


def test_what_was_read_before_the_sign_in_stopped_working_is_kept_and_built(tmp_path):
    google = fake()
    google.fail[f"files/{OTHER}"] = [401]
    outcomes = {}
    with pytest.raises(google_signin.SignInError):
        google_fetch.collect(
            config_for(tmp_path, DOC, OTHER), google, TOKEN, now=WHEN, outcomes=outcomes
        )
    assert outcomes == {DOC: google_fetch.NEW}
    assert list((documents_dir(tmp_path) / "current").glob(f"*{DOC}.md"))


# #167, must-refuse 6: only the current text, got or confirmed by this fetch, is a read.

CURRENT, OLDER = "2026-10-09T09:00:00.000Z", "2026-10-01T09:00:00.000Z"


def part_of_doc(export: bool, whole_changelog: bool, revisions: dict[str, str]) -> FakeGoogle:
    """A doc last modified at CURRENT. `revisions`: the IDs Drive lists, each with its time.
    Each revision's text can be had."""
    google = FakeGoogle()
    rows = [
        {
            "id": number,
            "modifiedTime": at,
            "exportLinks": {"text/plain": f"https://docs.google.com/document/d/{DOC}/export"},
        }
        for number, at in revisions.items()
    ]
    google.docs[DOC] = google.doc(revisions=rows)
    if not export:
        google.fail["/export?"] = [403] * 9
    if not whole_changelog:
        google.fail["/revisions/load"] = [403] * 9
    return google


def fetch_outcome(tmp_path, google, now=WHEN) -> str:
    outcomes = {}
    google_fetch.collect(
        config_for(tmp_path, DOC), google, TOKEN, lambda _: None, now, outcomes=outcomes
    )
    return outcomes[DOC]


@pytest.mark.parametrize(
    "export, changelog_whole, revisions, read",
    [
        (True, True, {"2": CURRENT}, True),
        (True, False, {"2": OLDER}, True),  # the export is the current text
        (True, False, {}, True),
        (False, True, {"2": CURRENT}, True),  # whole, up to the current revision
        (False, True, {"1": OLDER, "2": OLDER}, False),  # whole, but the list is behind
        (False, True, {"2": None}, False),  # nothing says the newest listed is current
        (False, False, {"1": OLDER, "2": CURRENT}, True),  # the current revision's text
        (False, False, {"1": OLDER}, False),  # only an older revision's text
        (False, False, {}, False),
    ],
)
def test_must_refuse_167_6_what_each_part_proves_about_the_current_text(
    tmp_path, export, changelog_whole, revisions, read
):
    google = part_of_doc(export, changelog_whole, revisions)
    outcome = fetch_outcome(tmp_path, google)
    assert (google_fetch.result_of(outcome, True) == google_fetch.READ) is read
    # The order past 100 docs and the next sign-in follow the same rule, from the files saved.
    assert (google_fetch.last_read(tmp_path, DOC) is not None) is read
    assert google_fetch.newest_is_read(tmp_path, DOC) is read
    assert google_fetch.ever_fetched(tmp_path, DOC)
    # Older text is still saved.
    texts = [n for n in fetches(tmp_path)[0].files if n.startswith(("revision-", "changelog"))]
    assert bool(texts) is bool(revisions)
    # Asked again with nothing changed: the same answer, and never just "unchanged".
    again = fetch_outcome(tmp_path, google, LATER)
    assert (google_fetch.result_of(again, True) == google_fetch.READ) is read
    assert google_fetch.newest_is_read(tmp_path, DOC) is read


def test_must_refuse_167_6_the_current_revision_listed_without_its_text_isnt_a_read(tmp_path):
    google = part_of_doc(False, False, {"1": OLDER, "2": CURRENT})
    del google.docs[DOC]["revisions"][1]["exportLinks"]  # only the older one's text
    assert fetch_outcome(tmp_path, google) == google_fetch.UNCONFIRMED
    assert "revision-1.txt" in fetches(tmp_path)[0].files
    assert google_fetch.last_read(tmp_path, DOC) is None


def test_must_refuse_167_6_an_older_revisions_text_after_a_read_isnt_a_new_read(tmp_path):
    first = part_of_doc(True, False, {"1": OLDER})
    assert fetch_outcome(tmp_path, first) == google_fetch.NO_CHANGELOG
    changed = part_of_doc(False, False, {"1": OLDER, "2": CURRENT})
    changed.docs[DOC]["modifiedTime"] = "2026-10-11T08:00:00.000Z"
    assert fetch_outcome(tmp_path, changed, LATER) == google_fetch.UNCONFIRMED
    assert google_fetch.last_read(tmp_path, DOC) == WHEN
    assert not google_fetch.newest_is_read(tmp_path, DOC)


def test_current_text_already_saved_and_unchanged_is_a_read_though_the_export_fails(tmp_path):
    assert fetch_outcome(tmp_path, part_of_doc(True, False, {})) == google_fetch.NO_CHANGELOG
    again = part_of_doc(False, False, {})
    assert fetch_outcome(tmp_path, again, LATER) == google_fetch.NO_CHANGELOG
    assert google_fetch.newest_is_read(tmp_path, DOC)


def test_a_changelog_that_wasnt_current_is_tried_again_without_saving_it_twice(tmp_path):
    google = part_of_doc(False, True, {"1": OLDER, "2": OLDER})
    assert fetch_outcome(tmp_path, google) == google_fetch.UNCONFIRMED
    assert fetch_outcome(tmp_path, google, LATER) == google_fetch.UNCONFIRMED
    assert sum("changelog.json" in f.files for f in fetches(tmp_path)) == 1
    google.fail.clear()  # now the export works
    later = datetime(2026, 10, 12, 9, 0, tzinfo=UTC)
    assert fetch_outcome(tmp_path, google, later) == google_fetch.NEW
    assert "export.txt" in fetches(tmp_path)[-1].files


@pytest.mark.parametrize(
    "whole, revisions, reason",
    [
        (True, {"1": OLDER, "2": OLDER}, google_fetch.UNCONFIRMED),
        (True, {"2": "2026-10-09T09:00:00.001Z"}, google_fetch.UNCONFIRMED),
        (False, {"1": OLDER}, google_fetch.UNCONFIRMED),
        (False, {}, google_fetch.NO_TEXT),  # no text came at all
    ],
)
def test_repeated_fetches_with_no_confirmed_text_give_the_same_reason(
    tmp_path, whole, revisions, reason
):
    google = part_of_doc(False, whole, revisions)
    reports = []
    for hour in range(4):
        outcomes = {}
        now = LATER.replace(hour=hour)
        config = config_for(tmp_path, DOC)
        report = google_fetch.collect(config, google, TOKEN, lambda _: None, now, outcomes=outcomes)
        assert outcomes == {DOC: reason}
        assert not google_fetch.newest_is_read(tmp_path, DOC)
        assert "1 failed" in report and "lder text" not in report
        reports.append([line for line in report.splitlines() if line.startswith("Entry 1")])
    said = f"Entry 1: {reason}, so it doesn't count as read. It's tried again on the next run."
    assert said in reports[0] and reports == [reports[0]] * 4


def test_a_newest_fetch_that_only_says_why_isnt_a_read(tmp_path):
    assert not google_fetch.newest_is_read(tmp_path, DOC)
    fetch_outcome(tmp_path, fake())
    assert google_fetch.newest_is_read(tmp_path, DOC)
    fetch_outcome(tmp_path, FakeGoogle(), LATER)
    assert not google_fetch.newest_is_read(tmp_path, DOC)
    assert google_fetch.last_read(tmp_path, DOC) == WHEN


# A doc's modified time can be set back, so only the same time shows it's unchanged.


@pytest.mark.parametrize("modified", [OLDER, "2026-10-09T08:59:59.999Z", None, "not a time"])
def test_must_refuse_167_6_saved_text_isnt_current_at_any_other_time(tmp_path, modified):
    assert fetch_outcome(tmp_path, part_of_doc(True, False, {})) == google_fetch.NO_CHANGELOG
    again = part_of_doc(False, False, {})
    again.docs[DOC]["modifiedTime"] = modified
    assert fetch_outcome(tmp_path, again, LATER) == google_fetch.NO_TEXT
    assert any("/export?" in url for url in again.urls())  # it's asked for again
    assert google_fetch.last_read(tmp_path, DOC) == WHEN
    assert not google_fetch.newest_is_read(tmp_path, DOC)


def test_must_refuse_167_6_saved_text_with_no_time_doesnt_confirm_anything(tmp_path):
    first = part_of_doc(True, False, {})
    first.docs[DOC]["modifiedTime"] = None
    fetch_outcome(tmp_path, first)
    assert fetch_outcome(tmp_path, part_of_doc(False, False, {}), LATER) == google_fetch.NO_TEXT
    assert not google_fetch.newest_is_read(tmp_path, DOC)


def test_a_whole_changelog_saved_before_isnt_unchanged_after_the_time_is_set_back(tmp_path):
    assert fetch_outcome(tmp_path, part_of_doc(True, True, {"2": CURRENT})) == google_fetch.NEW
    back = part_of_doc(True, True, {"2": CURRENT})
    back.docs[DOC]["modifiedTime"] = OLDER
    assert fetch_outcome(tmp_path, back, LATER) == google_fetch.NEW
    assert {"export.txt", "changelog.json"} <= set(fetches(tmp_path)[-1].files)
    assert google_fetch.newest_is_read(tmp_path, DOC)


@pytest.mark.parametrize("whole", [True, False], ids=["changelog", "revision text"])
def test_must_refuse_167_6_a_list_thats_behind_isnt_current_after_the_time_is_set_back(
    tmp_path, whole
):
    # Revision 2 is newer than the time the doc was set back to, but that doesn't make it
    # the doc's current revision.
    google = part_of_doc(False, whole, {"2": CURRENT})
    google.docs[DOC]["modifiedTime"] = OLDER
    assert fetch_outcome(tmp_path, google) == google_fetch.UNCONFIRMED
    assert google_fetch.last_read(tmp_path, DOC) is None


def test_text_fetched_at_an_earlier_time_again_is_saved_and_read(tmp_path):
    # Read at CURRENT, then at OLDER from the current revision's text, then at CURRENT again:
    # the export saved first isn't the newest text any more, so the new one is saved.
    fetch_outcome(tmp_path, part_of_doc(True, False, {}))
    back = part_of_doc(False, False, {"1": OLDER})
    back.docs[DOC]["modifiedTime"] = OLDER
    assert fetch_outcome(tmp_path, back, LATER) == google_fetch.NO_CHANGELOG
    last = datetime(2026, 10, 12, 9, 0, tzinfo=UTC)
    assert fetch_outcome(tmp_path, part_of_doc(True, False, {}), last) == google_fetch.NO_CHANGELOG
    assert "export.txt" in fetches(tmp_path)[-1].files
    assert google_fetch.last_read(tmp_path, DOC) == last


def test_the_same_time_written_another_way_still_means_unchanged(tmp_path):
    assert fetch_outcome(tmp_path, part_of_doc(True, True, {"2": CURRENT})) == google_fetch.NEW
    again = part_of_doc(False, False, {})
    again.docs[DOC]["modifiedTime"] = "2026-10-09T11:00:00+02:00"
    assert fetch_outcome(tmp_path, again, LATER) == google_fetch.UNCHANGED
    assert len(again.requests) == 2 and google_fetch.newest_is_read(tmp_path, DOC)


def test_an_export_is_saved_when_the_current_text_came_only_from_a_revision(tmp_path):
    first = part_of_doc(False, False, {"2": CURRENT})
    assert fetch_outcome(tmp_path, first) == google_fetch.NO_CHANGELOG
    again = part_of_doc(True, False, {"2": CURRENT})
    assert fetch_outcome(tmp_path, again, LATER) == google_fetch.NO_CHANGELOG
    assert "export.txt" in fetches(tmp_path)[-1].files


# #172: only `diffdata export` shows less


def test_the_hand_run_fetch_keeps_its_full_report(tmp_path, monkeypatch, capsys):
    google = fake()
    google.fail = {"/revisions/load": [403]}
    report = run(tmp_path, google)
    assert report.clean is True  # so the export may show one line
    monkeypatch.setattr(cli, "load_config", lambda: config_for(tmp_path, DOC))
    monkeypatch.setattr(cli.google_fetch, "collect", lambda config: report)
    assert cli.main(["collect", "google-docs"]) == 0
    out = capsys.readouterr().out
    assert out.startswith("1 doc(s) to fetch (1 listed, 0 approved at review): 0 with new")
    assert "Entry 1: no whole changelog, so it has no suggestions yet." in out
    assert "the changelog is tried again on the next run." in out and "\nBuilt 1 doc(s):" in out


@pytest.mark.parametrize("problem", ["none", "not found", "a Sheet", "approvals", "nothing"])
def test_must_refuse_172_1_a_fetch_is_clean_only_if_no_doc_was_left_out_or_unread(
    tmp_path, problem
):
    listed = {"not found": (DOC, OTHER), "a Sheet": (DOC, SHEET), "nothing": ()}
    if problem == "a Sheet":
        log_types(tmp_path, **{SHEET: "google-sheet"})
    if problem == "approvals":
        (tmp_path / "approvals.jsonl").write_text("not JSON\n", encoding="utf-8")
    report = fetch_all(tmp_path, fake(), *listed.get(problem, (DOC,)))
    assert report.clean is (problem == "none")
