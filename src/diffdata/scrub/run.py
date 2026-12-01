"""Make the scrubbed copies (SCR-2): every opted-in Slack day file, canvas clean copy and
Google Doc, with people, Slack IDs and emails replaced. The originals are only ever read.

Under the data folder:
  scrubbed/slack/export/<channel ID>/<YYYY-MM-DD>.md
  scrubbed/documents/current/slack-canvas_<canvas ID>.md
  scrubbed/documents/current/google-doc_<doc ID>.md    a doc's current version (#147)
  scrubbed/documents/comments/google-doc_<doc ID>.md   its comments (scrub/docs.py)
  scrubbed/documents/history/google-doc_<doc ID>.md    its edit history (#175)
  scrubbed/manifest.json   each copy with its hash and checks, and the copies held back
  private/people.toml      who's who (people.py), never in a scrubbed copy
  private/people-numbers.json  every [Person N] given, to catch someone lost from the list
  private/flags.md         what was hidden without knowing who it is, as written
  private/scrub.lock       while a scrub runs, so two can't run at once

File names hold IDs only, so no name can hide in a path. A run is all or nothing: it builds
every copy in scrubbed-in-progress/ and swaps that in for scrubbed/ only once every copy is
done. If anything fails, both folders and the flags are removed, so an old copy of a source
that's no longer opted in can't linger. A copy the last check finds anything left in isn't written:
the manifest lists it as held back.

Nobody has to read the edit histories before they're uploaded, so their flags aren't in flags.md
or counted for review, and they're held back more readily (#175): all of them unless
joins_known_to() can rule out anyone who opted out or joined late, and any one that isn't
complete and current, is too big, has an edit newer than the joins we know of, or whose doc has a
secret, or a copy that's held back. Why is only ever given in general words, so it can't show
that someone opted out or joined late. The other copies are the same either way.

A scrub writes only in scrubbed/, scrubbed-in-progress/ and private/. If any of them is a
link or holds one, it stops before writing anything, and so it does if scrubbed/ or
scrubbed-in-progress/, which it replaces whole, holds a file a scrub doesn't make. Every
file is written to a temporary file and renamed into place, so a hard link is replaced,
never written through.
"""

import hashlib
import json
import os
import re
import shutil
import tempfile
import time
from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from diffdata import __version__
from diffdata.collect import slack_canvas
from diffdata.collect.google_doc import complete_history
from diffdata.common.config import NO_NOTICE, Config, channel_name, read_team_opted_out
from diffdata.common.documents import document_dir, documents_dir
from diffdata.consent import approvals
from diffdata.discover import slack_state
from diffdata.discover.slack_export import read_inbox, read_store, saved_records
from diffdata.discover.slack_inbox import (
    SlackExportError,
    applied_stamp,
    inbox_dir,
    run_channel_names,
    slack_dir,
)
from diffdata.discover.slack_joins import is_held, late_joiners, left_out_stamp
from diffdata.scrub import docs
from diffdata.scrub.people import (
    NUMBERS_FILE,
    PEOPLE_FILE,
    People,
    PeopleError,
    add_seen,
    check_whole,
    numbers,
    read_given,
    read_people,
    render,
    seen_in_slack,
)
from diffdata.scrub.secrets import RULES_RELEASE, RulesError, rules
from diffdata.scrub.text import (
    CHECKS,
    MAYBE_SECRET,
    SHARED,
    UNKNOWN_GOOGLE,
    UNKNOWN_ID,
    UNKNOWN_MENTION,
    Flag,
    Scrubber,
    key,
)

