"""`diffdata push` (STO-1, STO-2, STO-3, STO-9, STO-11): send the scrubbed copies the last
scrub passed to the team's folder in the store, and nothing else.

What to send comes only from `scrubbed/manifest.json`'s list of passed copies: an allow-list.
Nothing else in the data folder is ever read for sending, so the raw data, `private/` and
`slack/left_out.json` stay on this computer, and so would a private file added later.

Every check runs before the store is opened, so a refusal sends nothing:
  - an incomplete or wrong [store] section in config.toml
  - a setting in the environment that would send the copies somewhere other than Google
  - a scrub or another push running, or a scrub cut short
  - no scrubbed/ folder or manifest, or a manifest not exactly in the shape a scrub writes
  - scrubbed/ being a link, holding a link or a hard-linked file, or not being a folder
  - a canvas or Google Doc copy whose source isn't listed in config.toml or approved at review
    now (CON-3): it may have been withdrawn since the scrub, or the approvals file can't be read
  - a Google Doc copy that isn't exactly what a scrub makes from the doc now (#147): the doc's
    clean copy and events.jsonl are read for this check, never sent
  - a canvas or doc copy whose header isn't one a scrub writes, or names another canvas or doc
  - a listed copy that isn't a name a scrub makes, that's missing, a link or hard-linked, that
    the manifest also lists as held back, whose content changed since the scrub, or in which
    the scrub's last check, run again here, finds a name, a Slack ID, an email, a secret, a
    meeting link or a phone number

A Google Doc's edit history (#175) is checked the same way. The push also works out again
whether histories may be sent: it fetches the team's opt-out list again first, and asks the
scrub's own rules (joins_known_to() and make_copy()), never anything in the manifest. One that
isn't allowed now isn't sent, and the other copies still go. If the fetched list has someone new
on it, the check that the same people are left out stops the whole push.

Each canvas or doc is checked again just before its copy is sent, so one withdrawn while the
push runs isn't sent.

The push holds the scrub's lock throughout, so no scrub can replace the copies while they're
checked and sent.

In the store, each copy goes to
    <folder>/<part>/<producer>/<project>/<source type>/<date>/<ID>.<first 16 of its SHA-256>.md
(STO-2), where <part> is "not-approved" or "approved", so consumers can be given the approved
part only. Copies not approved for release are refused unless [store]'s send_not_approved is
"yes". Identical content gets the same name and is skipped; changed content gets a new name,
beside the old one. Every add is create-only, so nothing is ever overwritten (STO-3, STO-9).
A history's source type is "google-doc-history", so histories can be found and removed.
Each push then adds a record of what it sent, <prefix>/pushes/<time>-<random>.json, and keeps
the same record in the data folder's pushes/, even when it stops partway.

It signs in with the team's upload-only service account key, store-key.json next to
config.toml, refused if it's missing, isn't a key, or sits in a git repository or a synced
folder. The key's contents are never printed.

Reports give counts. An error names a copy only by its place in the manifest.
"""

import hashlib
import json
import os
import re
import stat
import uuid
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path

from diffdata import __version__
from diffdata.common.config import Config, ConfigError, load_config, read_team_opted_out
from diffdata.common.paths import find_git_root, synced_by
from diffdata.discover import team_optouts
from diffdata.discover.slack_inbox import applied_stamp
from diffdata.scrub import docs
from diffdata.scrub.people import PEOPLE_FILE, People, PeopleError, nfc, read_people
from diffdata.scrub.run import (
    CHANNEL_LINE,
    IN_PROGRESS,
    LOCK,
    PRIVATE,
    SCRUBBED,
    OptedIn,
    ScrubError,
    is_link,
    joins_known_to,
    make_copy,
    opted_in,
    read_comments,
    saved_left_out,
    sources,
    write_file,
)
from diffdata.scrub.secrets import RulesError, rules
from diffdata.scrub.text import CHECKS, Scrubber
from diffdata.store.backend import SignInError, Store, StoreError

