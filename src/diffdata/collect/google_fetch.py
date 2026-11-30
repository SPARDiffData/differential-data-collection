"""Fetch the Google Docs listed in config.toml or approved at review (COL-4, COL-5, CON-1),
with the producer's own login.

`diffdata collect google-docs sign-in` signs in through Google's Picker (google_signin.py),
so the sign-in reaches only the docs the producer picked. This file fetches each picked doc
that's also opted in, saves what it got unchanged with `save_fetch()`, and then
`google_doc.build()` does the rest. A doc is opted in when it's listed in `google_docs`, or
its latest decision in the approvals file is "approved" (consent/approvals.py). A doc must
be opted in and picked: an opted-in doc that wasn't picked looks like one the login can't
open. A withdrawn or skipped doc is never asked for, and if the approvals file can't be
read, only the listed docs are. A file the reference log knows is a Sheet or
Slides file is left out (#167): it's never shown at sign-in or asked for. At most LIMIT docs
are fetched at a time (first_docs()).

Every run asks for each doc's metadata and comments. It asks for revisions, the changelog
and the text export only when Drive says the doc changed since the last fetch that saved
its whole changelog, or if its current text isn't saved yet. A revision's own text is
fetched only when the whole changelog can't be, as the reader's fallback history.

What this refuses (from the plan's must-refuse list on #52):
  1   a doc that isn't opted in, even if it was picked: only listed or approved IDs are ever
      asked for
  3   any request that could change a doc: everything here is a GET
  6   a partial changelog: the whole of it from revision 1, or no changelog.json
  7   showing doc content: the report gives counts, and a doc's place in the list
  8   a doc the login can't open: its reason is saved (COL-7), and the run carries on
  9   listing or searching the Drive: there's no such request here
  10  the token going anywhere but www.googleapis.com and docs.google.com, by a link or
      a redirect. A revision's export redirects to a signed link on
      *.googleusercontent.com, which is followed without the token
  (#167's item 6: a doc counts as read only when this fetch got its text, and what was
  picked is known only right after a sign-in, so it's never guessed: see result_of())
  11  a folder, or anything that isn't a Google Doc: refused from its metadata alone
"""

import http.client
import json
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from collections.abc import Callable, Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import NamedTuple

from diffdata.collect import google_doc, google_signin
from diffdata.collect.google_doc import XSSI_PREFIX, Fetch, GoogleDocError, read_fetches, save_fetch
from diffdata.common.config import Config
from diffdata.common.documents import DocumentError, document_dir, exact
from diffdata.consent import approvals
from diffdata.discover import references

