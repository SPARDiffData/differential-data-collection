"""Build the Slack export from the inbox (DIS-1): the message store, then the markdown view.

Under the data folder:
  slack/store/<channel-id>/messages.jsonl        append-only, one line per message version
  slack/export/<channel-name>/<YYYY-MM-DD>.md    readable view, one file per UTC day

Every build reads the whole inbox, so the store can be rebuilt after a parser fix. A message
version the store already has is skipped, so building twice adds nothing. If a message's text
or files changed, both versions are kept, and the view shows the newest one. Only channel and
thread reads go to the store: a message search's record goes to the start points
(slack_state.py), which the build works out again and writes for the next run.

The build also writes the canvases (COL-2), using the store's names for their mentions.
Before the canvas reads, `canvases_due()` says which canvases to read, using the canvas-tab
notices in the channel reads saved so far. See collect/slack_canvas.py.

Last, it adds every source the messages and canvases point to into the reference log
(DIS-2, DIS-3). See references.py.

Messages by people listed in `slack_opted_out` in config.toml are left out of all of it (CON-4,
CON-5): the store, the view and the reference log. Their earlier lines in the store are
removed, so a list added after a run still takes effect. Replies others wrote to their posts
stay. Each opted-out person's ID and display names go in slack/left_out.json, which never
leaves the data folder, so the scrub can still replace mentions of them (scrub/people.py).
Anyone who joined a channel after its notice is left out of that channel the same way
(#118, slack_joins.py). The report gives counts only.
"""

import json
import re
from collections import Counter, defaultdict
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path

from diffdata import __version__
from diffdata.collect import slack_canvas
from diffdata.common.config import Config
from diffdata.common.documents import documents_dir
from diffdata.discover import references, slack_state, team_optouts
from diffdata.discover.slack_inbox import (
    SAVED_TOOLS,
    SlackExportError,
    applied_path,
    close_run,
    inbox_dir,
    is_expired,
    open_run,
    read_left_out,
    record_left_out,
    require_workspace,
    run_channel_names,
    run_path,
    slack_dir,
    unreadable_dir,
    write_json,
)
from diffdata.discover.slack_joins import is_held, late_joiners, left_out_stamp
from diffdata.discover.slack_parse import OPTED_OUT_NAME, parse_result, permalink, to_markdown

# What a producer runs to withdraw a canvas Slack refused or couldn't find (#179). The review
# asks only about new items, so it can't do this.
WITHDRAW = "uv run diffdata consent withdraw"


def saved_records(data: Path, inbox: dict[str, tuple]) -> dict[str, list[dict] | None]:
    """Each channel's saved messages, for the late-joiner check (slack_joins.py). A channel
    whose store outlived its inbox folder is listed too, as None: its joins can't be seen, so
    a notice on it stops the build (#118). Its store isn't used for this, since the build
    removes a late joiner's join line from it, and the answer would change."""
    records: dict[str, list[dict] | None] = {c: found[0] for c, found in inbox.items()}
    for store_file in sorted((slack_dir(data) / "store").glob("*/messages.jsonl")):
        records.setdefault(store_file.parent.name, None)
    return records