SCRUBBED = "scrubbed"
IN_PROGRESS = "scrubbed-in-progress"
PRIVATE = "private"
LOCK = "scrub.lock"
FLAGS = "flags.md"
DAY = re.compile(r"\d{4}-\d{2}-\d{2}")
SAFE_ID = re.compile(r"[A-Z0-9]+")
CHANNEL_LINE = re.compile(r"^channel_id: (\S+)$", re.MULTILINE)
# A Google Doc's ID, as config.py and the approvals file take it.
DOC_ID = re.compile(r"[A-Za-z0-9_-]{20,}")
# Every folder and file a scrub makes in scrubbed/ and scrubbed-in-progress/, the folders
# it replaces, including a temporary file a run cut short left where it writes. Anything
# else stops the run, except what Finder and File Explorer add to a folder someone opens.
FOLDERS = re.compile(r"slack(?:/export(?:/[A-Z0-9]+)?)?|documents(?:/current|/comments|/history)?")
MADE = re.compile(
    r"manifest\.json|slack/export/[A-Z0-9]+/\d{4}-\d{2}-\d{2}\.md"
    r"|documents/current/slack-canvas_[A-Z0-9]+\.md"
    r"|documents/(?:current|comments|history)/google-doc_[A-Za-z0-9_-]{20,}\.md"
    r"|(?:(?:slack/export/[A-Z0-9]+|documents/(?:current|comments|history))/)?\.writing-[^/]+"
)
SYSTEM_FILES = {".DS_Store", "Thumbs.db", "desktop.ini"}
FLAG_KINDS = {
    SHARED: "A name more than one person has, hidden as [name]",
    UNKNOWN_MENTION: "A mention of someone not in the list, hidden as @[name?]",
    UNKNOWN_ID: "A Slack ID of someone not in the list, hidden as [name?]",
    UNKNOWN_GOOGLE: "A Google person ID (perm: or gaia:), hidden as [name?]",
    MAYBE_SECRET: "Text that looks random, maybe a key or password, hidden as [secret?]",
}
# What's checked and what isn't, for anyone who reads the manifest (Paul, #117).
NOTE = (
    "Not approved for release. Replaced: secrets (the rules of "
    f"{RULES_RELEASE}, run in Python, and a randomness check), meeting links, phone "
    "numbers, emails, Slack IDs, mentions and the names in the people list. Google Docs: "
    "the current version and the comments, with each comment's author from the people "
    "list and comments by people who opted out left out. Their edit histories too, unless "
    "held back: every version, with its time in the header and no editor names or IDs. The "
    "histories are scrubbed automatically, nobody has to read them before upload, they "
    "include deleted text, and the scrub can miss things. Suggestions aren't sent yet. "
    "Not checked yet: names of people who aren't in the people list, and "
    "links that open the original (a doc shared with anyone who has the link, a Slack file)."
)
# Why a history is held back. The first is the same whatever the reason, so it can't show that
# someone opted out or joined late.
NOT_ALLOWED = "the checks that edit histories need didn't all pass"
NOT_COMPLETE = "its complete, current edit history isn't saved"
NOT_PASSED = "its doc's current text or comments were held back"
HAS_SECRET = "there may be a secret in its doc, its comments or its history"
TOO_BIG = "its edit history is too big"
NOT_APART = "its versions can't be kept apart safely"
FLAGS_HEADER = """\
# Flags from the last scrub

The scrub hid these without knowing who they are. Each one is real text from your data,
so this file stays in private/ and is never shared.

To resolve one, edit people.toml: add it to someone's nicknames (or a Slack ID to their
slack_ids) if it's them, or to not_names if it isn't a name. The next scrub applies it.

A possible secret ([secret?]) is listed by copy only, never by its value. It stays hidden
either way; look at the original if you need to know what it was."""


class Report(str):
    """The scrub's report. `short` is what `diffdata export` shows instead: it also has every
    problem and warning (#172, must-refuse 1 and 2). `histories` is its line on edit
    histories, in counts only, or empty if no Google Doc has a copy (#175)."""

    short: str = ""
    histories: str = ""


class ScrubError(Exception):
    """The scrub can't go ahead. The message names no person and quotes no text."""


@dataclass(frozen=True)
class Source:
    # "slack" for a day file, "slack-canvas" for a canvas clean copy, "google-doc" or
    # "google-doc-history" for a doc's clean copy, or "google-doc-comments" for its events.jsonl
    kind: str
    id: str  # the channel ID and day, or the canvas or doc ID
    original: Path
    copy: str  # where its copy goes, under scrubbed/


@dataclass(frozen=True)
class OptedIn:
    channels: Callable[[str, str], bool]  # a test on a channel's ID and name
    canvases: frozenset[str]
    docs: frozenset[str]
    approvals_read: bool  # False if the approvals file couldn't be read