DRIVE = "https://www.googleapis.com/drive/v3"
CHANGELOG = "https://docs.google.com/document/d/{id}/revisions/load?id={id}&start={start}&end={end}"
# The only hosts a token is ever sent to, by this file. Sign-in has its own, in google_signin.
HOSTS = {"www.googleapis.com", "docs.google.com"}
GOOGLE_DOC = google_signin.GOOGLE_DOC
FOLDER = "application/vnd.google-apps.folder"
ROUTE = "google-login"
# Only what the reader uses, so a fetch keeps no more about people than it needs.
PERSON = "displayName,permissionId"
METADATA_FIELDS = "id,name,mimeType,createdTime,modifiedTime"
REVISION_FIELDS = (
    f"nextPageToken,revisions(id,modifiedTime,lastModifyingUser({PERSON}),exportLinks)"
)
COMMENT_FIELDS = (
    f"nextPageToken,comments(id,createdTime,author({PERSON}),content,quotedFileContent,"
    f"replies(id,createdTime,author({PERSON}),content,action))"
)
# Google's rate limits and passing errors, which are worth another try. Drive can also
# answer 403 for a rate limit, which its error body says.
RETRY = (429, 500, 502, 503, 504)
RATE_LIMITED = b"ateLimitExceeded"  # rateLimitExceeded and userRateLimitExceeded
ATTEMPTS = 4
CHUNK = 2000
NO_ACCESS, NOT_FOUND = "no access", "not found"
NOT_A_DOC, A_FOLDER = "not a Google Doc", "a folder"
NEW, UNCHANGED, NO_CHANGELOG = "new", "unchanged", "no whole changelog"
# A fetch that doesn't count as a read: one that got text that may or may not be current, and
# one that got none. And one that failed.
UNCONFIRMED = "its current text couldn't be confirmed"
NO_TEXT = "its text couldn't be fetched"
FAILED = "failed"
# What became of each doc, as result_of() says it and the export counts it (#167).
READ = "read"
NOT_PICKED = "not picked at sign-in"
PICKED_NOT_FOUND = "picked, but Google said not found"
MAYBE_NOT_PICKED = "not found with the saved sign-in (it can't tell if they were picked)"
NO_PERMISSION = "no permission"
OTHER_FAILURE = "failed for another reason"
LEFT = "left for a later export"
NOT_GOOGLE_DOCS = {"google-sheet", "google-slides"}
# The build's counts that aren't about a problem. Any other, such as one added later, means
# the build isn't clean (#172, must-refuse 1). "empty" includes docs never read, also ones
# withdrawn since, and isn't in the report: the export checks that each doc has a copy.
CLEAN_COUNTS = {"docs", "fetches", "versions", "events", "written", "empty"} | {
    f"history: {kind}" for kind in ("changelog", "revisions", "snapshots")
}
APPROVALS_UNREADABLE = (
    "Couldn't read the approvals file next to config.toml, so only the docs listed in "
    "google_docs were used. Approved docs are fetched once it can be read again."
)
# Where a revision's export redirects to, on a signed link. Never sent the token.
SIGNED_HOST = ".googleusercontent.com"


class FetchError(Exception):
    """A request can't be made or failed. Its message holds no URL, ID or response body."""

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


class Report(str):
    """A report. `clean` is True only when every doc was read, the build had no problem, and
    the only thing to say about a doc is that its whole changelog couldn't be had: only then
    may `diffdata export` show less (#172, must-refuse 1)."""

    clean: bool = False


class SameHostRedirects(urllib.request.HTTPRedirectHandler):
    """urllib sends a request's headers on to wherever a redirect points, token included.
    So a redirect is followed with the token only to a host the token may go to, without it
    to Google's signed download host, and not at all anywhere else."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        parts = urllib.parse.urlparse(newurl)
        signed = parts.scheme == "https" and (parts.hostname or "").endswith(SIGNED_HOST)
        if not signed:
            check_host(newurl)
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if signed and new is not None:
            new.remove_header("Authorization")
        return new


OPENER = urllib.request.build_opener(SameHostRedirects).open


def check_host(url: str) -> None:
    """Refuse a request to anywhere but Google, before the token is sent (must-refuse 10)."""
    parts = urllib.parse.urlparse(url)
    if parts.scheme != "https" or parts.hostname not in HOSTS:
        raise FetchError(
            "A request would have gone somewhere other than Google, so it was refused."
        )


def rate_limited(error: urllib.error.HTTPError) -> bool:
    """Whether a 403 is Drive's rate limit, which only its body says. A body that can't be read
    counts as one: a connection cut there says nothing about whether the doc can be opened."""
    try:
        return error.code == 403 and RATE_LIMITED in error.read()
    except (http.client.HTTPException, OSError, ValueError):
        return True


class Google:
    """Read-only requests with the sign-in's token. Each one is a GET to an allowed host."""

    def __init__(self, token: str, opener: Callable = OPENER, pause: Callable = time.sleep):
        self.token, self.opener, self.pause = token, opener, pause

    def get(self, url: str, **params) -> str:
        """The response's text, as Google sent it."""
        check_host(url)
        if params:
            url += ("&" if "?" in url else "?") + urllib.parse.urlencode(params)
        for attempt in range(ATTEMPTS):
            request = urllib.request.Request(
                url, method="GET", headers={"Authorization": f"Bearer {self.token}"}
            )
            try:
                with self.opener(request, timeout=120) as response:
                    return response.read().decode("utf-8-sig")
            except urllib.error.HTTPError as e:
                limited = rate_limited(e)
                if (e.code in RETRY or limited) and attempt < ATTEMPTS - 1:
                    self.pause(2**attempt)
                    continue
                if limited:  # no status, so a doc isn't saved as "no access" for this
                    break
                raise FetchError(f"Google answered HTTP {e.code}.", e.code) from None
            except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError) as e:
                raise FetchError(f"Couldn't reach Google ({type(e).__name__}).") from None
        raise FetchError("Google kept asking to wait.")

    def pages(self, url: str, **params) -> list[str]:
        """Each page of a Drive list, as sent, following nextPageToken."""
        found, token = [], None
        while True:
            page = self.get(url, **params, **({"pageToken": token} if token else {}))
            found.append(page)
            token = parse(page).get("nextPageToken")
            if not token:
                return found