def build(config: Config) -> str:
    """Build the store and the view for every channel in the inbox. Returns counts only."""
    require_workspace(config)
    try:
        # With a team folder, its fetched opt-out list must be here (#132, item 11).
        team_optouts.require_saved(config, "nothing was built")
    except team_optouts.ListError as e:
        raise SlackExportError(str(e)) from None
    data = config.data_dir
    names = run_channel_names(data)
    run = open_run(data)
    totals: Counter = Counter()
    opted_out = set(config.slack_opted_out)
    left_names: dict[str, set[str]] = defaultdict(set)  # each opted-out person's names seen
    left_messages: set[tuple[str, str]] = set()  # (channel, ts) of each message left out
    late_messages: set[tuple[str, str]] = set()  # those left out only for joining late
    read_left_out(data)  # a damaged list of names stops the build before anything changes
    channel_dirs = sorted(p for p in inbox_dir(data).glob("*") if p.is_dir())
    inbox = {d.name: read_inbox(d, d.name, config.slack_workspace_url) for d in channel_dirs}
    # Who joined each channel after its notice (#118). A channel with no entry in
    # slack_notices stops the build here, before anything changes.
    points, outcomes = slack_state.start_points(inbox_dir(data))
    late, held, unchecked = late_joiners(config, saved_records(data, inbox), names, points)
    held_messages: set[tuple[str, str]] = set()  # newer than any complete run has read

    def leave_out(channel_id: str) -> set[str]:
        return opted_out | late.get(channel_id, set())

    for store_file in sorted((slack_dir(data) / "store").glob("*/messages.jsonl")):
        channel_id = store_file.parent.name
        gone = leave_out(channel_id)
        theirs = [r for r in read_store(store_file) if r["user_id"] in gone]
        names_here: dict[str, set[str]] = defaultdict(set)
        for record in theirs:
            if record["user_name"] != OPTED_OUT_NAME:  # a stub the save hook already cut
                names_here[record["user_id"]].add(record["user_name"])
        # Before the store loses them: a build cut short must not lose these names (#105).
        if names_here:
            record_left_out(data, names_here)
        # Also lines newer than what's been read in full, as after a notice link changed.
        removed = remove_from_store(store_file, gone, lambda r, c=channel_id: is_held(r, held, c))
        totals["removed"] += sum(r["user_id"] in gone for r in removed)
        totals["unread_removed"] += sum(r["user_id"] not in gone for r in removed)
    latest: dict[tuple[str, str], dict] = {}  # each message's last saved read
    for channel_dir in channel_dirs:
        channel_id = channel_dir.name
        records, counts = inbox[channel_id]
        gone = leave_out(channel_id)
        for record in records:
            if record["user_id"] in gone:
                if record["user_name"] != OPTED_OUT_NAME:  # a stub the save hook already cut
                    left_names[record["user_id"]].add(record["user_name"])
                left_messages.add((channel_id, record["ts"]))
                if record["user_id"] in late[channel_id] and record["user_id"] not in opted_out:
                    late_messages.add((channel_id, record["ts"]))
        records = [r for r in records if r["user_id"] not in gone]
        held_messages |= {(channel_id, r["ts"]) for r in records if is_held(r, held, channel_id)}
        records = [r for r in records if not is_held(r, held, channel_id)]
        latest.update({(channel_id, record["ts"]): record for record in records})
        store_file = slack_dir(data) / "store" / channel_id / "messages.jsonl"
        totals.update(counts)
        totals["new"] += add_to_store(store_file, records)
        name = names.get(channel_id, channel_id)
        folder = slack_dir(data) / "export" / re.sub(r"[^a-z0-9_-]", "-", name.lower())
        totals["days"] += write_view(
            folder, channel_id, name, names, config.slack_workspace_url, read_store(store_file)
        )
    # A channel whose store outlived its inbox folder gets its view rewritten too, so a day
    # file can't keep a message the store no longer has.
    done = {d.name for d in channel_dirs}
    for store_file in sorted((slack_dir(data) / "store").glob("*/messages.jsonl")):
        channel_id = store_file.parent.name
        if channel_id not in done:
            name = names.get(channel_id, channel_id)
            folder = slack_dir(data) / "export" / re.sub(r"[^a-z0-9_-]", "-", name.lower())
            totals["days"] += write_view(
                folder, channel_id, name, names, config.slack_workspace_url, read_store(store_file)
            )

    if left_names:
        record_left_out(data, left_names)
    # Only now is the list applied to every store and day file. The scrub checks this stamp,
    # so a build cut short partway can't let it copy a day file not yet rewritten.
    write_json(applied_path(data), {"applied": left_out_stamp(opted_out, late, held)})

    stores = {
        store_file.parent.name: read_store(store_file)
        for store_file in sorted((slack_dir(data) / "store").glob("*/messages.jsonl"))
    }
    people = {r["user_id"]: r["user_name"] for s in stores.values() for r in s if r["user_id"]}
    canvases = slack_canvas.build(data, config.slack_workspace_url, people, names)
    refs = references.build(config, stores, latest, names)
    slack_state.write_state(data, points)

    report = [
        f"{len(channel_dirs)} channel(s): {totals['results']} result file(s), "
        f"{totals['messages']} message(s) read, {totals['new']} new or changed, "
        f"{totals['days']} day file(s) written."
    ]
    if totals["skipped"] or totals["unreadable"]:
        report.append(
            f"Couldn't read {totals['skipped']} message(s) and {totals['unreadable']} result "
            "file(s). The connector's format may have changed. Nothing is lost: the raw "
            "results stay in the inbox."
        )
    if totals["empty"]:
        report.append(f"{totals['empty']} result file(s) had no messages in them.")
    if left_messages - late_messages:
        report.append(
            f"{len(left_messages - late_messages)} message(s) left out, because their authors "
            "are listed in slack_opted_out in config.toml."
        )
    joined_late = set().union(*late.values()) - opted_out if late else set()
    if joined_late:
        report.append(
            f"{len(joined_late)} person(s) joined a channel after its notice, so their "
            f"{len(late_messages)} message(s) there were left out."
        )
    if held_messages:
        report.append(
            f"{len(held_messages)} message(s) held back, because they're newer than the last "
            "complete export of their channel, so it isn't known yet whether their authors "
            "joined after the notice. The next complete /slack-export adds them."
        )
    if unchecked:
        report.append(
            f"{len(unchecked)} channel(s) not checked for people who joined after the notice, "
            'because slack_notices says "none" for them.'
        )
    if totals["removed"]:
        report.append(
            f"Removed {totals['removed']} earlier line(s) by people in slack_opted_out, or who "
            "joined a channel after its notice, from the message store."
        )
    if totals["unread_removed"]:
        report.append(
            f"Removed {totals['unread_removed']} earlier line(s) newer than the last complete "
            "export from the message store. The next complete /slack-export adds them back."
        )
    if canvases["canvases"]:
        report.append(
            f"{canvases['canvases']} canvas(es): {canvases['reads']} read(s), "
            f"{canvases['versions']} version(s), {canvases['written']} file(s) written."
        )
    if canvases["skipped"]:
        report.append(
            f"Couldn't read {canvases['unreadable']} saved canvas read(s), so "
            f"{canvases['skipped']} canvas(es) were left as they were. Nothing is lost: the "
            "raw reads stay in the data folder."
        )
    if canvases["failed"]:
        report.append(
            f"Couldn't write {canvases['failed']} canvas(es). Nothing is lost: the raw reads "
            "stay in the data folder."
        )
    report += reference_report(refs)
    if run is None:
        report.append("No export run was open, so this rebuilt from the inbox.")
    else:
        if not any(inbox_dir(data).glob(f"*/{run.run_id}/*.json")):
            report.append(
                "No results were saved during this run. Is the hook running, and is uv on PATH?"
            )
        if run.canvases:
            # A count, not a warning: a test run reads only the first canvas.
            canvas_reads = documents_dir(data) / slack_canvas.SOURCE

            def saved(canvases: list[str]) -> int:
                return sum(
                    any((canvas_reads / canvas / "raw" / run.run_id).glob("*.json"))
                    for canvas in canvases
                )

            if run.due is None:
                report.append(
                    f"This run saved reads for {saved(run.canvases)} of {len(run.canvases)} "
                    "listed or approved canvas(es)."
                )
            else:
                report.append(
                    f"This run saved reads for {saved(run.due)} of {len(run.due)} due "
                    f"canvas(es), {len(run.canvases)} listed or approved."
                )
            # Recorded by `canvas-unreadable` (#179): counts only. Start points don't depend
            # on canvases, and the approvals file is never touched.
            recorded = unreadable_dir(data) / run.run_id
            unreadable = [p for p in recorded.glob("*.json") if not saved([p.stem])]
            if len(unreadable) == 1:
                report.append(
                    "1 canvas couldn't be read: Slack refused access or couldn't find it. If it "
                    "was deleted or you no longer have access, withdraw it after this export "
                    f"with: {WITHDRAW}"
                )
            elif unreadable:
                report.append(
                    f"{len(unreadable)} canvases couldn't be read: Slack refused access or "
                    "couldn't find them. If they were deleted or you no longer have access, "
                    f"withdraw them after this export with: {WITHDRAW}"
                )
        report += start_point_report(run.run_id, list(run.channels), outcomes)
        close_run(data, run, "built")
        report.append(f"Closed export run {run.run_id}.")
    return "\n".join(report)


