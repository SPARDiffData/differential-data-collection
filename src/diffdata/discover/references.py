"""The reference log (DIS-2, DIS-3, COL-7): every source the saved Slack data points to, once
each, with every place it was referenced.

The Slack export's build calls `build()` last. It reads only what's already saved, and
fetches nothing:
  - links and attachments in every saved message version (the Slack store)
  - each message's last saved read, from the inbox, to mark whether that read still has the
    link. Not the store's newest line: the store drops a version that matches an older one,
    so after "no link, link, no link" its newest line still has the link. A place with no
    saved read left keeps the mark it had.
  - Slackbot's canvas-tab notices
  - links in every saved canvas version

Each source has one key, which never changes:
  slack-file:F...   a Slack canvas or attachment, by its file ID
  google:<id>       a Google Doc, Sheet, Slides or Drive file, by its file ID
  url:<address>     any other web link, as written but without its # part
Only web links are logged: mailto: and other kinds are skipped, so no email address becomes
an entry. A Google Drive folder and a link to a Slack message are ordinary links, because
approving a folder isn't approving its files.

A Slack file is a canvas when a canvas link (/docs/) or a tab notice names it, config.toml
lists it, it has saved canvas reads, or its attachment type says canvas. Otherwise it's an
attachment. A source's type only ever becomes more exact, such as attachment to canvas.

The log only grows. A build adds sources and places, and updates states, titles and the
latest-read marks, but never removes anything, so a reference stays after the data behind it
is deleted. A log diffdata can't read is left as it was. The log is private, like the store
it comes from, and is never released or pushed.

A source is opted in when config.toml lists it (slack_canvases or google_docs), or its
latest decision in the approvals file is "approved" (consent/approvals.py). A Google Doc
counts as read when its newest saved fetch holds the doc, from `diffdata collect
google-docs`. Its state:
  collected      opted in, and read
  approved       opted in, not read yet
  unreachable    opted in, but a fetcher couldn't reach it, for the reason in `unreachable`
                 (COL-7). For a Google Doc, that's the reason its newest saved fetch holds,
                 such as "no access" or "not found". Nothing sets it for canvases yet.
  withdrawn      collected or opted in before, but not now, or withdrawn at review
  declined       skipped at review
  history-only   referenced only from channels or canvases no longer opted in
  taken-back     every link to it from an opted-in place was edited out
  new            any other canvas or Google file: waiting for review
  not-collected  attachments (never downloaded), ordinary links (logged only), and Google
                 Sheets and Slides files never answered about (only Google Docs are fetched)
A file known to be a Google Sheet or Slides file is never new (#167). One listed, approved,
withdrawn or skipped keeps that state, so if its type changes, an earlier answer still holds.
Its reason says why it isn't collected, and references.md shows it as not collected. One
that any saved fetch got really is a Doc, so if it's opted in, withdrawn or skipped, its
state and reason are like any Doc's. Otherwise it's not-collected, which isn't kept like an
opted-in state, so a skip that couldn't be read still applies once it can. A Drive link's
type isn't known, so it can be new. At each build, the last link read that names a type
decides, even if it's older or has been edited out.
Only new sources are offered for review (consent/review.py).

Under the data folder:
  references/references.jsonl   one source per line, by key, with its places
  references/references.md      the same, to read, grouped by type
"""

import json
import os
import re
import tempfile
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from diffdata import __version__
from diffdata.collect import google_doc, slack_canvas
from diffdata.common.config import Config
from diffdata.common.documents import documents_dir, keep_changes, stamp, write_if_changed
from diffdata.consent import approvals