def opted_in(config: Config) -> OptedIn:
    """What gets a scrubbed copy, and what push may send (CON-1, CON-3): the channels listed
    in config.toml right now, by name or by ID, and the canvases and Google Docs listed
    there or whose latest decision in the approvals file is "approved". A skipped, withdrawn
    or undecided one gets none, and its earlier copy is gone after the next run. If the
    approvals file can't be read, only the listed ones count. This rule lives only here."""
    canvases, docs_ = set(config.slack_canvases), set(config.google_docs)
    decisions = approvals.read_decisions(approvals.approvals_file(config))
    for found in approvals.approved_keys(decisions or {}):
        if found.startswith(approvals.CANVAS_PREFIX):
            canvases.add(found.removeprefix(approvals.CANVAS_PREFIX))
        elif found.startswith(approvals.GOOGLE_PREFIX):
            docs_.add(found.removeprefix(approvals.GOOGLE_PREFIX))
    return OptedIn(
        config.lists_channel, frozenset(canvases), frozenset(docs_), decisions is not None
    )


def sources(config: Config, opted: OptedIn | None = None) -> tuple[list[Source], int]:
    """The originals that get a copy, and how many clean copies were skipped because they
    aren't opted in, or aren't from a source the scrub knows."""
    data = config.data_dir
    opted = opted or opted_in(config)
    channels, canvases = opted.channels, opted.canvases
    found = []
    for channel_id, name in sorted(run_channel_names(data).items()):
        if not channels(channel_id, name) or not SAFE_ID.fullmatch(channel_id):
            continue
        # The view's folder, named as slack_export.build names it.
        folder = slack_dir(data) / "export" / re.sub(r"[^a-z0-9_-]", "-", name.lower())
        for day in sorted(folder.glob("*.md")):
            if DAY.fullmatch(day.stem):
                copy = f"slack/export/{channel_id}/{day.name}"
                found.append(Source("slack", f"{channel_id}/{day.stem}", day, copy))
    skipped, seen_docs = 0, set()
    for path in sorted((documents_dir(data) / "current").glob("*.md")):
        # <source>_<title>_<id>.md: neither the source nor the title holds a _
        parts = path.stem.split("_", 2)
        if len(parts) == 3 and parts[0] == slack_canvas.SOURCE and parts[2] in canvases:
            copy = f"documents/current/{slack_canvas.SOURCE}_{parts[2]}.md"
            found.append(Source(slack_canvas.SOURCE, parts[2], path, copy))
        elif (
            len(parts) == 3
            and parts[0] == docs.SOURCE
            and parts[2] in opted.docs
            and DOC_ID.fullmatch(parts[2])
        ):
            doc_id = parts[2]
            copy = f"documents/current/{docs.SOURCE}_{doc_id}.md"
            found.append(Source(docs.SOURCE, doc_id, path, copy))
            # Two clean copies of one doc (an old title left behind) are both held back as
            # a clash; its comments get one copy either way, and its history is held back once.
            if doc_id in seen_docs:
                continue
            seen_docs.add(doc_id)
            events = document_dir(data, docs.SOURCE, doc_id) / "events.jsonl"
            if events.is_file():
                comments = f"documents/comments/{docs.SOURCE}_{doc_id}.md"
                found.append(Source(docs.COMMENTS, doc_id, events, comments))
            history = f"documents/history/{docs.SOURCE}_{doc_id}.md"
            found.append(Source(docs.HISTORY, doc_id, path, history))
        else:
            skipped += 1
    return found, skipped


def scrub(config: Config, fresh: bool = False) -> Report:
    """Make every scrubbed copy, all or nothing. Returns the report, which gives counts only.
    `fresh`: whether team_optouts.refetch() just worked, with `config` read after it. Without
    it, every edit history is held back (#175)."""
    data = config.data_dir
    if not data.is_dir():
        raise ScrubError("The data folder doesn't exist yet. Run /slack-export first.")
    try:
        rules()  # a missing or changed rule file stops the run before anything is touched
    except RulesError as e:
        raise ScrubError(str(e)) from None
    for name in (SCRUBBED, IN_PROGRESS, PRIVATE):
        refuse_links(data, name)
    for name in (SCRUBBED, IN_PROGRESS):
        refuse_others(data, name)
    private = data / PRIVATE
    earlier = private.is_dir() and any(private.iterdir())
    private.mkdir(exist_ok=True)
    try:
        (private / LOCK).touch(exist_ok=False)
    except FileExistsError:
        raise ScrubError(
            f"Another scrub or a push is running, or a scrub stopped without finishing. If "
            f"neither is running, delete {PRIVATE}/{LOCK} in your data folder and run again."
        ) from None
    try:
        return make_copies(config, earlier, fresh)
    except Exception as e:
        raise ScrubError(stopped(e, clear(data))) from e
    except BaseException:  # Ctrl+C
        clear(data)
        raise
    finally:
        (private / LOCK).unlink(missing_ok=True)