def reference_report(refs: Counter) -> list[str]:
    """Counts only: what the reference log holds, and what's new in it."""
    if refs["unreadable"]:
        return ["Couldn't read the reference log, so it was left as it was, with nothing added."]
    if refs["failed"]:
        return ["Couldn't write the reference log, so it was left as it was."]
    if not refs["sources"]:
        return []
    report = [
        f"Reference log: {refs['sources']} source(s) from {refs['places']} place(s), "
        f"{refs['added']} added this build. {refs[references.CANVAS]} canvas(es), "
        f"{refs['google']} Google file(s), {refs[references.ATTACHMENT]} attachment(s), "
        f"{refs[references.LINK]} other link(s)."
    ]
    if refs["approvals_unreadable"]:
        report.append(
            "Couldn't read the approvals file next to config.toml, so the reference log's "
            "states count config.toml only, and review and withdraw won't run until it's fixed."
        )
    elif refs["new"]:
        report.append(
            f"{refs['new']} canvas(es) or Google file(s) are waiting for review. To approve or "
            "skip them, the user runs this in their own terminal: uv run diffdata consent review"
        )
    return report


def start_point_report(run_id: str, channels: list[str], outcomes: dict) -> list[str]:
    """Counts only: how many of the run's channels moved their start point, and why the
    others didn't."""
    why = Counter(outcomes.get((channel, run_id), slack_state.NOT_READ) for channel in channels)
    moved = why.pop(None, 0)
    report = [f"{moved} of {len(channels)} channel(s) moved their start point forward."]
    if why:
        listed = ", ".join(f"{why[r]} {r}" for r in slack_state.REASONS if why[r])
        report.append(
            f"The others keep theirs, so the next run reads the same stretch again: {listed}."
        )
    return report