MANIFEST = "manifest.json"
BACKENDS = ("gcs",)
# A folder, producer or project is one plain path segment.
SEGMENT = re.compile(r"[A-Za-z0-9_-]{1,64}")
# Google Cloud Storage's bucket names: lowercase letters, digits, dots, - and _, starting and
# ending with a letter or digit. bucket_name() checks the lengths.
BUCKET = re.compile(r"[a-z0-9](?:[a-z0-9._-]*[a-z0-9])?")
# The copies a scrub makes (scrub/run.py), and nothing else.
SLACK_COPY = re.compile(r"slack/export/(?P<id>[A-Z0-9]+)/(?P<date>\d{4}-\d{2}-\d{2})\.md")
CANVAS_COPY = re.compile(r"documents/current/slack-canvas_(?P<id>[A-Z0-9]+)\.md")
# A Google Doc's current version and its comments (#147).
DOC_COPY = re.compile(r"documents/current/google-doc_(?P<id>[A-Za-z0-9_-]{20,})\.md")
COMMENTS_COPY = re.compile(r"documents/comments/google-doc_(?P<id>[A-Za-z0-9_-]{20,})\.md")
# Its edit history (#175).
HISTORY_COPY = re.compile(r"documents/history/google-doc_(?P<id>[A-Za-z0-9_-]{20,})\.md")
# Each document copy's shape and the source a manifest gives it.
DOCUMENT_COPIES = {
    "slack-canvas": CANVAS_COPY,
    "google-doc": DOC_COPY,
    "google-doc-comments": COMMENTS_COPY,
    "google-doc-history": HISTORY_COPY,
}
SHA256 = re.compile(r"[0-9a-f]{64}")
# A manifest, and each entry in it, has exactly the fields a scrub writes.
MANIFEST_FIELDS = {"tool", "approved_for_release", "note", "opt_out_stamp", "copies", "held_back"}
COPY_FIELDS = {"source", "id", "path", "sha256", "checks", "flags"}
HELD_FIELDS = {"source", "id", "why"}
# Each source's IDs, as a scrub writes them.
HELD_IDS = {
    "slack": re.compile(r"[A-Z0-9]+/\d{4}-\d{2}-\d{2}"),
    "slack-canvas": re.compile(r"[A-Z0-9]+"),
    "google-doc": re.compile(r"[A-Za-z0-9_-]{20,}"),
    "google-doc-comments": re.compile(r"[A-Za-z0-9_-]{20,}"),
    "google-doc-history": re.compile(r"[A-Za-z0-9_-]{20,}"),
}
IP_ADDRESS = re.compile(r"\d{1,3}(?:\.\d{1,3}){3}")
# A canvas or doc copy's date is the day it last changed, from its header.
LAST_CHANGED = re.compile(r"^last_changed: (\d{4}-\d{2}-\d{2})", re.MULTILINE)
MARKDOWN = "text/markdown; charset=utf-8"
APPROVED, NOT_APPROVED = "approved", "not-approved"
# The team's upload-only service account key, next to config.toml (normally ~/.diffdata/).
# A fixed name, so Claude's deny rules can name it exactly.
KEY_NAME = "store-key.json"
KEY_SHOWN = f"~/.diffdata/{KEY_NAME}"
# The push records this computer keeps, under the data folder.
LOCAL_PUSHES = "pushes"
# Where a key may send its signed sign-in request: Google's own, and nowhere else.
TOKEN_URI = "https://oauth2.googleapis.com/token"
UNIVERSE = "googleapis.com"
NOTHING_SENT = "Nothing was sent."
# Settings Google's library reads that would send the copies somewhere other than Google.
REDIRECTS = ("STORAGE_EMULATOR_HOST", "GOOGLE_CLOUD_UNIVERSE_DOMAIN")


class PushError(Exception):
    """The push can't go ahead, or stopped. The message names no person and quotes no text."""


@dataclass(frozen=True)
class Settings:
    backend: str
    bucket: str
    folder: str
    producer: str
    project: str

    def prefix(self, approved: bool) -> str:
        """Where this producer's copies go. Approved and not-approved copies go under
        different parts of the team folder, so a consumer can be given the approved part
        only: Cloud Storage can't enforce a label inside a file."""
        return (
            f"{self.folder}/{APPROVED if approved else NOT_APPROVED}/{self.producer}/{self.project}"
        )


@dataclass(frozen=True)
class Upload:
    copy: dict  # the manifest's entry
    name: str  # where it goes in the store
    data: bytes


def bucket_name(name: str) -> bool:
    """Whether `name` follows Google Cloud Storage's naming rules for a bucket."""
    if not BUCKET.fullmatch(name) or name.startswith("goog") or "google" in name:
        return False
    if IP_ADDRESS.fullmatch(name):
        return False
    if "." in name:
        return len(name) <= 222 and all(1 <= len(part) <= 63 for part in name.split("."))
    return 3 <= len(name) <= 63


def settings(config: Config) -> Settings:
    """[store] from config.toml, checked. Anything missing or wrong stops the push before it
    signs in, naming the setting but never quoting its value."""
    found = Settings(
        config.store_backend,
        config.store_bucket,
        config.store_folder,
        config.store_producer,
        config.store_project,
    )
    # Not config.path: it holds the computer's user name, and the output may be shared.
    where = "under [store] in config.toml"
    missing = [key for key, value in vars(found).items() if not value.strip()]
    if missing:
        raise PushError(
            f"{', '.join(missing)} {where} {'is' if len(missing) == 1 else 'are'} empty. The "
            f"project team gives you these; see config.example.toml. {NOTHING_SENT}"
        )
    if found.backend not in BACKENDS:
        raise PushError(f'backend {where} must be "gcs", the pilot store. {NOTHING_SENT}')
    if not bucket_name(found.bucket):
        raise PushError(
            f"bucket {where} isn't a Google Cloud Storage bucket name: 3 to 63 lowercase "
            f"letters, digits, - and _, or dotted parts of up to 63 each, with no spaces. "
            f"{NOTHING_SENT}"
        )
    for key in ("folder", "producer", "project"):
        if not SEGMENT.fullmatch(getattr(found, key)):
            raise PushError(
                f"{key} {where} must be one plain name: letters, digits, - and _ only, with no "
                f"/ or spaces. {NOTHING_SENT}"
            )
    if config.store_send_not_approved not in ("", "yes", "no"):
        raise PushError(f'send_not_approved {where} must be "yes" or "no". {NOTHING_SENT}')
    return found