CANVAS = "slack-canvas"
ATTACHMENT = "slack-attachment"
GOOGLE_FILE = "google-file"
LINK = "link"
# The Google type a docs.google.com link names, by the word in its path.
GOOGLE_TYPES = {
    "document": "google-doc",
    "spreadsheets": "google-sheet",
    "presentation": "google-slides",
}
# Known Google types that are never fetched (#167). The same as google_fetch.py's
# NOT_GOOGLE_DOCS, which this module can't import: google_fetch.py reads this log.
NOT_FETCHED = {"google-sheet", "google-slides"}
ONLY_DOCS = "only Google Docs are fetched"
# The files that show a fetch got a Doc: saved only once Google's metadata says it's one.
DOC_FILE = re.compile(r"metadata\.json|changelog\.json|export\.txt|revision-.+\.txt")
# Each type's heading in references.md, in the order it lists them.
GROUPS = {
    CANVAS: "Slack canvases",
    "google-doc": "Google Docs",
    "google-sheet": "Google Sheets",
    "google-slides": "Google Slides",
    GOOGLE_FILE: "Google Drive files",
    ATTACHMENT: "Slack attachments",
    LINK: "Other links",
}
# Types more exact than another a source can show: a Slack file linked as a canvas, or a
# Google file linked as a Doc.
EXACT = {CANVAS, *GOOGLE_TYPES.values()}
# An attachment whose type says it's a canvas. A guess: no live read has shown one yet.
CANVAS_FILE_TYPES = {"canvas", "quip", "application/vnd.slack-docs"}

COLLECTED = "collected"
APPROVED = "approved"
UNREACHABLE = "unreachable"
WITHDRAWN = "withdrawn"
DECLINED = "declined"
HISTORY_ONLY = "history-only"
TAKEN_BACK = "taken-back"
NEW = "new"
NOT_COLLECTED = "not-collected"
# A source in one of these states was opted in once, so leaving config.toml withdraws it.
OPTED_IN = {COLLECTED, APPROVED, UNREACHABLE, WITHDRAWN}
STATE_TEXT = {
    COLLECTED: "Collected.",
    APPROVED: "Listed in config.toml or approved, not collected yet.",
    UNREACHABLE: "Listed in config.toml or approved, but diffdata can't reach it: {reason}.",
    WITHDRAWN: "Withdrawn: collected, listed or approved before, but not now.",
    DECLINED: "Declined: skipped at review, so it isn't asked about again.",
    HISTORY_ONLY: "History only: referenced only from channels or canvases no longer opted in.",
    TAKEN_BACK: "Taken back: every link to it was edited out.",
    NEW: "New: waiting for review. To approve or skip it, run uv run diffdata consent review.",
    NOT_COLLECTED: "Not collected: {reason}.",
}

# https://<workspace>.slack.com/docs/T.../F...
SLACK_CANVAS = re.compile(r"https://[a-z0-9-]+\.slack\.com/docs/T[A-Z0-9]+/(F[A-Z0-9]+)(?=[/?#]|$)")
# https://<workspace>.slack.com/files/U.../F.../<name>, or
# https://files.slack.com/files-pri/T...-F.../<name>
SLACK_FILE = re.compile(
    r"https://(?:[a-z0-9-]+\.slack\.com/files/[UW][A-Z0-9]+/"
    r"|files\.slack\.com/files-(?:pri|tmb)/T[A-Z0-9]+-)(F[A-Z0-9]+)(?=[/?#]|$)"
)
# https://docs.google.com/document/d/<id>/edit, and the same for spreadsheets and presentation.
# Real IDs are far longer than 10, which keeps out a published doc's /d/e/... link.
GOOGLE_DOC = re.compile(
    r"https://docs\.google\.com/(document|spreadsheets|presentation)/(?:u/\d+/)?d/"
    r"([A-Za-z0-9_-]{10,})"
)
# https://drive.google.com/file/d/<id>/view. A folder (/drive/folders/) is an ordinary link.
DRIVE_FILE = re.compile(r"https://drive\.google\.com/(?:u/\d+/)?file/d/([A-Za-z0-9_-]{10,})")
# https://drive.google.com/open?id=<id>, the old shape, which can name a folder as well as a
# file. It counts as a file, so it can be approved, and the fetcher (#52) refuses a folder.
DRIVE_OPEN = re.compile(
    r"https://drive\.google\.com/(?:u/\d+/)?open\?(?:[^#]*&)?id=([A-Za-z0-9_-]{10,})(?=[&#]|$)"
)
# Slack's markup, <address> or <address|text>, which also wraps mentions (<@U...>, <#C...>,
# <!here>). Only these count as markup, so canvas text's own < and >, as in HTML (<br>) or
# "a < b", can't hide a link between them. An address holds no spaces or line breaks. Canvas
# text is markdown: [text](address), or ![text](address) for an image. An address can also
# be written out, and punctuation at its end is the sentence's. A markdown or written-out
# address can hold one level of parentheses, as Wikipedia's often do: .../Topic_(field).
SLACK_LINK = re.compile(r"<((?:[A-Za-z][A-Za-z0-9+.-]*:|[@#!])[^<>|\s]*)(?:\|([^<>\r\n]*))?>")
MARKDOWN_LINK = re.compile(r"!?\[([^\]\n]*)\]\(((?:[^()\s]|\([^()\s]*\))+)\)")
BARE_LINK = re.compile(r"https?://(?:[^\s<>()\[\]|\"'`]|\([^\s<>()\[\]|\"'`]*\))+")
WEB = ("http://", "https://")