def parse(text: str) -> dict:
    """A response's JSON, which must be an object."""
    try:
        found = json.loads(text.removeprefix(XSSI_PREFIX))
    except ValueError:
        raise FetchError("Google's answer wasn't the JSON it should be.") from None
    if not isinstance(found, dict):
        raise FetchError("Google's answer wasn't the JSON it should be.")
    return found


def saved_pages(stem: str, pages: list[str]) -> dict[str, str]:
    """Page files as the reader takes them: comments.json, comments-2.json and so on."""
    names = [f"{stem}.json", *(f"{stem}-{n}.json" for n in range(2, len(pages) + 1))]
    return dict(zip(names, pages, strict=True))


def complete(changelog: dict, last: int) -> bool:
    """Whether a changelog holds every revision from 1 to `last`, each once and in order: the
    reader replays only the newest one, from an empty doc (must-refuse 6)."""
    entries = changelog.get("changelog")
    if not isinstance(entries, list) or not entries:
        return False
    if not all(isinstance(e, list) and len(e) > 3 for e in entries):
        return False
    return [e[3] for e in entries] == list(range(1, last + 1))


def check_sign_in(google: Google, doc_id: str) -> None:
    """After a 401 from docs.google.com, ask Drive whether the sign-in still works. The
    undocumented changelog may refuse the token outright, which isn't the sign-in's fault, but
    a 401 from Drive is: it goes up to collect(), which stops the run."""
    try:
        google.get(f"{DRIVE}/files/{doc_id}", fields="id")
    except FetchError as e:
        if e.status == 401:
            raise


def whole_changelog(google: Google, doc_id: str, last: int) -> str | None:
    """The changelog from revision 1 to `last`, or None if all of it can't be had. In one
    request as Google sends it, else in chunks, joined in Google's own shape."""
    url = CHANGELOG.format(id=doc_id, start=1, end=last)
    try:
        text = google.get(url)
        if complete(parse(text), last):
            return text
    except FetchError as e:
        if e.status == 401:
            check_sign_in(google, doc_id)
        if e.status in (401, 403):
            return None
    merged: dict = {"changelog": [], "chunkedSnapshot": None}
    try:
        for start in range(1, last + 1, CHUNK):
            end = min(start + CHUNK - 1, last)
            part = parse(google.get(CHANGELOG.format(id=doc_id, start=start, end=end)))
            if merged["chunkedSnapshot"] is None:
                merged["chunkedSnapshot"] = part.get("chunkedSnapshot")
            merged["changelog"] += part.get("changelog") or []
    except FetchError as e:
        if e.status == 401:  # the sign-in may have run out partway through the chunks
            check_sign_in(google, doc_id)
        return None
    return json.dumps(merged, ensure_ascii=False) if complete(merged, last) else None