def key_path(config: Config) -> Path:
    """Where the team's store key is: next to config.toml."""
    home = config.path.parent if config.path else Path.home() / ".diffdata"
    return home / KEY_NAME


def read_key(path: Path) -> dict:
    """The team's service account key, checked. Its contents are never printed or sent
    anywhere but to Google's library, not even in an error."""
    for candidate in (path.absolute(), path.resolve()):
        if find_git_root(candidate.parent) is not None or synced_by(candidate) is not None:
            raise PushError(
                "The store key is inside a git repository or a synced folder, where it could be "
                "shared by mistake. Move it to ~/.diffdata/, outside any repository or synced "
                f"folder. {NOTHING_SENT}"
            )
    if not path.is_file() and not is_link(path):
        raise PushError(
            f"There's no store key at {KEY_SHOWN}. Save the key file the project team sent you "
            f"there, next to config.toml, then run again. {NOTHING_SENT}"
        )
    not_a_key = (
        f"{KEY_SHOWN} isn't a Google service account key. Ask the project team for a new one. "
        f"{NOTHING_SENT}"
    )
    # One plain file with no second hard link, so it can't also sit in a repository.
    raw = read_plain(path.parent, path.name)
    if raw is None:
        raise PushError(
            f"{KEY_SHOWN} is a link, has a second hard link, or isn't a plain file, so it could "
            f"be shared by mistake. Save the key there as a plain file. {NOTHING_SENT}"
        )
    try:
        info = json.loads(raw.decode("utf-8")) if len(raw) < 64_000 else None
    except (UnicodeDecodeError, ValueError):
        raise PushError(not_a_key) from None
    return check_key_info(info)


def check_key_info(info) -> dict:
    """The key's contents, checked: a service account key that signs in only with Google.
    Used by read_key() and by setup, for the key in a team file. Never shows the contents."""
    not_a_key = (
        f"{KEY_SHOWN} isn't a Google service account key. Ask the project team for a new one. "
        f"{NOTHING_SENT}"
    )
    if not (
        isinstance(info, dict)
        and info.get("type") == "service_account"
        and all(isinstance(info.get(k), str) and info[k] for k in ("private_key", "client_email"))
    ):
        raise PushError(not_a_key)
    # The key says where its signed sign-in request goes. Only Google's own address will do,
    # or the request, which can stand in for the key for an hour, could go anywhere.
    if (
        info.get("token_uri", TOKEN_URI) != TOKEN_URI
        or info.get("universe_domain", UNIVERSE) != UNIVERSE
    ):
        raise PushError(
            f"{KEY_SHOWN} would sign in somewhere other than Google. Ask the project team for a "
            f"new key. {NOTHING_SENT}"
        )
    return info


def check_environment() -> None:
    """Stop if a setting in the environment would send the copies somewhere other than Google.
    Names the setting, which holds no data, and never its value."""
    for name in REDIRECTS:
        if os.environ.get(name):
            raise PushError(
                f"{name} is set in your environment, which would send the copies somewhere "
                f"other than Google Cloud Storage. Unset it, then push again. {NOTHING_SENT}"
            )


@contextmanager
def holding_lock(data: Path) -> Iterator[None]:
    """Hold the scrub's own lock for the whole push, so no scrub can start, and replace the
    copies, while they're being checked and sent."""
    private = data / PRIVATE
    if is_link(private) or not private.is_dir():
        raise PushError(
            f"There are no scrubbed copies yet. Run uv run diffdata scrub first. {NOTHING_SENT}"
        )
    try:
        (private / LOCK).touch(exist_ok=False)
    except FileExistsError:
        raise PushError(
            f"A scrub or another push is running, or a scrub stopped without finishing "
            f"({PRIVATE}/{LOCK} is in your data folder). Let it finish. If neither is running, "
            f"delete {PRIVATE}/{LOCK}, run uv run diffdata scrub again, then push. {NOTHING_SENT}"
        ) from None
    try:
        yield
    finally:
        (private / LOCK).unlink(missing_ok=True)