# What every source and every place in the log has, in the order written.
SOURCE_FIELDS = (
    "key",
    "type",
    "state",
    "reason",
    "title",
    "link",
    "file_type",
    "first_seen",
    "unreachable",
    "places",
)
PLACE_FIELDS = (
    "place",
    "channel_id",
    "ts",
    "thread_ts",
    "canvas_id",
    "link",
    "who",
    "at",
    "via",
    "latest",
)


@dataclass(frozen=True)
class Found:
    """One reference, before it's merged into the log."""

    key: str
    type: str
    via: str  # link, attachment or tab notice
    link: str | None = None
    title: str | None = None  # the link's text, or the attachment's name
    file_type: str | None = None  # an attachment's type, as Slack gives it


def log_dir(data: Path) -> Path:
    return data / "references"


def unescape(text: str) -> str:
    """Slack writes &, < and > in text as &amp;, &lt; and &gt;."""
    return text.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")


def links(text: str) -> list[tuple[str, str]]:
    """Each web link in a message's or a canvas's text, as (address, link text). The text
    is "" when there's none, or when it only repeats the address."""
    found: list[tuple[str, str]] = []

    def keep(address: str, label: str = "") -> str:
        address, label = unescape(address.strip()), unescape(label.strip())
        if address.lower().startswith(WEB):
            found.append((address, "" if label == address else label))
        return " "  # so a link isn't found again as a written-out address

    text = SLACK_LINK.sub(lambda match: keep(match[1], match[2] or ""), text)
    text = MARKDOWN_LINK.sub(lambda match: keep(match[2], match[1]), text)
    for match in BARE_LINK.finditer(text):
        keep(match[0].rstrip(".,;:!?"))
    return found


def source_of(address: str) -> tuple[str, str]:
    """A web link's source: its key and type."""
    if match := SLACK_CANVAS.match(address):
        return f"slack-file:{match[1]}", CANVAS
    if match := SLACK_FILE.match(address):
        return f"slack-file:{match[1]}", ATTACHMENT
    if match := GOOGLE_DOC.match(address):
        return f"google:{match[2]}", GOOGLE_TYPES[match[1]]
    if match := DRIVE_FILE.match(address) or DRIVE_OPEN.match(address):
        return f"google:{match[1]}", GOOGLE_FILE
    return "url:" + address.partition("#")[0], LINK


def in_text(text: str) -> list[Found]:
    """The sources a message's or a canvas's text links to."""
    return [
        Found(*source_of(address), "link", address, label or None) for address, label in links(text)
    ]


def in_message(record: dict) -> list[Found]:
    """The sources one saved message version references: its links, its attachments, and the
    canvas a Slackbot tab notice names."""
    found = in_text(record["text"] or "")
    for file in record["files"]:
        if not file["id"]:
            continue  # a Files line diffdata couldn't split, so there's no ID to key it by
        kind = CANVAS if file["type"].lower() in CANVAS_FILE_TYPES else ATTACHMENT
        key, name, file_type = f"slack-file:{file['id']}", file["name"], file["type"]
        found.append(
            Found(key, kind, "attachment", title=name or None, file_type=file_type or None)
        )
    for canvas in slack_canvas.tab_notices([record]):
        found.append(Found(f"slack-file:{canvas}", CANVAS, "tab notice"))
    return found