def canvases_due(config: Config, now: datetime | None = None) -> str:
    """Say which of the run's canvases, listed or approved, it should read (COL-8), and keep
    the list in run.json for the build's report. Returns the report: the IDs to read, and the
    reasons as counts."""
    now = now or datetime.now(UTC)
    require_workspace(config)
    data = config.data_dir
    run = open_run(data)
    if run is None or is_expired(run, now):
        raise SlackExportError("No export run is open. Start again with /slack-export.")
    # A canvas-tab notice can be in any channel read saved so far, this run's included.
    messages = []
    for channel_dir in sorted(p for p in inbox_dir(data).glob("*") if p.is_dir()):
        messages += read_inbox(channel_dir, channel_dir.name, config.slack_workspace_url)[0]
    found = slack_canvas.due(
        data,
        run.run_id,
        run.canvases,
        slack_canvas.tab_notices(messages),
        config.canvas_refresh_days,
        now,
        full=run.full,
    )
    run.due = [canvas for canvas, why in found.items() if why]
    write_json(run_path(data), asdict(run))

    report = [f"{len(run.due)} of {len(run.canvases)} listed or approved canvas(es) to read."]
    counts = Counter(reason for why in found.values() for reason in why)
    if counts:
        listed = ", ".join(f"{counts[r]} {r}" for r in slack_canvas.REASONS if counts[r])
        report.append(f"Why (a canvas can have more than one reason): {listed}.")
    report.append("Canvases to read: " + ", ".join(run.due) if run.due else "No canvases to read.")
    return "\n".join(report)


def read_inbox(channel_dir: Path, channel_id: str, workspace: str) -> tuple[list[dict], Counter]:
    """Store records for every message in a channel's inbox, oldest result first. Only
    channel and thread reads hold messages: anything else is left alone."""
    counts: Counter = Counter()
    saved = []
    for path in channel_dir.glob("*/*.json"):
        try:
            result = json.loads(path.read_text(encoding="utf-8"))
            if result["tool_name"].rsplit("__", 1)[-1] not in SAVED_TOOLS:
                continue
            saved.append((result["saved_at"], path.name, result))
        except (
            OSError,
            UnicodeDecodeError,
            json.JSONDecodeError,
            KeyError,
            TypeError,
            AttributeError,
        ):
            counts["unreadable"] += 1
    records = []
    for saved_at, _, result in sorted(saved, key=lambda s: s[:2]):
        messages, skipped = parse_result(
            result["tool_name"], result["tool_input"], result["tool_response"]
        )
        counts.update(results=1, messages=len(messages), skipped=skipped, empty=not messages)
        for m in messages:
            records.append(
                {
                    "channel_id": channel_id,
                    "ts": m.ts,
                    "thread_ts": m.thread_ts,
                    "user_id": m.user_id,
                    "user_name": m.user_name,
                    "bot": m.bot,
                    "text": m.text,
                    "files": m.files,
                    "reactions": m.reactions,
                    "permalink": permalink(workspace, channel_id, m.ts, m.thread_ts),
                    "content_hash": m.content_hash(),
                    "collected_at": saved_at,
                    "run_id": result.get("run_id"),
                }
            )
    return records, counts