def last_saved(folder: Path, name: str) -> str | None:
    """Drive's modified time when this doc's file `name` was last saved, or None if it never
    was. With "changelog.json", a fetch without one doesn't count, so a changelog that failed
    is tried again: suggestions come only from the changelog, so a finished doc would
    otherwise lose them."""
    fetches, _, _ = read_fetches(folder)
    with_file: list[Fetch] = [f for f in fetches if name in f.files]
    for fetch in reversed(with_file):
        if modified := modified_time(fetch):
            return modified
    return None


def modified_time(fetch: Fetch) -> str | None:
    """Drive's modified time, as this fetch saved it, or None if it can't be read."""
    try:
        return (fetch.json("metadata.json") or {}).get("modifiedTime")
    except (OSError, UnicodeDecodeError, ValueError, AttributeError):
        return None


def last_reason(folder: Path) -> str | None:
    """The reason in this doc's newest fetch, if that fetch only says it couldn't be read."""
    fetches, _, _ = read_fetches(folder)
    if not fetches or "access.json" not in fetches[-1].files:
        return None
    try:
        return (fetches[-1].json("access.json") or {}).get("reason")
    except (OSError, UnicodeDecodeError, ValueError, AttributeError):
        return None


def same_time(one: str | None, other: str | None) -> bool:
    """Whether two of Drive's times are the same moment, however they're written. Only that
    shows a doc is unchanged: its modified time can also be set back. A time that's missing
    or can't be read matches nothing."""
    try:
        return bool(one and other) and exact(one) == exact(other)
    except DocumentError:
        return False


def newest_listed(revisions: list[dict]) -> dict:
    """The newest revision in Drive's list, by number. Empty if none has one."""
    numbered = [r for r in revisions if str(r.get("id", "")).isdigit()]
    return max(numbered, key=lambda r: int(r["id"]), default={})


def current_text(modified: str | None, names: Iterable[str], revisions: list[dict]) -> bool:
    """Whether a fetch's files, by name, hold the doc's text as of `modified`, its modified
    time when the fetch began (#167, must-refuse 6). An export is the text as it stands. A
    whole changelog goes up to the newest revision Drive listed, and that list can be
    behind. So it, or that revision's own text, counts only if that revision was made at
    `modified`. An older revision's text never does."""
    names = set(names)
    if "export.txt" in names:
        return True
    newest = newest_listed(revisions)
    if not same_time(modified, newest.get("modifiedTime")):
        return False
    return "changelog.json" in names or f"revision-{newest['id']}.txt" in names


def read_state(fetches: list[Fetch]) -> tuple[datetime | None, str | None]:
    """From a doc's saved fetches, oldest first: when one last got the current text, or
    found the doc unchanged since one did (which saves no text again); and the modified time
    that text is for. Both None if none did."""
    read = text_modified = None
    for fetch in fetches:
        if "access.json" in fetch.files:
            continue
        modified = modified_time(fetch)
        try:
            revisions = [revision for _, revision in fetch.pages("revisions")]
        except (GoogleDocError, OSError, ValueError, AttributeError):
            revisions = []
        if current_text(modified, fetch.files, revisions):
            read, text_modified = exact(fetch.fetched_at), modified
        elif read is not None and same_time(modified, text_modified):
            read = exact(fetch.fetched_at)
    return read, text_modified