def slack_time(ts: str) -> str:
    return datetime.fromtimestamp(int(ts.split(".")[0]), UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def in_messages(stores: dict[str, list[dict]]) -> Iterator[tuple[Found, dict]]:
    """Each reference in every saved message version, with its place. A place's latest-read
    mark here comes from the store's newest version. It's only a stand-in, for a place new
    to the log whose message the inbox no longer has: `build()` sets it from the inbox."""
    for channel_id, store in sorted(stores.items()):
        newest = {record["ts"]: record for record in store}
        still = {ts: {found.key for found in in_message(record)} for ts, record in newest.items()}
        for record in store:
            ts = record["ts"]
            place = {
                "place": f"message:{channel_id}:{ts}",
                "channel_id": channel_id,
                "ts": ts,
                "thread_ts": record["thread_ts"],
                "canvas_id": None,
                "link": record["permalink"],
                "who": {"id": record["user_id"], "name": record["user_name"]},
                "at": slack_time(ts),
            }
            for found in in_message(record):
                yield found, place | {"via": [found.via], "latest": found.key in still[ts]}


def in_canvases(
    data: Path,
) -> tuple[list[tuple[Found, dict]], dict[str, str], set[str], dict[str, set[str]]]:
    """Each reference in every saved canvas version, with its place; each canvas's title
    from its latest text; the canvases with saved reads; and the sources each canvas's
    latest text links to, by place."""
    found_here: list[tuple[Found, dict]] = []
    titles: dict[str, str] = {}
    read = canvases_read(data)
    current: dict[str, set[str]] = {}
    for folder in sorted(
        p for p in (documents_dir(data) / slack_canvas.SOURCE).glob("*") if p.is_dir()
    ):
        canvas_id = folder.name
        versions, unreadable = slack_canvas.read_versions(folder)
        if unreadable or not versions:
            continue  # the canvas build leaves such a canvas as it was, and so does this
        kept = keep_changes(versions)
        newest = kept[-1][1]
        if (title := slack_canvas.title(newest, canvas_id)) != canvas_id:
            titles[canvas_id] = title
        still = current[f"canvas:{canvas_id}"] = {found.key for found in in_text(newest)}
        for event, text in kept:  # oldest first, so a place's time is its first version's
            place = dict.fromkeys(PLACE_FIELDS) | {
                "place": f"canvas:{canvas_id}",
                "canvas_id": canvas_id,
                "at": event["at"] or event["seen_at"],
            }
            for found in in_text(text):
                found_here.append(
                    (found, place | {"via": [found.via], "latest": found.key in still})
                )
    return found_here, titles, read, current


def canvases_read(data: Path) -> set[str]:
    """The canvases with saved reads."""
    folder = documents_dir(data) / slack_canvas.SOURCE
    return {p.name for p in folder.glob("*") if p.is_dir() and any(p.glob("raw/*/*.json"))}


def google_docs_fetched(data: Path) -> tuple[set[str], dict[str, str]]:
    """Google Docs by key: those whose newest saved fetch holds the doc, and the reason saved
    in those whose newest fetch only says it couldn't be read (COL-7). Reads what
    `diffdata collect google-docs` saved, and fetches nothing."""
    read: set[str] = set()
    reasons: dict[str, str] = {}
    folder = documents_dir(data) / google_doc.SOURCE
    for doc in sorted(folder.glob("*")) if folder.is_dir() else []:
        if not doc.is_dir():
            continue
        fetches, _, _ = google_doc.read_fetches(doc)
        if not fetches:
            continue
        key, newest = f"google:{doc.name}", fetches[-1]
        if "access.json" not in newest.files:
            read.add(key)
            continue
        try:
            reason = (newest.json("access.json") or {}).get("reason")
        except (OSError, UnicodeDecodeError, ValueError, AttributeError):
            reason = None
        reasons[key] = reason if isinstance(reason, str) else "it couldn't be read"
    return read, reasons


def google_docs_got(data: Path) -> set[str]:
    """Google Docs by key that any saved fetch got something from, not only the newest. An
    unfinished fetch, or one with an unreadable fetch.json, doesn't count."""
    return {
        f"google:{doc.name}"
        for doc in (documents_dir(data) / google_doc.SOURCE).glob("*")
        if doc.is_dir()
        for fetch in google_doc.read_fetches(doc)[0]
        if "access.json" not in fetch.files and any(map(DOC_FILE.fullmatch, fetch.files))
    }


def add(log: dict[str, dict], found: Found, place: dict) -> bool:
    """Merge one reference into the log: its source, then its place. True if the source is
    new to the log."""
    entry = log.get(found.key)
    added = entry is None
    if added:
        entry = log[found.key] = dict.fromkeys(SOURCE_FIELDS) | {
            "key": found.key,
            "type": found.type,
            "places": {},
        }
    if found.type in EXACT:
        entry["type"] = found.type
    entry["link"] = entry["link"] or found.link
    entry["title"] = entry["title"] or found.title
    entry["file_type"] = entry["file_type"] or found.file_type
    old = entry["places"].get(place["place"])
    if old is None:
        entry["places"][place["place"]] = place
        return added
    old["via"] = sorted(set(old["via"]) | set(place["via"]))
    if place["thread_ts"] and not old["thread_ts"]:  # a thread read's copy says which thread
        old["thread_ts"], old["link"] = place["thread_ts"], place["link"]
    return added


def state(
    entry: dict, chosen: set[str], read: set[str], got: set[str], decision: str | None, opted_in
) -> tuple[str, str | None]:
    """A source's state, and the reason for one that isn't collected. `chosen`: the keys
    listed in config.toml or approved. `read`: those whose newest fetch holds the source.
    `got`: the Google Docs any fetch got. `decision`: its latest one at review, if any.
    `opted_in` says whether a place is still opted in. A Sheet or Slides file is never NEW
    (#167): it keeps an earlier answer's state, with the reason beside it."""
    if entry["type"] == ATTACHMENT:
        return NOT_COLLECTED, "attachments are never downloaded"
    if entry["type"] == LINK:
        return NOT_COLLECTED, "ordinary links are logged only"
    not_a_doc = entry["type"] in NOT_FETCHED and entry["key"] not in got
    reason = ONLY_DOCS if not_a_doc else None
    if entry["key"] in chosen:
        if entry["key"] in read:
            return COLLECTED, None
        if entry["unreachable"] and not not_a_doc:
            return UNREACHABLE, entry["unreachable"]
        return APPROVED, reason
    if entry["key"] in read or entry["state"] in OPTED_IN or decision == approvals.WITHDRAWN:
        return WITHDRAWN, reason
    if decision == approvals.SKIPPED:
        return DECLINED, reason
    if entry["type"] in NOT_FETCHED:  # even if it was fetched: its answer may be unreadable
        return NOT_COLLECTED, ONLY_DOCS
    places = [place for place in entry["places"].values() if opted_in(place)]
    if not places:
        return HISTORY_ONLY, None
    if not any(place["latest"] for place in places):
        return TAKEN_BACK, None
    return NEW, None


def build(
    config: Config,
    stores: dict[str, list[dict]],
    latest: dict[tuple[str, str], dict],
    channels: dict[str, str],
) -> Counter:
    """Merge every reference in the saved data into the log, then write the log and its view.
    stores: each channel's Slack store, by channel ID. latest: each message's last saved
    read, by (channel ID, ts). channels: channel ID to name. Returns counts only."""
    data = config.data_dir
    path = log_dir(data) / "references.jsonl"
    log = load(path)
    if log is None:
        return Counter(unreadable=1)
    counts: Counter = Counter()
    from_canvases, titles, read, current = in_canvases(data)
    for found, place in [*in_messages(stores), *from_canvases]:
        counts["added"] += add(log, found, place)
    # Each place's mark comes from the latest saved read of its message or canvas, even when
    # no saved version holds the link any more. With no such read, the mark stays as it was.
    for (channel_id, ts), record in latest.items():
        current[f"message:{channel_id}:{ts}"] = {found.key for found in in_message(record)}
    for key, entry in log.items():
        for place_id, place in entry["places"].items():
            if place_id in current:
                place["latest"] = key in current[place_id]

    decisions = approvals.read_decisions(approvals.approvals_file(config))
    if decisions is None:
        # States then count config.toml only, until the file can be read again. Review and
        # withdraw refuse to run meanwhile, so nothing is decided from these states.
        counts["approvals_unreadable"] = 1
    set_states(log, config, channels, read, decisions or {})
    for key, entry in log.items():
        if (canvas := key.removeprefix("slack-file:")) in titles:
            entry["title"] = titles[canvas]  # a read's title is newer than any link's text
        counts["google" if entry["type"].startswith("google") else entry["type"]] += 1
        counts.update(sources=1, places=len(entry["places"]), new=entry["state"] == NEW)

    entries = [
        {field: entry[field] for field in SOURCE_FIELDS}
        | entry
        | {"places": sorted(entry["places"].values(), key=lambda p: (p["at"], p["place"]))}
        for _, entry in sorted(log.items())
    ]
    canvas_titles = {
        entry["key"].removeprefix("slack-file:"): entry["title"]
        for entry in entries
        if entry["type"] == CANVAS and entry["title"]
    } | titles
    try:
        write_log(path, "".join(json.dumps(entry, ensure_ascii=False) + "\n" for entry in entries))
        write_if_changed(log_dir(data) / "references.md", render(entries, channels, canvas_titles))
    except OSError:
        return Counter(failed=1)
    return counts


def set_states(
    log: dict[str, dict],
    config: Config,
    channels: dict[str, str],
    read: set[str],
    decisions: dict[str, str],
) -> None:
    """Each source's type, state and first time seen, from config.toml, the canvases read
    (by ID), the Google Docs fetched and the latest decision on each source at review."""
    listed_canvases = {f"slack-file:{canvas}" for canvas in config.slack_canvases}
    listed = listed_canvases | {f"google:{doc}" for doc in config.google_docs}
    chosen = listed | {key for key, decision in decisions.items() if decision == approvals.APPROVED}
    docs_read, unreachable = google_docs_fetched(config.data_dir)
    got = google_docs_got(config.data_dir)
    read_keys = {f"slack-file:{canvas}" for canvas in read} | docs_read
    canvases = {key.removeprefix("slack-file:") for key in chosen if key.startswith("slack-file:")}

    def opted_in(place: dict) -> bool:
        if place["canvas_id"]:
            return place["canvas_id"] in canvases
        return config.lists_channel(place["channel_id"], channels.get(place["channel_id"], ""))

    for key, entry in log.items():
        if key.startswith("slack-file:") and (key in listed_canvases or key in read_keys):
            entry["type"] = CANVAS
        if key.startswith("google:"):
            entry["unreachable"] = unreachable.get(key)
        entry["state"], entry["reason"] = state(
            entry, chosen, read_keys, got, decisions.get(key), opted_in
        )
        entry["first_seen"] = min(place["at"] for place in entry["places"].values())


def log_now(
    config: Config, decisions: dict[str, str], channels: dict[str, str]
) -> dict[str, dict] | None:
    """The log by key, with each source's state as the next build would set it from
    config.toml, the canvases read and these decisions. None if diffdata can't read the
    log. Writes nothing."""
    log = load(log_dir(config.data_dir) / "references.jsonl")
    if log is not None:
        set_states(log, config, channels, canvases_read(config.data_dir), decisions)
    return log


def readable(entry) -> bool:
    """Whether a log line has what the build relies on."""
    return (
        isinstance(entry, dict)
        and set(SOURCE_FIELDS) <= entry.keys()
        and isinstance(entry["key"], str)
        and entry["type"] in GROUPS
        and all(
            isinstance(entry[name], str | None)
            for name in (
                "state",
                "reason",
                "title",
                "link",
                "file_type",
                "first_seen",
                "unreachable",
            )
        )
        and isinstance(entry["places"], list)
        and entry["places"] != []  # every source was found somewhere
        and all(
            isinstance(place, dict)
            and set(PLACE_FIELDS) <= place.keys()
            and isinstance(place["place"], str)
            and isinstance(place["at"], str)
            and isinstance(place["via"], list)
            and all(isinstance(via, str) for via in place["via"])
            and isinstance(place["who"], dict | None)
            and isinstance(place["latest"], bool)
            and all(
                isinstance(place[name], str | None)
                for name in ("channel_id", "canvas_id", "thread_ts", "ts", "link")
            )
            for place in entry["places"]
        )
    )


def load(path: Path) -> dict[str, dict] | None:
    """The log's sources by key, each with its places by place. Empty if there's no log yet,
    and None if diffdata can't read it, so it's never overwritten."""
    if not path.exists():
        return {}
    log: dict[str, dict] = {}
    try:
        # Only \n ends a line: splitlines() would also split a title at a character such
        # as U+2028, which JSON written with ensure_ascii=False keeps as it is.
        for line in path.read_text(encoding="utf-8").split("\n"):
            if not line.strip():
                continue
            entry = json.loads(line)
            if not readable(entry) or entry["key"] in log:
                return None
            log[entry["key"]] = entry | {
                "places": {place["place"]: place for place in entry["places"]}
            }
    # TypeError: a field of the wrong kind that readable() looks up before checking it,
    # such as "type": [].
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, TypeError):
        return None
    return log