def saved_left_out(config: Config) -> tuple[dict[str, set[str]], dict[str, tuple], str]:
    """Who the build leaves out, worked out from the saved data the same way the build does,
    so a join saved since the last build, or a changed notice link, is caught too (#118).
    Returns each channel's late joiners, where its held-back messages start, and the stamp a
    build that applied all of it writes. The push checks the same stamp (store/push.py)."""
    data = config.data_dir
    channel_dirs = sorted(p for p in inbox_dir(data).glob("*") if p.is_dir())
    try:
        inbox = {d.name: read_inbox(d, d.name, config.slack_workspace_url) for d in channel_dirs}
        late, held_after, _ = late_joiners(
            config,
            saved_records(data, inbox),
            run_channel_names(data),
            slack_state.start_points(inbox_dir(data))[0],
        )
    except SlackExportError as e:
        raise ScrubError(str(e)) from e
    return late, held_after, left_out_stamp(set(config.slack_opted_out), late, held_after)


def joins_known_to(
    config: Config,
    fresh: bool,
    late: dict[str, set[str]],
    held_after: dict[str, tuple[int, int]],
) -> datetime | None:
    """Whether edit histories are allowed at all (#175): None holds back every one. The scrub
    and the push each work it out for themselves. `late` and `held_after` are from
    saved_left_out(). None if:
      - the team's opt-out list couldn't be fetched again just now (`fresh`)
      - anyone is on it or in slack_opted_out, or joined any saved channel after its notice,
        including a channel since taken off slack_channels
      - that can't be checked: a listed channel with a notice has no saved reads, or a saved
        channel's newest run is incomplete, or older than its notice. A join could be missing.
    Otherwise, when the joins are known up to: the earliest point any saved channel's messages
    are held back from (an hour before its newest complete run, slack_joins.py). A doc edited
    after that is held back, since whoever edited it may have joined since. A channel set to
    "none" has no joins to check."""
    if not fresh or config.slack_opted_out or read_team_opted_out(config.data_dir):
        return None
    if any(late.values()):
        return None
    names, notices = run_channel_names(config.data_dir), dict(config.slack_notices)
    saved = {*late, *(channel_name(names[c]) for c in late if c in names)}
    listed = config.listed_channels or config.slack_channels + config.slack_channel_ids
    if any(c not in saved and notices.get(c) != NO_NOTICE for c in listed):
        return None
    points, outcomes = slack_state.start_points(inbox_dir(config.data_dir))
    known = datetime.max.replace(tzinfo=UTC)
    for channel, after in held_after.items():
        newest = max((run for c, run in outcomes if c == channel), default=None)
        if newest is None or outcomes[channel, newest] is not None:
            return None
        began = slack_state.start_time(points[channel])
        if began is None or (int(began.timestamp()), 0) < after:
            return None
        known = min(known, datetime.fromtimestamp(after[0], UTC))
    return known