def fetch_doc(google: Google, data: Path, doc_id: str, now: datetime) -> tuple[str, list[str]]:
    """Fetch one listed doc and save it. Returns what happened: "new", "unchanged", or the
    reason it couldn't be read, which is saved too (COL-7); and the parts that couldn't be
    fetched, such as "comments", while the rest was saved."""
    folder = document_dir(data, google_doc.SOURCE, doc_id)
    fetch_id = now.strftime("%Y%m%dT%H%M%SZ")
    at = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    missing: list[str] = []

    def refused(reason: str) -> tuple[str, list[str]]:
        if last_reason(folder) != reason:  # a new fetch only when something changed
            access = json.dumps({"reason": reason}, indent=2) + "\n"
            save_fetch(data, doc_id, fetch_id, at, ROUTE, {"access.json": access})
        return reason, missing

    def part(name: str, request: Callable):
        """One part of the doc, or None if Google refuses it for good: a doc too big to export,
        say, keeps its comments and changelog. A failure that may pass (a cut connection, a 5xx,
        a rate limit) still fails the whole doc, to be fetched again next run, and a 401 is the
        sign-in's, so it stops the run."""
        try:
            return request()
        except FetchError as e:
            if e.status is None or e.status in (401, 429) or e.status >= 500:
                raise
            missing.append(name)
            return None

    try:
        text = google.get(f"{DRIVE}/files/{doc_id}", fields=METADATA_FIELDS)
    except FetchError as e:
        if e.status == 403:
            return refused(NO_ACCESS)
        if e.status == 404:  # also what Google says for a doc that wasn't picked
            return refused(NOT_FOUND)
        raise
    metadata = parse(text)
    # Checked before anything else is read: approving a folder isn't approving its files.
    if metadata.get("mimeType") == FOLDER:
        return refused(A_FOLDER)
    if metadata.get("mimeType") != GOOGLE_DOC:
        return refused(NOT_A_DOC)

    files = {"metadata.json": text}
    comments = part(
        "comments",
        lambda: google.pages(
            f"{DRIVE}/files/{doc_id}/comments", fields=COMMENT_FIELDS, pageSize=100
        ),
    )
    if comments:
        files |= saved_pages("comments", comments)
    modified = metadata.get("modifiedTime")
    changed = not same_time(modified, last_saved(folder, "changelog.json"))
    # Whether the current text was saved before, and the doc hasn't changed since.
    held = same_time(modified, read_state(read_fetches(folder)[0])[1])
    if changed or not held:
        pages = part(
            "revision list",
            lambda: google.pages(
                f"{DRIVE}/files/{doc_id}/revisions", fields=REVISION_FIELDS, pageSize=1000
            ),
        )
        history = saved_pages("revisions", pages) if pages else {}
        revisions = [r for page in pages or [] for r in parse(page).get("revisions") or []]
        export = part(
            "text export",
            lambda: google.get(f"{DRIVE}/files/{doc_id}/export", mimeType="text/plain"),
        )
        if export is not None:
            history["export.txt"] = export
        newest = newest_listed(revisions)
        # Without the newest revision's number, no changelog can be checked as whole, so none
        # is asked for (must-refuse 6).
        changelog = whole_changelog(google, doc_id, int(newest["id"])) if newest else None
        if changelog is None:
            # A retry on a doc that hasn't changed adds nothing, so raw doesn't grow by it.
            if not (held and same_time(modified, last_saved(folder, "export.txt"))):
                files |= history | revision_texts(google, doc_id, revisions)
        else:
            history["changelog.json"] = changelog
            # The same goes for a changelog saved before, unless the current text is new.
            if changed or current_text(modified, history, revisions):
                files |= history
        read = held or current_text(modified, files, revisions)
        save_fetch(data, doc_id, fetch_id, at, ROUTE, files)
        if not read:
            # From what this fetch got, even if it was saved before, so asking again gives
            # the same reason.
            got = changelog is not None or any(n.startswith("revision-") for n in files)
            return (UNCONFIRMED if got else NO_TEXT), missing
        return (NO_CHANGELOG if changelog is None else NEW), missing
    save_fetch(data, doc_id, fetch_id, at, ROUTE, files)
    return UNCHANGED, missing


def revision_texts(google: Google, doc_id: str, revisions: list[dict]) -> dict[str, str]:
    """Each revision's text that can be had, the reader's history when there's no whole
    changelog. One that fails doesn't stop the fetch: the export and comments are still saved."""
    found = {}
    for revision in revisions:
        link = (revision.get("exportLinks") or {}).get("text/plain")
        if link and str(revision.get("id", "")).isalnum():
            try:
                found[f"revision-{revision['id']}.txt"] = google.get(link)
            except FetchError as e:
                if e.status == 401:  # the others would be refused too
                    check_sign_in(google, doc_id)
                    break
                continue
    return found