def read_store(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    # Only \n ends a line: splitlines() would also split a message at a character such as
    # U+2028, which JSON written with ensure_ascii=False keeps as it is.
    lines = path.read_text(encoding="utf-8").split("\n")
    return [json.loads(line) for line in lines if line.strip()]


def store_key(record: dict) -> tuple:
    # thread_ts is part of the key: a reply also sent to the channel shows up in the channel
    # read as a plain post, and the thread read's copy is what says which thread it's in.
    return record["ts"], record["content_hash"], record["thread_ts"] or ""


def add_to_store(path: Path, records: list[dict]) -> int:
    """Append the message versions the store doesn't have yet. Returns how many."""
    seen = {store_key(r) for r in read_store(path)}
    new = []
    for record in records:
        key = store_key(record)
        if key not in seen:
            seen.add(key)
            new.append(record)
    if new:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8", newline="\n") as f:
            f.writelines(json.dumps(r, ensure_ascii=False) + "\n" for r in new)
    return len(new)


def remove_from_store(path: Path, user_ids: set[str], also=None) -> list[dict]:
    """Rewrite a store without the lines by these authors, or that `also` picks, through a
    temporary file, so a write cut short leaves the old store whole. Returns the lines
    removed."""
    if not user_ids and also is None:
        return []

    def goes(r: dict) -> bool:
        return r["user_id"] in user_ids or (also is not None and also(r))

    records = read_store(path)
    removed = [r for r in records if goes(r)]
    if removed:
        kept = [r for r in records if not goes(r)]
        references.write_log(path, "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in kept))
    return removed


def ts_key(record: dict) -> tuple[int, ...]:
    return tuple(int(part) for part in record["ts"].split("."))


def utc(ts: str) -> datetime:
    return datetime.fromtimestamp(int(ts.split(".")[0]), UTC)


def write_view(
    folder: Path,
    channel_id: str,
    name: str,
    channels: dict[str, str],
    workspace: str,
    store: list[dict],
) -> int:
    """Write one markdown file per UTC day, with thread replies under their parent post,
    even when a reply came days later. Returns how many files changed."""
    latest: dict[str, dict] = {}
    thread_of: dict[str, str] = {}
    hashes: dict[str, set] = defaultdict(set)
    for record in store:  # in the order collected, so the newest version wins
        latest[record["ts"]] = record
        hashes[record["ts"]].add(record["content_hash"])
        if record["thread_ts"]:  # any copy that knows its thread places the message
            thread_of[record["ts"]] = record["thread_ts"]
    people = {r["user_id"]: r["user_name"] for r in store if r["user_id"]}

    posts, replies = [], defaultdict(list)
    for record in latest.values():
        parent = thread_of.get(record["ts"])
        if parent and parent != record["ts"] and parent in latest:
            replies[parent].append(record)
        else:
            posts.append(record)
    days = defaultdict(list)
    for post in posts:
        days[utc(post["ts"]).date().isoformat()].append(post)

    def render(record: dict, day: str) -> list[str]:
        when = utc(record["ts"])
        stamp = f"{when:%H:%M}" if when.date().isoformat() == day else f"{when:%Y-%m-%d %H:%M}"
        head = f"**{record['user_name']}**" + (" (bot)" if record["bot"] else "")
        head += f" · {stamp} UTC · [link]({record['permalink']})"
        if len(hashes[record["ts"]]) > 1:
            head += " · edited"
        lines = [head]
        if record["text"]:
            lines += to_markdown(record["text"], people, channels).split("\n")
        if record["files"]:
            listed = [
                f"{f['name']} ({f['id']}, {f['type']})" if f["id"] else f["name"]
                for f in record["files"]
            ]
            lines.append("Files: " + ", ".join(listed))
        return lines

    changed = 0
    for day, day_posts in sorted(days.items()):
        shown, body = [], []
        for post in sorted(day_posts, key=ts_key):
            thread = sorted(replies.get(post["ts"], []), key=ts_key)
            shown += [post, *thread]
            body += ["", *render(post, day)]
            for i, reply in enumerate(thread):
                body += [""] if i == 0 else [">"]
                body += [f"> {line}" if line else ">" for line in render(reply, day)]
        header = [
            "---",
            "source: slack",
            f"workspace: {workspace}",
            f"channel: {name}",
            f"channel_id: {channel_id}",
            f"date: {day}",
            "timezone: UTC",
            f"messages: {len(shown)}",
            f"collected_at: {max(r['collected_at'] for r in shown)}",
            f"tool: diffdata {__version__}",
            "---",
            "",
            f"# #{name}, {day}",
        ]
        text = "\n".join(header + body) + "\n"
        path = folder / f"{day}.md"
        if not path.is_file() or path.read_text(encoding="utf-8") != text:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8", newline="\n")
            changed += 1
    # A day whose posts were all removed from the store, as when everyone who posted that day
    # opted out (#105), mustn't keep its old file, or the scrub would copy it.
    for path in folder.glob("*.md") if folder.is_dir() else []:
        if path.stem not in days and re.fullmatch(r"\d{4}-\d{2}-\d{2}", path.stem):
            path.unlink()
            changed += 1
    return changed