def make_copies(config: Config, earlier: bool, fresh: bool) -> Report:
    data = config.data_dir
    opted_out = set(config.slack_opted_out)
    stores = sorted((slack_dir(data) / "store").glob("*/messages.jsonl"))
    late, held_after, expected = saved_left_out(config)
    joins_known = joins_known_to(config, fresh, late, held_after)
    # Read once, before anything is checked or copied, and written into the manifest as it
    # was read: a build finishing during the scrub then makes the manifest stale, never
    # current (store/push.py compares the two).
    stamp = applied_stamp(data)
    if stores and stamp != expected:
        # The last finished build applied a different list, or none, or stopped partway.
        raise ScrubError(
            "slack_opted_out or slack_notices in config.toml has changed since the last "
            "build, a new export or a join has been saved since then, or the last build "
            "didn't finish, so nothing was scrubbed. Run uv run diffdata discover slack build "
            "first, then scrub again."
        )
    for store in stores:
        channel_id = store.parent.name
        gone = opted_out | late.get(channel_id, set())
        if any(
            record["user_id"] in gone or is_held(record, held_after, channel_id)
            for record in read_store(store)
        ):
            # The build is what leaves them out (#105), so it has to run first.
            raise ScrubError(
                "The saved Slack data still has messages the build leaves out (by people in "
                "slack_opted_out, by people who joined after a notice, or newer than the last "
                "complete export), so nothing was scrubbed. Run "
                "uv run diffdata discover slack build first, then scrub again."
            )
    people_file, numbers_file = data / PEOPLE_FILE, data / NUMBERS_FILE
    given = read_given(numbers_file)
    if people_file.is_file():
        people = read_people(people_file)
        check_whole(people, given)
    elif earlier:
        raise ScrubError(
            f"{PEOPLE_FILE} is missing, but {PRIVATE}/ is there from an earlier scrub, so the "
            f"scrub stopped rather than give everyone a new number. Put the list back, or "
            f"delete the whole {PRIVATE}/ folder to start a new list on purpose."
        )
    else:
        people = People()
    before = render(people)
    try:
        seen = seen_in_slack(data)
    except SlackExportError as e:
        raise ScrubError(str(e)) from e
    new = add_seen(people, seen)
    opted = opted_in(config)
    found, skipped = sources(config, opted)
    # Each opted-in doc's comment authors join the list by name (#147, scrub/docs.py). A doc
    # whose comments can't be read adds no one, and its comments copy is held back below.
    comment_rows = read_comments(data, found)
    authors = {
        name
        for rows in comment_rows.values()
        for row in rows or []
        if (name := docs.author_name(row)) is not None
    }
    gone = docs.opted_out_names(people, opted_out)
    new += docs.add_authors(people, {name for name in authors if key(name) not in gone})
    if render(people) != before or not people_file.is_file():
        write_file(people_file, render(people))
    # After the list, so a run cut short between the two never records a number the list
    # doesn't have.
    if set(numbers(people)) != given or not numbers_file.is_file():
        write_file(numbers_file, json.dumps({"numbers": numbers(people)}) + "\n")

    scrubber = Scrubber(people)
    building = data / IN_PROGRESS
    remove(building)  # anything a run cut short left
    building.mkdir()
    clashes = Counter(source.copy for source in found)
    copies, held, flags = [], [], []
    left_out = 0
    for source in found:
        if clashes[source.copy] > 1:
            scrubbed, why, found_flags = None, "two originals would make this one copy", []
        else:
            scrubbed, why, found_flags, dropped = make_copy(
                source, data, people, scrubber, opted_out, comment_rows, joins_known
            )
            left_out += dropped
        if why is not None:
            held.append({"source": source.kind, "id": source.id, "why": why})
            continue
        if scrubbed is None:
            continue  # a doc with no comments has no comments copy
        write_file(building / source.copy, scrubbed)
        copies.append(
            {
                "source": source.kind,
                "id": source.id,
                "path": source.copy,
                "sha256": hashlib.sha256(scrubbed.encode("utf-8")).hexdigest(),
                "checks": list(CHECKS),
                "flags": len(found_flags),
            }
        )
        if source.kind != docs.HISTORY:  # nobody has to read a history (#175)
            flags += [(source.copy, flag) for flag in found_flags]

    manifest = {
        "tool": f"diffdata {__version__}",
        "approved_for_release": False,
        "note": NOTE,
        # Who the build had left out when these copies were made (opt-outs, late joiners and
        # held-back points), so a push can tell if that changed since (store/push.py). A
        # fingerprint: it names nobody. The field keeps its first name.
        "opt_out_stamp": stamp,
        "copies": copies,
        "held_back": held,
    }
    write_file(building / "manifest.json", json.dumps(manifest, indent=2) + "\n")
    swap(data)
    write_file(data / PRIVATE / FLAGS, render_flags(flags))

    kinds = Counter(copy["source"] for copy in copies)
    with_docs = ""
    if kinds[docs.SOURCE] or kinds[docs.COMMENTS]:
        with_docs = (
            f", {kinds[docs.SOURCE]} Google Doc(s) and {kinds[docs.COMMENTS]} Google Doc "
            "comments copy(ies)"
        )
    # Counted on their own (#175): the producer doesn't have to read the histories.
    ready = kinds[docs.HISTORY]
    to_read = len(copies) - ready
    histories_held = sum(h["source"] == docs.HISTORY for h in held)
    histories = []
    if ready:
        histories.append(
            f"{ready} ready to upload. They're scrubbed automatically, so you don't need to "
            "read them."
        )
    if histories_held:
        histories.append(f"{histories_held} held back.")
    histories_line = f"Edit histories: {' '.join(histories)}" if histories else ""
    report = [
        f"{to_read} scrubbed copy(ies): {kinds['slack']} Slack day file(s)"
        f"{',' if with_docs else ' and'} {kinds[slack_canvas.SOURCE]} canvas(es){with_docs}, "
        f"with {len(flags)} flag(s) for review."
    ]
    if flags:
        report.append(f"What was flagged is in {PRIVATE}/{FLAGS} in your data folder.")
    problems = []  # in both reports
    if others_held := len(held) - histories_held:
        problems.append(
            f"{others_held} copy(ies) held back, with no file written: see "
            f"{SCRUBBED}/manifest.json for why."
        )
    if left_out:
        problems.append(
            f"{left_out} Google Doc comment(s) or reply(ies) by people who opted out were left out."
        )
    if skipped:
        problems.append(
            f"{skipped} clean copy(ies) skipped: canvases or docs not listed in config.toml "
            "or approved at review now, or from a source the scrub doesn't know."
        )
    if not opted.approvals_read:
        problems.append(
            "Couldn't read the approvals file next to config.toml, so only the canvases and "
            "docs listed in config.toml got a copy."
        )
    report += problems
    if histories_line:
        report.append(histories_line)
    report.append(f"The people list has {len(people.people)} people, {new} of them new.")
    report.append(
        "These copies are not approved for release: names of people who aren't in the "
        "people list, and links that open the original, aren't checked yet. Read your "
        "copies before you push."
    )
    done = Report("\n".join(report))
    done.short = "\n".join(
        [
            f"{to_read} {'copy' if to_read == 1 else 'copies'}, {len(flags)} "
            f"{'flag' if len(flags) == 1 else 'flags'}. These copies are not approved for release.",
            *problems,
            "The scrub can miss names of people who aren't in the people list, and links that "
            "open the original.",
        ]
    )
    done.histories = histories_line
    return done