class Wanted(NamedTuple):
    """What's listed or approved right now."""

    docs: list[tuple[str, str]]  # each doc to fetch, with how the report names it
    approvals_read: bool  # whether the approvals file could be read
    not_docs: frozenset[str]  # files known not to be Google Docs, left out
    unsure: frozenset[str] = frozenset()  # approved files in `docs` not known to be Docs


def to_fetch(config: Config) -> Wanted:
    """Each doc to fetch, with how the report names it. Listed docs come first, named by
    their place in `google_docs` ("Entry 2"). Then the Google files approved at review that
    aren't listed, named by their letter in `consent withdraw` ("Approved item c"), so a
    report never needs a doc's ID or title. Left out: a listed or approved file the
    reference log knows is a Sheet or Slides file. One of unknown type stays in, and
    so does every one if the log can't be read."""
    log = references.load(references.log_dir(config.data_dir) / "references.jsonl") or {}

    def kind(doc_id: str) -> str | None:
        return log.get(f"{approvals.GOOGLE_PREFIX}{doc_id}", {}).get("type")

    listed = set(config.google_docs)
    not_docs, unsure = {doc_id for doc_id in listed if kind(doc_id) in NOT_GOOGLE_DOCS}, set()
    entries = enumerate(config.google_docs, start=1)
    docs = [(doc_id, f"Entry {n}") for n, doc_id in entries if doc_id not in not_docs]
    decisions = approvals.read_decisions(approvals.approvals_file(config))
    if decisions is None:
        return Wanted(docs, False, frozenset(not_docs))
    keys = approvals.approved_keys(decisions)
    for letter, key in zip(approvals.letters(len(keys)), keys, strict=True):
        doc_id = key.removeprefix(approvals.GOOGLE_PREFIX)
        if not key.startswith(approvals.GOOGLE_PREFIX) or doc_id in listed:
            continue
        if kind(doc_id) in NOT_GOOGLE_DOCS:
            not_docs.add(doc_id)
            continue
        docs.append((doc_id, f"Approved item {letter}"))
        if kind(doc_id) != references.GOOGLE_TYPES["document"]:
            unsure.add(doc_id)
    return Wanted(docs, True, frozenset(not_docs), frozenset(unsure))


def unsure_note(count: int) -> str:
    """What to say when some of the files may not be Google Docs, which the picker leaves
    out. A count only."""
    return (
        f"{count} of these may not be Google Docs. Google's list shows only Google Docs, so "
        "any other file isn't in it and can't be picked."
    )


def ever_fetched(data: Path, doc_id: str) -> bool:
    """Whether any fetch got something from this doc, not just why it couldn't be read."""
    fetches, _, _ = read_fetches(document_dir(data, google_doc.SOURCE, doc_id))
    return any("access.json" not in f.files for f in fetches)


def last_read(data: Path, doc_id: str) -> datetime | None:
    """When this doc's current text was last read: see read_state(). None if it never was."""
    return read_state(read_fetches(document_dir(data, google_doc.SOURCE, doc_id))[0])[0]


def newest_is_read(data: Path, doc_id: str) -> bool:
    """Whether this doc's newest saved fetch got its current text, or found it unchanged. A
    failed fetch that saved nothing doesn't change this."""
    fetches, _, _ = read_fetches(document_dir(data, google_doc.SOURCE, doc_id))
    return (
        bool(fetches)
        and read_state(fetches)[0] == exact(fetches[-1].fetched_at)
        and ("access.json" not in fetches[-1].files)
    )