def read_plain(root: Path, relative: str) -> bytes | None:
    """The bytes of `relative` under `root`, or None if it's missing or isn't one plain file.
    No folder on the way may be a link, the file is opened without following a link, and a
    file with a second hard link is refused, since that link could be to a private file."""
    path = root
    for part in ["", *relative.split("/")]:
        path = path / part if part else path
        if is_link(path):
            return None
    # Without following a link, and without waiting: a named pipe would otherwise hang here.
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    flags |= getattr(os, "O_BINARY", 0)
    try:
        handle = os.open(path, flags)
    except OSError:
        return None
    with os.fdopen(handle, "rb") as file:
        info = os.fstat(file.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            return None
        return file.read()


def unsafe_entry(folder: Path) -> bool:
    """Whether `folder` holds a link, a file with a second hard link, or anything that's
    neither a folder nor a plain file (a named pipe, say), at any depth."""
    with os.scandir(folder) as entries:
        for entry in entries:
            if entry.is_symlink() or entry.is_junction():
                return True
            if entry.is_dir(follow_symlinks=False):
                if unsafe_entry(Path(entry.path)):
                    return True
                continue
            # os.stat, not entry.stat: on Windows a DirEntry's st_nlink is always 0.
            info = os.stat(entry.path, follow_symlinks=False)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                return True
    return False


def no_repeats(pairs: list[tuple[str, object]]) -> dict:
    """A JSON object, refusing a key given twice: a second held_back list could hide the first."""
    found = dict(pairs)
    if len(found) != len(pairs):
        raise ValueError("a key is repeated")
    return found


def read_manifest(data: Path, answered: str | None = None) -> dict:
    """The last scrub's manifest, if it's exactly in the shape a scrub writes. Anything else
    stops. With `answered`, these exact bytes must be the manifest the producer typed push
    for (#128, must-refuse 3)."""
    if (data / IN_PROGRESS).exists() or is_link(data / IN_PROGRESS):
        raise PushError(
            f"A scrub stopped without finishing ({IN_PROGRESS}/ is in your data folder). Run uv "
            f"run diffdata scrub again, then push. {NOTHING_SENT}"
        )
    scrubbed = data / SCRUBBED
    if is_link(scrubbed) or (scrubbed.exists() and not scrubbed.is_dir()):
        raise PushError(
            f"{SCRUBBED}/ in your data folder is a link or isn't a folder. {NOTHING_SENT}"
        )
    if not scrubbed.is_dir():
        raise PushError(
            f"There are no scrubbed copies yet. Run uv run diffdata scrub first. {NOTHING_SENT}"
        )
    if unsafe_entry(scrubbed):
        raise PushError(
            f"{SCRUBBED}/ in your data folder holds a link, or something that isn't a plain file, "
            f"which could send a file from somewhere else. Run uv run diffdata scrub again to "
            f"rebuild it. {NOTHING_SENT}"
        )
    broken = (
        f"{SCRUBBED}/{MANIFEST} is missing or isn't in the shape a scrub writes. Run uv run "
        f"diffdata scrub again. {NOTHING_SENT}"
    )
    raw = read_plain(scrubbed, MANIFEST)
    if raw is None:
        raise PushError(broken)
    if answered is not None and hashlib.sha256(raw).hexdigest() != answered:
        raise PushError(
            "The scrubbed copies changed after you typed push, so they need your OK again. "
            f"Run uv run diffdata export again. {NOTHING_SENT}"
        )
    try:
        manifest = json.loads(raw.decode("utf-8"), object_pairs_hook=no_repeats)
    except (UnicodeDecodeError, ValueError):  # JSONDecodeError is a ValueError
        raise PushError(broken) from None
    if not (
        isinstance(manifest, dict)
        and manifest.keys() == MANIFEST_FIELDS
        and all(isinstance(manifest[k], str) for k in ("tool", "note", "opt_out_stamp"))
        and isinstance(manifest["copies"], list)
        and isinstance(manifest["held_back"], list)
        # Every scrub so far marks its copies not approved, until what "approved" means is
        # settled (#117 point 4, #127). Until then, nothing else is right.
        and manifest["approved_for_release"] is False
        and all(isinstance(c, dict) for c in manifest["copies"] + manifest["held_back"])
    ):
        raise PushError(broken)
    for held in manifest["held_back"]:
        if not (
            held.keys() == HELD_FIELDS
            and all(isinstance(held[k], str) for k in HELD_FIELDS)
            and held["source"] in HELD_IDS
            and HELD_IDS[held["source"]].fullmatch(held["id"])
        ):
            raise PushError(broken)
    for copy in manifest["copies"]:
        if not (
            copy.keys() == COPY_FIELDS
            and all(isinstance(copy[k], str) for k in ("source", "id", "path", "sha256"))
            # The checks go into the push record, and a scrub runs them all.
            and copy["checks"] == list(CHECKS)
            and isinstance(copy["flags"], int)
            and not isinstance(copy["flags"], bool)
            and copy["flags"] >= 0
            and SHA256.fullmatch(copy["sha256"])
        ):
            raise PushError(broken)
    return manifest


def object_name(prefix: str, copy: dict, text: str) -> str | None:
    """Where a copy goes in the store, or None if a document copy's header has no date."""
    path, digest = copy["path"], copy["sha256"][:16]
    if slack := SLACK_COPY.fullmatch(path):
        return f"{prefix}/slack/{slack['date']}/{slack['id']}.{digest}.md"
    changed = LAST_CHANGED.search(text.partition("\n---\n")[0])
    if changed is None:
        return None
    if canvas := CANVAS_COPY.fullmatch(path):
        return f"{prefix}/slack-canvas/{changed[1]}/{canvas['id']}.{digest}.md"
    if doc := DOC_COPY.fullmatch(path):
        return f"{prefix}/google-doc/{changed[1]}/{doc['id']}.{digest}.md"
    if history := HISTORY_COPY.fullmatch(path):
        return f"{prefix}/google-doc-history/{changed[1]}/{history['id']}.{digest}.md"
    comments = COMMENTS_COPY.fullmatch(path)
    return f"{prefix}/google-doc/{changed[1]}/{comments['id']}.comments.{digest}.md"


def last_check(data: Path) -> tuple[People, Scrubber]:
    """The scrub's last check, with the people list on this computer. Push runs it again on
    every copy, so a file put in scrubbed/ by hand, with a manifest entry to match, still can't
    send a name, a Slack ID, an email, a secret, a meeting link or a phone number."""
    try:
        rules()  # the scrub's secret rules, checked against their pinned copy
    except RulesError:
        raise PushError(
            "The scrub's secret rules file (diffdata/scrub/rules/gitleaks.toml) is missing or "
            "changed, so the copies can't be checked again before sending. Restore it from the "
            f"repository, or reinstall with uv sync, and run again. {NOTHING_SENT}"
        ) from None
    try:
        people = read_people(data / PEOPLE_FILE)
    except (OSError, PeopleError):
        raise PushError(
            f"{PEOPLE_FILE} in your data folder is missing or can't be read, so the copies "
            f"can't be checked again before sending. Run uv run diffdata scrub again. "
            f"{NOTHING_SENT}"
        ) from None
    return people, Scrubber(people)


def still_scrubbed(text: str, scrubber: Scrubber, document: bool) -> bool:
    """Whether scrubbing a copy again leaves it as it is and the last check finds nothing. A
    document's title and body are checked on their own, as the scrub makes them; a header that
    isn't one a scrub writes fails."""
    if document:
        header = docs.split(text)
        fields = docs.fields_text(header) if header is not None else None
        if fields is None:
            return False
        parts = [fields]
    else:
        parts = [text]
    return not any(scrubber.leftovers(part) or scrubber.scrub(part)[0] != nfc(part)
                   for part in parts)  # fmt: skip


def plan(
    config: Config,
    found: Settings,
    expected: str,
    opted: OptedIn,
    answered: str | None = None,
    joins_known: datetime | None = None,
) -> tuple[dict, list[Upload], int, int]:
    """Every check on the copies, before anything is sent. `expected` is the left-out stamp
    worked out from config.toml and the saved data now (scrub/run.py), and `opted` what's
    opted in now. `joins_known` is joins_known_to()'s, worked out now. Returns the manifest,
    what to send, how many document copies were left out for having no date, and how many
    histories the rules hold back now, though the scrub passed them. A copy is named by its
    place in the manifest, never by its path: the manifest could have been edited."""
    data = config.data_dir
    manifest = read_manifest(data, answered)
    prefix = found.prefix(manifest["approved_for_release"])
    if not (manifest["opt_out_stamp"] == applied_stamp(data) == expected):
        # The copies were made leaving out different people than config.toml and the saved
        # joins leave out now, or than the last build applied: they could hold someone who
        # opted out or joined a channel after its notice (#118).
        raise PushError(
            "slack_opted_out or slack_notices in config.toml has changed since these copies "
            "were made, or a new export or join has been saved since then. Run uv run diffdata "
            f"discover slack build, then uv run diffdata scrub, then push. {NOTHING_SENT}"
        )
    scrubbed = data / SCRUBBED
    held = {(h["source"], h["id"]) for h in manifest["held_back"]}
    people, scrubber = last_check(data) if manifest["copies"] else (None, None)
    # A doc's copies must be exactly what a scrub makes from the doc now (#147), so a comment
    # whose author opted out since, or a copy made by hand, can't go.
    found_sources = sources(config, opted)[0]
    twice = {s.copy for s in found_sources if [t.copy for t in found_sources].count(s.copy) > 1}
    originals = {(s.kind, s.id): s for s in found_sources if s.copy not in twice}
    rows = read_comments(data, found_sources)
    if people is not None:
        # A commenter on any opted-in doc that the people list doesn't have yet: a scrub now
        # would add them and replace their name in every copy, so these copies are stale.
        owners = docs.whole_names(people)
        gone = docs.opted_out_names(people, set(config.slack_opted_out))
        new = {
            name
            for doc_rows in rows.values()
            for row in doc_rows or []
            if (name := docs.author_name(row)) is not None
            and docs.has_letter(name)
            and docs.key(name) not in owners
            and docs.key(name) not in gone
        }
        if new:
            raise PushError(
                "A Google Doc has a commenter the people list doesn't have yet, so a scrub now "
                "would replace their name in the copies. Run uv run diffdata scrub again, then "
                f"push. {NOTHING_SENT}"
            )
    uploads, seen, undated, held_now = [], set(), 0, 0
    for number, copy in enumerate(manifest["copies"], start=1):
        which = f"Copy {number} in {SCRUBBED}/{MANIFEST}"
        path = copy["path"]
        slack = SLACK_COPY.fullmatch(path)
        document = (
            DOCUMENT_COPIES[copy["source"]].fullmatch(path)
            if copy["source"] in DOCUMENT_COPIES
            else None
        )
        made = (
            slack and copy["source"] == "slack" and copy["id"] == f"{slack['id']}/{slack['date']}"
        ) or (document and copy["id"] == document["id"])
        if not made:
            raise PushError(
                f"{which} isn't one a scrub makes. Run uv run diffdata scrub again. {NOTHING_SENT}"
            )
        mine = opted.canvases if copy["source"] == "slack-canvas" else opted.docs
        if document and copy["id"] not in mine:
            # Withdrawn since the scrub, or the approvals file can't be read now (CON-3).
            raise PushError(
                f"{which} is from a canvas or Google Doc that isn't listed in config.toml or "
                "approved at review now: it may have been withdrawn since the scrub, or the "
                "approvals file next to config.toml can't be read. Run uv run diffdata scrub "
                f"again, then push. {NOTHING_SENT}"
            )
        if path in seen or (copy["source"], copy["id"]) in held:
            raise PushError(
                f"{which} is listed twice, or as both passed and held back. Run uv run diffdata "
                f"scrub again. {NOTHING_SENT}"
            )
        seen.add(path)
        made_now = None
        if copy["source"] in (docs.SOURCE, docs.COMMENTS, docs.HISTORY):
            source = originals.get((copy["source"], copy["id"]))
            if source is not None:
                opted_out = set(config.slack_opted_out)
                made_now = make_copy(source, data, people, scrubber, opted_out, rows, joins_known)[
                    0
                ]
            if made_now is None and copy["source"] == docs.HISTORY:
                held_now += 1
                continue
        content = read_plain(scrubbed, path)
        if content is None:
            raise PushError(f"{which} is missing or isn't a plain file. {NOTHING_SENT}")
        if hashlib.sha256(content).hexdigest() != copy["sha256"]:
            raise PushError(
                f"{which} changed after the scrub, so it may not be scrubbed any more. Run uv "
                f"run diffdata scrub again. {NOTHING_SENT}"
            )
        try:
            text = content.decode("utf-8")
        except UnicodeDecodeError:
            raise PushError(f"{which} isn't UTF-8 text. {NOTHING_SENT}") from None
        if not still_scrubbed(text, scrubber, copy["source"] in DOCUMENT_COPIES):
            # A scrubbed copy is left as it is by scrubbing it again. Anything the scrub
            # would still change, such as a mention it doesn't know, means it isn't one.
            raise PushError(
                f"{which} still holds something the scrub replaces, such as a name, a Slack ID, "
                f"an email, a mention, a secret, a meeting link or a phone number, so it isn't a "
                f"scrubbed copy. Run uv run diffdata scrub again. {NOTHING_SENT}"
            )
        if slack:
            channel = CHANNEL_LINE.search(text.partition("\n---\n")[0])
            if channel is None or channel[1] != slack["id"]:
                raise PushError(
                    f"{which} has a header that doesn't name its channel. Run uv run diffdata "
                    f"scrub again. {NOTHING_SENT}"
                )
        else:
            header = docs.split(text)
            if header is None or not docs.names_itself(header, copy["source"], copy["id"]):
                raise PushError(
                    f"{which} has a header that doesn't name its canvas or doc. Run uv run "
                    f"diffdata scrub again. {NOTHING_SENT}"
                )
        if copy["source"] in (docs.SOURCE, docs.COMMENTS, docs.HISTORY) and made_now != text:
            raise PushError(
                f"{which} isn't what a scrub makes from its doc now: the doc, its comments, "
                f"the people list or slack_opted_out may have changed since. Run uv run "
                f"diffdata scrub again, then push. {NOTHING_SENT}"
            )
        name = object_name(prefix, copy, text)
        if name is None:
            undated += 1
            continue
        uploads.append(Upload(copy, name, content))
    return manifest, uploads, undated, held_now


def still_opted_in(config: Config, copy: dict) -> bool:
    """Whether a copy's canvas or doc is listed in config.toml, read again now, or approved
    now. A Slack day is always. A config.toml that can't be read again counts as no."""
    if copy["source"] not in DOCUMENT_COPIES:
        return True
    if config.path is not None and config.path.is_file():
        try:
            config = load_config(config.path)
        except ConfigError:
            return False
    opted = opted_in(config)
    return copy["id"] in (opted.canvases if copy["source"] == "slack-canvas" else opted.docs)


def open_gcs(bucket: str, key: dict) -> Store:
    from diffdata.store.gcs import GCSStore  # only here, so push's tests never load it

    return GCSStore(bucket, key)


def check_local_records(data: Path) -> None:
    """The data folder's pushes/ folder must be a plain folder, so a record can't be written
    through a link to somewhere else."""
    folder = data / LOCAL_PUSHES
    if (
        is_link(folder)
        or (folder.exists() and not folder.is_dir())
        or (folder.is_dir() and find_git_root(folder) is not None)
    ):
        raise PushError(
            f"{LOCAL_PUSHES}/ in your data folder is a link, isn't a folder, or is inside a git "
            f"repository, so this push couldn't keep its record there. {NOTHING_SENT}"
        )


def stopped(e: Exception) -> str:
    """What to say about an error from the store, true however far the push got."""
    if not isinstance(e, StoreError):
        # Its message could quote anything, so only its type is shown.
        return f"The upload stopped on an unexpected {type(e).__name__}."
    said = str(e)
    if isinstance(e, SignInError):  # its "Nothing was sent." isn't true partway
        said = said.removesuffix(" Nothing was sent.")
    return said


class Report(str):
    """The push's report. `complete` is True when every passed copy was sent (or was in the
    store already), apart from edit histories held back at the push, which the report counts
    and which don't make a push incomplete (#175): only then does `diffdata push` offer
    clean-history (#150, D8). `short` is what `diffdata export` shows instead: it also has
    every copy not sent, and the label (#172, must-refuse 1 and 2)."""

    complete: bool = False
    short: str = ""


def manifest_digest(data: Path) -> str | None:
    """The scrub's manifest, as a hash: it names this scrub, with each copy's hash in it. None
    if there's no manifest."""
    try:
        return hashlib.sha256((data / SCRUBBED / MANIFEST).read_bytes()).hexdigest()
    except OSError:
        return None


def push(
    config: Config,
    opener: Callable[[str, dict], Store] | None = None,
    answered: str | None = None,
) -> Report:
    """Send every passed copy, create-only, then the push record. Returns the report.
    `answered` is the manifest_digest() the producer typed push for in `diffdata export`
    (#128, must-refuse 3): copies from any other scrub aren't sent."""
    found = settings(config)
    check_environment()
    try:
        # The copies were built with the team's opt-out list (#132, item 11).
        team_optouts.require_saved(config, "nothing was sent")
    except team_optouts.ListError as e:
        raise PushError(str(e)) from None
    with holding_lock(config.data_dir):
        # Histories need the newest list (#175). Anyone new on it changes `expected` below, so
        # plan() stops the push. If it can't be fetched, only the histories aren't sent.
        fresh = team_optouts.refetch(config)
        opted_out = (*config.slack_opted_out, *read_team_opted_out(config.data_dir))
        config = replace(config, slack_opted_out=tuple(dict.fromkeys(opted_out)))
        try:
            late, held_after, expected = saved_left_out(config)
            joins_known = joins_known_to(config, fresh, late, held_after)
        except ScrubError as e:
            raise PushError(f"{e} {NOTHING_SENT}") from e
        manifest, uploads, undated, held_now = plan(
            config, found, expected, opted_in(config), answered, joins_known
        )
        if not manifest["approved_for_release"] and config.store_send_not_approved != "yes":
            raise PushError(
                "These copies are marked not approved for release: names of people who aren't "
                "in the people list aren't checked yet. To send them anyway, to a part of your "
                'team\'s folder that consumers are never given, set send_not_approved = "yes" '
                f"under [store] in config.toml. Read them first. {NOTHING_SENT}"
            )
        check_local_records(config.data_dir)
        key = read_key(key_path(config))
        prefix = found.prefix(manifest["approved_for_release"])
        pushed_at = datetime.now(UTC)
        # Named by its time and a random part, so every push gets its own record.
        record_name = f"{pushed_at.strftime('%Y-%m-%dT%H-%M-%SZ')}-{uuid.uuid4().hex[:12]}.json"
        local_record = config.data_dir / LOCAL_PUSHES / record_name
        results: list[str] = []
        record = {
            "tool": f"diffdata {__version__}",
            "pushed_at": pushed_at.isoformat(timespec="seconds").replace("+00:00", "Z"),
            "producer": found.producer,
            "project": found.project,
            "approved_for_release": manifest["approved_for_release"],
            "complete": False,
            "copies": [],
        }

        def keep(**changes) -> str:
            """Write this computer's record as it stands. Returns the body."""
            record.update(changes)
            record["copies"] = [
                {
                    "source": u.copy["source"],
                    "id": u.copy["id"],
                    "name": u.name,
                    "sha256": u.copy["sha256"],
                    "checks": u.copy["checks"],
                    "result": result,
                }
                for u, result in zip(uploads, results, strict=False)
            ]
            body = json.dumps(record, indent=2) + "\n"
            write_file(local_record, body)
            return body

        # Kept before signing in, so a folder it can't write stops the push with nothing sent.
        try:
            keep()
        except OSError:
            raise PushError(
                f"Couldn't write this push's record in {LOCAL_PUSHES}/ in your data folder. "
                f"Check that folder, then run again. {NOTHING_SENT}"
            ) from None
        kept = f"This push's record is in {LOCAL_PUSHES}/{record_name} in your data folder."
        store = (opener or open_gcs)(found.bucket, key)  # signs in: after every check passed
        failure = None
        withdrawn = (
            "A canvas or Google Doc was withdrawn while this push ran, so it stopped before "
            "sending its copy. {added} copy(ies) were added before it stopped. Run uv run "
            "diffdata scrub again, then push."
        )
        if not all(still_opted_in(config, upload.copy) for upload in uploads):
            # Withdrawn during sign-in: nothing is sent (CON-3).
            failure, uploads_now = withdrawn.format(added=0), []
        else:
            uploads_now = uploads
        try:
            for upload in uploads_now:
                if not still_opted_in(config, upload.copy):
                    # Withdrawn while this push ran (CON-3): checked again before each add.
                    failure = withdrawn.format(added=results.count("added"))
                    break
                try:
                    results.append(store.add(upload.name, upload.data, MARKDOWN))
                except Exception as e:
                    # Google may have saved it before the answer was lost, so it's unknown.
                    results.append("unknown")
                    failure = (
                        f"{stopped(e)} {results.count('added')} copy(ies) were added before it "
                        "stopped, and the last one may or may not have been. Run again to send "
                        "the rest: those already sent are skipped."
                    )
                    break
        finally:
            # Kept however the loop ends, Ctrl+C included, so the producer sees what left.
            body = keep(complete=failure is None and len(results) == len(uploads))
        if failure is not None:
            raise PushError(f"{failure} {kept}")
        try:
            name = f"{prefix}/pushes/{record_name}"
            if store.add(name, body.encode("utf-8"), "application/json") != "added":
                raise StoreError("The store already had a record by this push's name.")
        except Exception as e:
            keep(record_sent=False)
            raise PushError(
                f"{stopped(e)} {results.count('added')} copy(ies) were added, but this push's "
                f"record wasn't. Run again: the copies are skipped and the record is added. {kept}"
            ) from None

    # Histories are counted on their own (#175).
    is_history = [upload.copy["source"] == docs.HISTORY for upload in uploads]
    copies = Counter(zip(is_history, results, strict=True))
    added, skipped = copies[False, "added"], copies[False, "exists"]
    held = Counter(entry["source"] == docs.HISTORY for entry in manifest["held_back"])
    histories = [
        f"{count} {what}"
        for count, what in (
            (copies[True, "added"], "added"),
            (copies[True, "exists"], "already there"),
            (held[True] + held_now, "held back and not sent"),
        )
        if count
    ]
    report = [
        f"{added} scrubbed copy(ies) added to the store, and {skipped} skipped because the store "
        "already had a file by that name, which holds the copy's content hash."
    ]
    not_sent = []  # in both reports
    if held[False]:
        not_sent.append(f"{held[False]} copy(ies) the scrub held back were not sent.")
    if undated:
        not_sent.append(
            f"{undated} canvas or doc copy(ies) had no last_changed date and were not sent."
        )
    if histories:
        not_sent.append(f"Edit histories: {', '.join(histories)}.")
    report += not_sent
    report.append(
        "These copies are marked not approved for release, and went to the not-approved part of "
        "your team's folder, which consumers are never given."
    )
    report.append(kept)
    done = Report("\n".join(report))
    done.short = "\n".join(
        [
            f"{added} {'copy' if added == 1 else 'copies'} added, {skipped} already there.",
            *not_sent,
            "These copies are not approved for release. They're in the not-approved part of "
            "your team's folder, which consumers are never given.",
            f"Upload record: {local_record}",
        ]
    )
    done.complete = not undated  # an undated canvas or doc is a passed copy that wasn't sent
    return done