def write_log(path: Path, text: str) -> None:
    """Write the log through a temporary file, so a write cut short leaves the old log whole."""
    body = text.encode("utf-8")
    if path.is_file() and path.read_bytes() == body:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(dir=path.parent, prefix=".saving-")
    try:
        with os.fdopen(handle, "wb") as f:
            f.write(body)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def one_line(text: str) -> str:
    """Line breaks and runs of spaces become one space, so a title can't start a new line."""
    return " ".join(str(text).split())


def shown_state(entry: dict) -> str:
    """The state references.md shows: a Sheet or Slides file that was listed or answered
    about keeps that state in the log, but isn't collected (#167)."""
    return NOT_COLLECTED if entry["reason"] == ONLY_DOCS else entry["state"]


def state_text(entry: dict) -> str:
    shown = shown_state(entry)
    text = STATE_TEXT[shown].format(reason=entry["reason"])
    return text if shown == entry["state"] else f"{text} Recorded as {entry['state']}."


def render(entries: list[dict], channels: dict[str, str], canvas_titles: dict[str, str]) -> str:
    """references.md: a summary, then each type's sources, oldest first."""
    groups = {kind: [entry for entry in entries if entry["type"] == kind] for kind in GROUPS}
    lines = [
        "---",
        "source: slack",
        f"sources: {len(entries)}",
        f"places: {sum(len(entry['places']) for entry in entries)}",
        f"tool: diffdata {__version__}",
        "---",
        "",
        "# References",
        "",
        "Every source the saved Slack data points to, once each, with every place it was "
        "referenced. diffdata builds this from data already saved, and fetches nothing here. "
        '"Edited out" means the latest saved read of that message or canvas no longer has '
        "the link.",
        "",
    ]
    for kind, group in groups.items():
        if group:
            states = Counter(shown_state(entry) for entry in group)
            listed = ", ".join(
                f"{states[name]} {name.replace('-', ' ')}" for name in STATE_TEXT if states[name]
            )
            lines.append(f"- {GROUPS[kind]}: {len(group)} ({listed})")
    for kind, group in groups.items():
        if not group:
            continue
        lines += ["", f"## {GROUPS[kind]}"]
        for entry in sorted(group, key=lambda e: (e["first_seen"], e["key"])):
            lines += [
                "",
                f"### {one_line(entry['title'] or entry['link'] or entry['key'])}",
                "",
                state_text(entry),
                "",
                f"- Key: `{entry['key']}`",
            ]
            if entry["link"]:
                lines.append(f"- Link: {entry['link']}")
            if entry["file_type"]:
                lines.append(f"- File type: {one_line(entry['file_type'])}")
            lines.append("- Referenced from:")
            lines += [f"  - {where(place, channels, canvas_titles)}" for place in entry["places"]]
    return "\n".join(lines) + "\n"


def where(place: dict, channels: dict[str, str], canvas_titles: dict[str, str]) -> str:
    """One place, on one line: when, where, who, how, and a link to the message."""
    if place["canvas_id"]:
        canvas = place["canvas_id"]
        parts = [stamp(place["at"]), f'canvas "{one_line(canvas_titles.get(canvas, canvas))}"']
    else:
        who = place["who"] or {}
        parts = [
            stamp(place["at"]),
            f"#{channels.get(place['channel_id'], place['channel_id'])}",
            one_line(who.get("name") or who.get("id") or "someone"),
        ]
    parts.append(", ".join(place["via"]))
    if place["link"]:
        parts.append(f"[message]({place['link']})")
    if not place["latest"]:
        parts.append("edited out")
    return " · ".join(parts)