def read_comments(data: Path, found: list[Source]) -> dict[str, list[dict] | None]:
    """Each doc's comment rows, by doc ID, for the docs among `found` with an events.jsonl:
    None for one whose events.jsonl can't be read."""
    rows: dict[str, list[dict] | None] = {}
    for source in found:
        if source.kind == docs.COMMENTS:
            try:
                rows[source.id] = docs.comment_rows(data, source.id) or []
            except docs.DocError:
                rows[source.id] = None
    return rows


def make_copy(
    source: Source,
    data: Path,
    people: People,
    scrubber: Scrubber,
    opted_out: set[str],
    comment_rows: dict[str, list[dict] | None],
    joins_known: datetime | None = None,
) -> tuple[str | None, str | None, list[Flag], int]:
    """One source's scrubbed copy. Returns its text (None if it gets no copy and isn't held
    back: a doc with no comments), why it's held back (None if it isn't), its flags, and how
    many comments were left out because their author opted out. Push uses this too, to check a
    doc's copies are what a scrub makes from the doc now. `joins_known` is joins_known_to()'s."""
    author_flags, dropped = [], 0
    secrets_before = scrubber.secrets_found
    if source.kind == docs.HISTORY:
        # Scrubs the doc's other copies too, so a secret in them is counted.
        others = (people, scrubber, opted_out, comment_rows)
        text, why = history_text(source, data, joins_known, *others)
        if text is None:
            return None, why, [], 0
    elif source.kind == docs.COMMENTS:
        rows, meta = comment_rows.get(source.id), read_meta(data, source.id)
        if rows == []:
            return None, None, [], 0
        if rows is None or meta is None:
            return None, "its comments can't be read", [], 0
        text, author_flags, dropped = docs.comments_copy(source.id, meta, rows, people, opted_out)
    else:
        try:
            text = source.original.read_bytes().decode("utf-8")
        except UnicodeDecodeError:
            return None, "it isn't UTF-8 text", [], 0
    if source.kind == "slack":
        channel = CHANNEL_LINE.search(text.partition("\n---\n")[0])
        if channel is None or channel[1] != source.id.split("/")[0]:
            return None, "its header doesn't name its channel", [], 0
        scrubbed, found = scrubber.scrub(text)
        left = scrubber.leftovers(scrubbed)
    else:
        # A document: its header read strictly, its title and body scrubbed on their own.
        header = docs.split(text)
        if header is None or not docs.names_itself(header, source.kind, source.id):
            what = "canvas" if source.kind == slack_canvas.SOURCE else "doc"
            return None, f"its header doesn't name its {what}", [], 0
        if source.kind == docs.SOURCE and (
            source.id not in comment_rows or comment_rows[source.id] is None
        ):
            # Its commenters weren't learned (the collector always writes events.jsonl), so a
            # name of theirs could be left in the text.
            return None, "its comments can't be read", [], 0
        fields = docs.fields_text(header)
        if fields is None:
            return None, "its text can't be scrubbed as one", [], 0
        text, found = scrubber.scrub(fields)
        new = docs.from_fields(header, text)
        if new is None:
            return None, "its text can't be scrubbed as one", [], 0
        if source.kind == docs.HISTORY:
            if scrubber.secrets_found != secrets_before:
                return None, HAS_SECRET, [], 0
            if not docs.versions_apart(new, new.body):
                return None, NOT_APART, [], 0
        scrubbed = docs.join(new)
        left = scrubber.leftovers(text)
    if left:
        return None, "the last check found " + " and ".join(left), [], dropped
    return scrubbed, None, author_flags + found, dropped