def first_docs(data: Path, docs: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """The docs for one sign-in and fetch: all of them, up to LIMIT. With more, the ones
    never read come first, as listed, then the ones read longest ago, so each gets a turn."""
    limit = google_signin.LIMIT
    if len(docs) <= limit:
        return docs
    never = datetime.min.replace(tzinfo=UTC)
    return sorted(docs, key=lambda doc: last_read(data, doc[0]) or never)[:limit]


def result_of(outcome: str, picked: bool | None) -> str:
    """What became of a doc, from what this fetch found (#167). `picked` is None when there
    was no sign-in this time: then nobody knows if it was picked, so it isn't guessed.
    Google may answer "not found" or "no access" for a doc that wasn't picked."""
    if outcome in (NEW, UNCHANGED, NO_CHANGELOG):
        return READ
    if outcome in (NOT_FOUND, NO_ACCESS) and picked is False:
        return NOT_PICKED
    if outcome == NOT_FOUND:
        return MAYBE_NOT_PICKED if picked is None else PICKED_NOT_FOUND
    if outcome == NO_ACCESS:
        return NO_PERMISSION
    return NOT_A_DOC if outcome in (NOT_A_DOC, A_FOLDER) else OTHER_FAILURE


def collect(
    config: Config,
    opener: Callable = OPENER,
    token: str | None = None,
    pause: Callable = time.sleep,
    now: datetime | None = None,
    only: Iterable[str] | None = None,
    outcomes: dict[str, str] | None = None,
    picked: Callable[[str], bool | None] = lambda doc_id: None,
    problems: list[str] | None = None,
) -> Report:
    """Fetch the listed or approved docs, then build. Returns the report: counts, and each
    doc's place in the list or letter at review. `only`: fetch just these of them, when the
    caller has already kept to the limit. `outcomes`: gets what happened to each doc, by ID,
    as it happens, so what was read is still known if the sign-in stops working partway.
    `picked`: whether a doc was picked, if there was a sign-in this time. `problems`: gets
    each line about a problem, as it happens, so none is lost if this stops partway (#172)."""
    wanted = to_fetch(config)
    problems = [] if problems is None else problems
    if not wanted.approvals_read:
        problems.append(APPROVALS_UNREADABLE)
    if wanted.not_docs:
        problems.append(
            f"{len(wanted.not_docs)} file(s) left out: {NOT_A_DOC} (a Sheet or Slides file)."
        )
    if not wanted.docs:
        nothing = (
            f"No Google Docs are listed under google_docs in {config.path} or approved "
            "at review, so nothing was fetched."
        )
        return Report("\n".join([nothing, *problems]))
    if only is None:
        docs = first_docs(config.data_dir, wanted.docs)
        if left := len(wanted.docs) - len(docs):
            problems.append(f"{left} doc(s) left for a later run: {len(docs)} at most each time.")
    else:
        chosen = set(only)
        docs = [doc for doc in wanted.docs if doc[0] in chosen]
        if not docs:
            return Report("None of these docs are listed or approved now, so nothing was fetched.")
    outcomes = {} if outcomes is None else outcomes
    listed = set(config.google_docs)
    counts: Counter = Counter()
    clean = not problems
    try:
        google = Google(token or google_signin.access_token(), opener, pause)
        now = now or datetime.now(UTC)
        for number, (doc_id, name) in enumerate(docs, start=1):
            if token is None and number > 1:
                # An access token lasts an hour, and a run can take longer, so each doc gets
                # the saved one, refreshed if it has run out.
                google.token = google_signin.access_token()
            outcome, found = fetch_one(google, config.data_dir, doc_id, now)
            outcomes[doc_id] = outcome
            counts[outcome] += 1
            # A missing whole changelog has one line of its own. Any other line is a problem.
            clean &= result_of(outcome, None) == READ and len(found) == (outcome == NO_CHANGELOG)
            problems += [f"{name}: {problem}" for problem in found]
            if result := unread(outcome, picked(doc_id), doc_id in listed):
                problems.append(f"{name}: {result}")
    except google_signin.SignInError:
        # What was read before the sign-in stopped working is still built.
        if counts and not (built := build_report(config)).clean:
            problems.append(built)
        raise
    in_list = sum(doc_id in listed for doc_id, _ in docs)
    failed = counts[FAILED] + counts[UNCONFIRMED] + counts[NO_TEXT]
    done = sum(counts[k] for k in (NEW, UNCHANGED, NO_CHANGELOG)) + failed
    report = [
        f"{len(docs)} doc(s) to fetch ({in_list} listed, {len(docs) - in_list} approved at "
        f"review): {counts[NEW]} with new history, {counts[UNCHANGED]} unchanged, "
        f"{counts[NO_CHANGELOG]} without a whole changelog, {failed} failed, "
        f"{counts.total() - done} couldn't be read.",
        *problems,
    ]
    built = build_report(config)
    done = Report("\n".join([*report, built]))
    done.clean = clean and built.clean
    return done


def fetch_one(google: Google, data: Path, doc_id: str, now: datetime) -> tuple[str, list[str]]:
    """fetch_doc(), where one doc's failure is an outcome too, so the others still go ahead.
    Returns the outcome and what to say about it, with no ID. Only a sign-in Google no longer
    accepts stops the run."""
    try:
        outcome, missing = fetch_doc(google, data, doc_id, now)
    except FetchError as e:
        if e.status == 401:  # the sign-in itself, so every other doc would fail too
            raise google_signin.SignInError(
                f"Google didn't accept the sign-in. {google_signin.SIGN_IN_AGAIN}"
            ) from None
        return FAILED, [f"{e} Nothing was saved for it. Run this again."]
    except (GoogleDocError, DocumentError, OSError):
        # An OSError's message can hold a path, and so the doc's ID, so it isn't shown.
        return FAILED, ["it couldn't be saved."]
    except (KeyError, TypeError, AttributeError, ValueError):
        # Google answered in a shape this doesn't expect.
        return FAILED, ["Google's answer wasn't in the shape expected. Nothing was saved for it."]
    said = []
    if missing:
        parts = ", ".join(missing)
        said.append(f"its {parts} couldn't be fetched, so the rest was saved without it.")
    if outcome == NO_CHANGELOG:
        said.append(
            f"{outcome}, so it has no suggestions yet. What could be fetched was saved, and "
            "the changelog is tried again on the next run."
        )
    elif outcome in (UNCONFIRMED, NO_TEXT):
        said.append(f"{outcome}, so it doesn't count as read. It's tried again on the next run.")
    return outcome, said


def unread(outcome: str, picked: bool | None, listed: bool) -> str | None:
    """What the report says about a doc Google didn't give, or None."""
    if outcome not in (NO_ACCESS, NOT_FOUND, NOT_A_DOC, A_FOLDER):
        return None
    if picked is not None:
        return f"{result_of(outcome, picked)}."
    if listed:
        return f"{outcome}. If it's yours to share, pick it at sign-in."
    # An approved item of unknown type may be a Sheet or Slides file, which the Picker
    # never shows.
    return (
        f"{outcome}. If it's a Google Doc and yours to share, pick it at sign-in. Other Google "
        "files aren't fetched."
    )


def build_report(config: Config) -> Report:
    """Write every fetched doc in the shared format. Returns counts only."""
    counts = google_doc.build(config.data_dir)
    lines = [
        f"Built {counts['docs']} doc(s): {counts['versions']} version(s), {counts['events']} "
        f"event(s), {counts['written']} file(s) written."
    ]
    if counts["replay warnings"]:
        lines.append(
            f"{counts['replay warnings']} replay warning(s): check those docs' versions by eye."
        )
    other = {"failed": "failed to build", "skipped": "skipped", "unfinished fetches": "unfinished"}
    lines += [f"{counts[key]} {name}." for key, name in other.items() if counts[key]]
    done = Report("\n".join(lines))
    done.clean = not any(count for key, count in counts.items() if key not in CLEAN_COUNTS)
    return done