def history_text(
    source: Source, data: Path, joins_known: datetime | None, *others
) -> tuple[str | None, str | None]:
    """A doc's history copy before its text is scrubbed, or None and why it's held back (#175).
    `others`: the rest of what make_copy() needs, to check the doc's other copies."""
    if joins_known is None:
        return None, NOT_ALLOWED
    found = complete_history(data, source.id)
    if found is None:
        return None, NOT_COMPLETE
    versions, edited = found
    if edited > joins_known:
        return None, NOT_ALLOWED
    if (
        len(versions) > docs.MAX_VERSIONS
        or sum(len(text.encode("utf-8")) for _, text in versions) > docs.MAX_HISTORY_BYTES
    ):
        return None, TOO_BIG
    copies = [p.stem.split("_", 2) for p in source.original.parent.glob(f"{docs.SOURCE}_*.md")]
    events = document_dir(data, docs.SOURCE, source.id) / "events.jsonl"
    if sum(parts[2:] == [source.id] for parts in copies) != 1 or any(
        make_copy(Source(kind, source.id, path, ""), data, *others)[1] is not None
        for kind, path in ((docs.SOURCE, source.original), (docs.COMMENTS, events))
    ):
        return None, NOT_PASSED
    current = docs.split(source.original.read_bytes().decode("utf-8"))
    if current is None or current.body != "\n" + versions[-1][1]:
        return None, NOT_COMPLETE  # the current text isn't the history's last version
    text = docs.history_copy(source.id, docs.title(current) or source.id, versions)
    return (text, None) if text is not None else (None, NOT_APART)


def read_meta(data: Path, doc_id: str) -> dict | None:
    """A doc's meta.json (common/documents.py), or None if it can't be read."""
    path = document_dir(data, docs.SOURCE, doc_id) / "meta.json"
    try:
        meta = json.loads(path.read_bytes().decode("utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    return meta if isinstance(meta, dict) else None


def render_flags(flags: list[tuple[str, Flag]]) -> str:
    """flags.md: each flag once, with the copies it's in and how often."""
    places: dict[Flag, Counter] = defaultdict(Counter)
    for copy, flag in flags:
        places[flag][copy] += 1
    lines = [FLAGS_HEADER]
    for kind, title in FLAG_KINDS.items():
        found = sorted((f for f in places if f.kind == kind), key=lambda f: (f.text, f.shared_by))
        if found:
            lines += ["", f"## {title}", ""]
        for flag in found:
            shown = ("@" if kind == UNKNOWN_MENTION else "") + flag.text
            # quoted, so any text stays one line. A possible secret is never written down.
            text = "[secret?]" if kind == MAYBE_SECRET else json.dumps(shown, ensure_ascii=False)
            shared = f", shared by {' and '.join(flag.shared_by)}" if flag.shared_by else ""
            where = ", ".join(f"{copy} ({n})" for copy, n in sorted(places[flag].items()))
            lines.append(f"- {text}{shared}: {where}")
    if not flags:
        lines += ["", "Nothing was flagged."]
    return "\n".join(lines) + "\n"


def is_link(path: Path) -> bool:
    return path.is_symlink() or path.is_junction()


def holds_link(folder: Path) -> bool:
    with os.scandir(folder) as entries:
        for entry in entries:
            if entry.is_symlink() or entry.is_junction():
                return True
            if entry.is_dir(follow_symlinks=False) and holds_link(Path(entry.path)):
                return True
    return False


def refuse_links(data: Path, name: str) -> None:
    """Stop if a folder the scrub writes in is a link or holds one, or isn't a folder:
    writing there could change files somewhere else."""
    path = data / name
    if is_link(path) or (path.exists() and (not path.is_dir() or holds_link(path))):
        raise ScrubError(
            f"{name}/ in your data folder is a link, holds one, or isn't a folder, so the scrub "
            "stopped without writing anything. Writing there could change files somewhere "
            f"else. Make {name}/ an ordinary folder with no links in it, and run again."
        )


def refuse_others(data: Path, name: str) -> None:
    """Stop if a folder the scrub replaces holds a file or folder a scrub doesn't make:
    replacing the folder would delete it."""
    folder = data / name

    def made(path: Path) -> bool:
        where = path.relative_to(folder).as_posix()
        if path.is_dir():
            return FOLDERS.fullmatch(where) is not None
        parent = path.parent.relative_to(folder).as_posix()
        system = path.name in SYSTEM_FILES and (parent == "." or FOLDERS.fullmatch(parent))
        return bool(system or MADE.fullmatch(where))

    # Its name isn't given: someone else's file could be named after a person.
    if not all(made(path) for path in folder.rglob("*")):
        raise ScrubError(
            f"{name}/ in your data folder holds a file or folder the scrub didn't make, so it "
            f"stopped without changing anything. A scrub replaces all of {name}/, so move it "
            "out, and run again. Hidden files count too."
        )


def write_file(path: Path, text: str) -> None:
    """Write `text` to a temporary file and rename it into place. A write cut short leaves the
    old file whole, and a hard link is replaced, never written through."""
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(dir=path.parent, prefix=".writing-")
    try:
        with os.fdopen(handle, "wb") as f:
            f.write(text.encode("utf-8"))
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def remove(path: Path) -> None:
    """Delete a folder or file the scrub made. shutil.rmtree removes a link inside a folder,
    never what it points to, and refuses a folder that is itself a link."""
    if path.is_dir() and not is_link(path):
        shutil.rmtree(path)
    elif path.is_file() and not is_link(path):
        path.unlink()


def swap(data: Path) -> None:
    """Put the new copies in place of scrubbed/. On Windows, a folder holding a file that's
    open somewhere can't be moved for a moment, so it tries a few times."""
    for attempt in range(3):
        try:
            remove(data / SCRUBBED)
            (data / IN_PROGRESS).rename(data / SCRUBBED)
            return
        except PermissionError:
            time.sleep(attempt + 1)
    raise ScrubError(
        f"Couldn't replace {SCRUBBED}/ in your data folder. Is a file in it open in another "
        "program? Close it and run again."
    )


def clear(data: Path) -> bool:
    """After a failure: remove every scrubbed copy and the flags. Returns whether it could."""
    try:
        for path in (data / SCRUBBED, data / IN_PROGRESS, data / PRIVATE / FLAGS):
            remove(path)
    except OSError:
        return False
    return True


def stopped(e: Exception, cleared: bool) -> str:
    """What to say when a run fails partway. An unexpected error's message could quote
    collected text, so only its type is named."""
    if isinstance(e, ScrubError | PeopleError):
        why = str(e)
    else:
        why = f"The scrub stopped on an unexpected {type(e).__name__}."
    if cleared:
        return f"{why} No scrubbed copies are left, so nothing half-checked can be shared."
    return (
        f"{why} It couldn't remove {SCRUBBED}/, so delete {SCRUBBED}/ and {IN_PROGRESS}/ in "
        "your data folder by hand before sharing anything."
    )
