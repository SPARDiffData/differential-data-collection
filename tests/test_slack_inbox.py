"""The Slack inbox: export runs, and the hook that saves raw results (DIS-1). Synthetic data."""

import io
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from diffdata import cli
from diffdata.common.config import Config
from diffdata.discover import slack_inbox
from diffdata.discover.slack_inbox import SlackExportError, abort, begin, open_run, save

T0 = datetime(2026, 10, 1, 14, 0, tzinfo=UTC)
CHANNEL = "C00000001"
FIXTURES = Path(__file__).parent / "fixtures" / "slack"


@pytest.fixture
def config(tmp_path):
    return Config(
        data_dir=tmp_path / "data",
        slack_channels=("example-channel",),
        # Keyed by name and by ID, for the tests that list a channel by its ID (#118).
        slack_notices=(
            ("example-channel", "none"),
            ("other-channel", "none"),
            (CHANNEL, "none"),
            ("C00000002", "none"),
        ),
        slack_workspace_url="https://example.slack.com",
    )


# The smallest channel read: just its header line, in the connector's wrapping.
HEADER_ONLY = [
    {"type": "text", "text": json.dumps({"messages": "Channel: #example-channel (C00000001)\n"})}
]


def payload(tool="slack_read_channel", channel=CHANNEL, call="toolu_0001", response=None):
    return json.dumps(
        {
            "session_id": "fake-session",
            "transcript_path": "/fake/transcript.jsonl",
            "hook_event_name": "PostToolUse",
            "tool_name": f"mcp__claude_ai_Slack__{tool}",
            "tool_input": {"channel_id": channel, "response_format": "detailed"},
            "tool_response": HEADER_ONLY if response is None else response,
            "tool_use_id": call,
        }
    ).encode("utf-8")


def inbox_files(config):
    return sorted(slack_inbox.inbox_dir(config.data_dir).rglob("*.json"))


def test_begin_opens_a_run_that_expires(config):
    begin(config, ["#Example-Channel=C00000001"], now=T0)
    run = open_run(config.data_dir)
    assert run.channels == {CHANNEL: "example-channel"}
    assert run.expires_at == "2026-10-01T15:00:00Z"


def test_begin_refuses_a_channel_that_isnt_opted_in(config):
    with pytest.raises(SlackExportError, match="opt-in"):
        begin(config, ["other-channel=C00000002"], now=T0)
    assert open_run(config.data_dir) is None


@pytest.mark.parametrize("pair", ["example-channel", "example-channel=D00000001", "=C00000001"])
def test_begin_refuses_a_malformed_channel_or_a_dm(config, pair):
    with pytest.raises(SlackExportError):
        begin(config, [pair], now=T0)


def test_begin_needs_the_workspace_address(tmp_path):
    config = Config(
        data_dir=tmp_path / "data",
        slack_channels=("example-channel",),
        slack_notices=(("example-channel", "none"), ("other-channel", "none")),
    )
    with pytest.raises(SlackExportError, match="slack_workspace_url"):
        begin(config, ["example-channel=C00000001"], now=T0)


def test_begin_closes_a_run_left_open(config):
    begin(config, ["example-channel=C00000001"], now=T0)
    first = open_run(config.data_dir).run_id
    report = begin(config, ["example-channel=C00000001"], now=T0 + timedelta(minutes=5))
    assert first in report
    closed = json.loads((config.data_dir / "slack" / "runs" / f"{first}.json").read_text())
    assert closed["closed_why"] == "replaced by a new run"


def test_save_does_nothing_without_an_open_run(config):
    assert save(config, payload(), now=T0) == 0
    assert inbox_files(config) == []


def test_save_keeps_the_result_unchanged_and_drops_session_details(config):
    begin(config, ["example-channel=C00000001"], now=T0)
    assert save(config, payload(), now=T0 + timedelta(minutes=1)) == 0
    [path] = inbox_files(config)
    assert path.parent.parent.name == CHANNEL
    assert path.name == "slack_read_channel-toolu_0001.json"
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["tool_response"] == HEADER_ONLY
    assert saved["tool_input"]["channel_id"] == CHANNEL
    assert saved["saved_at"] == "2026-10-01T14:01:00Z"
    assert "session_id" not in saved and "transcript_path" not in saved


@pytest.mark.parametrize(
    "other",
    [
        payload(channel="C00000002"),  # a channel this run didn't name
        payload(tool="slack_read_file"),  # not a tool we save; a search is checked instead
    ],
)
def test_save_ignores_other_channels_and_tools(config, other):
    begin(config, ["example-channel=C00000001"], now=T0)
    assert save(config, other, now=T0) == 0
    assert inbox_files(config) == []


def test_an_expired_run_stops_saving_and_tells_claude(config, capsys):
    begin(config, ["example-channel=C00000001"], now=T0)
    assert save(config, payload(), now=T0 + timedelta(minutes=61)) == 2
    assert "expired" in capsys.readouterr().err
    assert open_run(config.data_dir) is None
    assert inbox_files(config) == []
    assert save(config, payload(), now=T0 + timedelta(minutes=62)) == 0


def test_a_result_without_a_call_id_still_gets_a_safe_file_name(config):
    begin(config, ["example-channel=C00000001"], now=T0)
    hook = json.loads(payload())
    del hook["tool_use_id"]
    assert save(config, json.dumps(hook).encode("utf-8"), now=T0) == 0
    [path] = inbox_files(config)
    assert path.name == "slack_read_channel-20261001T140000000000Z.json"


def test_an_unreadable_payload_during_a_run_tells_claude(config, capsys):
    begin(config, ["example-channel=C00000001"], now=T0)
    assert save(config, b"not json", now=T0) == 2
    assert "can't read" in capsys.readouterr().err


def test_abort_closes_the_run(config):
    assert abort(config) == "No export run is open."
    begin(config, ["example-channel=C00000001"], now=T0)
    abort(config, now=T0)
    assert open_run(config.data_dir) is None


def test_the_hook_does_nothing_without_a_config(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert slack_inbox.save_from_hook(payload()) == 0


MORE = "There are more messages available. To view the next page, use cursor: `FAKECURSOR01`\n"


def connector_result(fixture: str, pagination: str = MORE) -> list[dict]:
    text = (FIXTURES / fixture).read_text(encoding="utf-8")
    return [{"type": "text", "text": json.dumps({"messages": text, "pagination_info": pagination})}]


def hook_note(capsys) -> str:
    output = json.loads(capsys.readouterr().out)["hookSpecificOutput"]
    assert output["hookEventName"] == "PostToolUse"
    return output["additionalContext"]


@pytest.mark.parametrize(
    "header",
    [
        "Channel: #other-channel (C00000001)\n",  # another channel's name
        "Channel: #example-channel (C00000009)\n",  # another channel's ID
        "no header at all\n",
    ],
)
def test_a_channel_read_that_isnt_the_opted_in_channel_is_refused(config, capsys, header):
    begin(config, ["example-channel=C00000001"], now=T0)
    response = [{"type": "text", "text": json.dumps({"messages": header})}]
    assert save(config, payload(response=response), now=T0) == 2
    assert "CON-1" in capsys.readouterr().err
    assert inbox_files(config) == []


def test_a_thread_is_saved_only_after_its_channel_passed_the_check(config, capsys):
    begin(config, ["example-channel=C00000001"], now=T0)
    thread = payload(tool="slack_read_thread", call="toolu_0002")
    assert save(config, thread, now=T0) == 2
    assert "before the channel" in capsys.readouterr().err
    assert inbox_files(config) == []

    assert save(config, payload(), now=T0) == 0
    assert slack_inbox.channel_checked(config.data_dir, open_run(config.data_dir), CHANNEL)
    assert save(config, thread, now=T0) == 0
    assert len(inbox_files(config)) == 2


def test_save_tells_claude_the_next_cursor_and_the_threads_to_read(config, capsys):
    begin(config, ["example-channel=C00000001"], now=T0)
    hook = json.loads(payload())
    hook["tool_response"] = connector_result("read_channel.txt")
    assert save(config, json.dumps(hook).encode("utf-8"), now=T0) == 0
    note = hook_note(capsys)
    assert note.startswith("diffdata saved this result to the inbox: 5 message(s).")
    assert "cursor `FAKECURSOR01`" in note
    assert "slack_read_thread: 1790864040.000100." in note
    assert "Alex" not in note and "Kickoff" not in note  # IDs and counts only


def test_a_post_with_forwarded_messages_is_listed_for_its_thread(config, capsys):
    # #124: forwarded-message lines after the detail lines used to hide the Thread line.
    begin(config, ["example-channel=C00000001"], now=T0)
    hook = json.loads(payload())
    hook["tool_response"] = connector_result("read_channel_forwarded.txt")
    assert save(config, json.dumps(hook).encode("utf-8"), now=T0) == 0
    note = hook_note(capsys)
    assert "slack_read_thread: 1791298800.000700, 1791208800.000600." in note


def channel_read_with(body: str) -> list[dict]:
    """A made-up channel read with one post whose lines after its TS are `body`."""
    text = (
        "Channel: #example-channel (C00000001)\n\n"
        "=== Message from Sam Sample <sam@example.com> (U00000002) at 2026-10-01 09:00:00 CDT "
        f"===\nMessage TS: 1790860000.000100\n{body}\n"
    )
    return [{"type": "text", "text": json.dumps({"messages": text, "pagination_info": MORE})}]


def test_a_thread_line_with_a_quote_mark_is_listed_for_its_thread(config, capsys):
    # #159: the connector now writes "> Thread: N replies (latest: ...)".
    begin(config, ["example-channel=C00000001"], now=T0)
    body = "Hello.\n\n> Thread: 9 replies (latest: 2026-10-01 09:30:00 CDT)"
    assert save(config, payload(response=channel_read_with(body)), now=T0) == 0
    assert "slack_read_thread: 1790860000.000100." in hook_note(capsys)
    assert len(inbox_files(config)) == 1


@pytest.mark.parametrize("opted_out", [(), ("U00000002",)])
def test_must_refuse_1_a_thread_line_the_parser_didnt_read_is_refused(config, capsys, opted_out):
    # Refused before the opt-out cut too, which would otherwise drop the line with the text.
    config = replace(config, slack_opted_out=opted_out)
    begin(config, ["example-channel=C00000001"], now=T0)
    body = "Hello.\n>> Thread: 9 replies (latest: 2026-10-01 09:30:00 CDT)"
    assert save(config, payload(response=channel_read_with(body)), now=T0) == 2
    err = capsys.readouterr().err
    assert "thread line" in err and "format may have changed" in err and "project team" in err
    assert "a line near the end of a message looks like a thread line" in err
    # #161: with the masked shape of the lines at that place, and no text.
    assert (
        "The lines' shape" in err
        and "| TEXT                 w.\n  | THREAD-LIKE          >> Thread: 9 replies (latest:"
        in err
    )
    assert "Hello" not in err and "Sam" not in err and "2026" not in err
    assert inbox_files(config) == []


@pytest.mark.parametrize("line", ["Thread (2 replies)", "Thread: 5 replies", "thread - 2 replies!"])
def test_a_thread_look_alike_inside_a_posts_text_never_stops_the_export(config, capsys, line):
    begin(config, ["example-channel=C00000001"], now=T0)
    body = f"Recap:\n{line}\nthanks all\n> Thread: 2 replies (latest: 2026-10-01 09:30:00 CDT)"
    assert save(config, payload(response=channel_read_with(body)), now=T0) == 0
    assert "slack_read_thread: 1790860000.000100." in hook_note(capsys)


def test_must_refuse_2_text_that_only_looks_like_a_thread_line_is_saved_as_text(config, capsys):
    begin(config, ["example-channel=C00000001"], now=T0)
    body = "Hello.\n> Thread: see below"
    assert save(config, payload(response=channel_read_with(body)), now=T0) == 0
    assert "No posts with replies on this page." in hook_note(capsys)
    assert "> Thread: see below" in saved_text(config)


@pytest.fixture
def overflowed(tmp_path):
    """Claude Code's layout: the session's transcript, and beside it a folder of the same
    name whose tool-results folder holds results too big for Claude's context."""
    transcript = tmp_path / "claude" / "projects" / "repo" / "session-0001.jsonl"
    folder = transcript.with_suffix("") / "tool-results"
    folder.mkdir(parents=True)

    def make(saved_text: str, notice_path=None) -> bytes:
        saved = folder / "toolu_fake0001.txt"
        saved.write_text(saved_text, encoding="utf-8")
        notice = (
            "Output too large (80.4KB). Full output saved to: "
            f"{notice_path or saved}\n\nPreview (first 2KB):\n{saved_text[:200]}"
        )
        hook = json.loads(payload())
        hook["transcript_path"] = str(transcript)
        hook["tool_response"] = [{"type": "text", "text": notice}]
        return json.dumps(hook).encode("utf-8")

    return make


@pytest.mark.parametrize("as_blocks", [False, True])
def test_a_result_too_big_for_claude_is_read_from_claude_codes_saved_copy(
    config, capsys, overflowed, as_blocks
):
    response = connector_result(
        "read_channel.txt", pagination="There are no more messages available.\n"
    )
    saved_text = json.dumps(response) if as_blocks else response[0]["text"]
    begin(config, ["example-channel=C00000001"], now=T0)
    assert save(config, overflowed(saved_text), now=T0) == 0
    [path] = inbox_files(config)
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["tool_response"] == saved_text
    assert saved["overflow_file"] == "toolu_fake0001.txt"
    note = hook_note(capsys)
    assert "5 message(s)" in note and "too big" in note and "No more pages" in note


def test_a_saved_copy_outside_the_sessions_folder_is_refused(config, capsys, overflowed, tmp_path):
    elsewhere = tmp_path / "elsewhere.txt"
    elsewhere.write_text("{}", encoding="utf-8")
    begin(config, ["example-channel=C00000001"], now=T0)
    assert save(config, overflowed("{}", notice_path=elsewhere), now=T0) == 2
    assert "Stop the export" in capsys.readouterr().err
    assert inbox_files(config) == []


def test_a_missing_saved_copy_stops_the_export(config, capsys, overflowed, tmp_path):
    missing = tmp_path / "claude" / "projects" / "repo" / "session-0001" / "tool-results" / "x.txt"
    begin(config, ["example-channel=C00000001"], now=T0)
    assert save(config, overflowed("{}", notice_path=missing), now=T0) == 2
    assert "Stop the export" in capsys.readouterr().err
    assert inbox_files(config) == []


def test_cli_begin_and_abort(tmp_path, monkeypatch, capsys):
    data = (tmp_path / "data").as_posix()
    (tmp_path / "config.toml").write_text(
        '[sources]\nslack_channels = ["example-channel"]\n'
        'slack_notices = { "example-channel" = "none" }\n'
        'slack_workspace_url = "https://example.slack.com"\n'
        f'[local]\ndata_dir = "{data}"\n',
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    assert cli.main(["discover", "slack", "begin", "example-channel=C00000001"]) == 0
    assert cli.main(["discover", "slack", "begin", "other=C00000002"]) == 1
    assert "opt-in" in capsys.readouterr().err
    assert cli.main(["discover", "slack", "abort"]) == 0
    assert cli.main(["discover", "slack", "begin", "--full", "example-channel=C00000001"]) == 0
    assert open_run(tmp_path / "data").full


# The check before each read (CON-1): a read the run doesn't name is stopped before it runs.

CANVAS = "F00000003"
THREAD_TS = "1790864040.000100"


@pytest.fixture
def run_open(config):
    config = replace(config, slack_canvases=(CANVAS,))
    begin(config, ["example-channel=C00000001"], now=T0)
    return config


@pytest.mark.parametrize(
    "tool, tool_input",
    [
        ("slack_read_channel", {"channel_id": CHANNEL}),
        ("slack_read_thread", {"channel_id": CHANNEL, "message_ts": THREAD_TS}),
        ("slack_read_canvas", {"canvas_id": CANVAS}),
    ],
)
def test_check_lets_a_read_the_run_names_go_ahead(run_open, slack_hook, tool, tool_input):
    before = sorted(run_open.data_dir.rglob("*"))
    assert slack_inbox.check(run_open, slack_hook(tool, tool_input, None), now=T0) == 0
    assert sorted(run_open.data_dir.rglob("*")) == before  # it writes nothing


@pytest.mark.parametrize(
    "tool, tool_input",
    [
        ("slack_read_channel", {"channel_id": "C00000002"}),
        ("slack_read_thread", {"channel_id": "C00000002", "message_ts": THREAD_TS}),
        ("slack_read_canvas", {"canvas_id": "F00000004"}),
        ("slack_read_canvas", {"canvas_id": CHANNEL}),  # a channel the run names isn't a canvas
        ("slack_read_canvas", {"canvas_id": [CANVAS]}),  # not an ID
        ("slack_read_canvas", {"channel_id": CHANNEL}),  # names no canvas
        ("slack_read_file", {"file_id": CANVAS}),  # not a read the check knows
    ],
)
def test_check_stops_a_read_the_run_doesnt_name(run_open, slack_hook, capsys, tool, tool_input):
    assert slack_inbox.check(run_open, slack_hook(tool, tool_input, None), now=T0) == 2
    err = capsys.readouterr().err
    assert "stopped" in err and "Stop the export" in err
    assert "diffdata: diffdata" not in err


def test_check_stops_every_read_when_no_run_is_open(config, slack_hook, capsys):
    read = slack_hook("slack_read_channel", {"channel_id": CHANNEL}, None)
    assert slack_inbox.check(config, read, now=T0) == 2
    begin(config, ["example-channel=C00000001"], now=T0)
    assert slack_inbox.check(config, read, now=T0 + timedelta(minutes=61)) == 2  # expired
    err = capsys.readouterr().err
    assert err.count("No export run is open") == 2
    assert "new Claude session" in err  # the check stays on after /slack-export


def test_check_stops_the_read_without_a_config(slack_hook, tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    read = slack_hook("slack_read_channel", {"channel_id": CHANNEL}, None)
    assert slack_inbox.check_from_hook(read) == 2
    err = capsys.readouterr().err
    assert "Stop the export" in err and "diffdata: diffdata" not in err


def test_cli_check_passes_the_hook_payload_to_the_check(monkeypatch):
    monkeypatch.setattr("sys.stdin", io.TextIOWrapper(io.BytesIO(b'{"fake": 1}')))
    monkeypatch.setattr(slack_inbox, "check_from_hook", lambda p: 2 if p == b'{"fake": 1}' else 0)
    assert cli.main(["discover", "slack", "check"]) == 2


SEARCH_TOOL = "slack_search_public_and_private"
FILES_SEARCH = {
    "content_types": "files",
    "filters": "in:<#C00000001>",
    "channel_types": "public_channel,private_channel",
}
# Searches the run doesn't allow, as changes to FILES_SEARCH (None leaves the field out).
BAD_SEARCHES = [
    {"content_types": "files,messages"},  # one kind at a time
    {"content_types": "messages,files"},
    {"content_types": ["files"]},
    {"content_types": None},  # the tool's default isn't documented
    {"after": "1790860440"},  # a message search's field, in a files search
    {"channel_types": None},  # the tool's default searches DMs too
    {"channel_types": "public_channel,private_channel,im"},
    {"filters": None},  # every file the person can see
    {"filters": "in:<#C00000002>"},  # a channel the run doesn't name
    {"filters": "in:<#C00000001> in:<#C00000002>"},
    {"filters": "in:<#C00000001> from:<@U00000001>"},  # anything more than the channel
    {"filters": "in:@alex"},
    # Keywords or a query could carry a filter of their own.
    {"natural_language_query": "in:<#C00000002>"},
    {"keywords": ["in:<#C00000002>"]},
    {"context_channel_id": "C00000002"},  # any field the command doesn't send
]


def search_input(change: dict) -> dict:
    return {k: v for k, v in (FILES_SEARCH | change).items() if v is not None}


@pytest.mark.parametrize(
    "tool_input",
    [
        FILES_SEARCH,
        # Everything /slack-export's step 5 sends, on a later page.
        FILES_SEARCH
        | {
            "natural_language_query": "",
            "response_format": "detailed",
            "include_context": False,
            "limit": 20,
            "cursor": "FAKECURSOR01",
        },
    ],
)
def test_check_lets_a_files_search_of_a_checked_channel_go_ahead(run_open, slack_hook, tool_input):
    assert save(run_open, payload(), now=T0) == 0  # the channel read passes its check
    search = slack_hook(SEARCH_TOOL, tool_input, None)
    assert slack_inbox.check(run_open, search, now=T0) == 0


@pytest.mark.parametrize("change", BAD_SEARCHES)
def test_check_stops_a_search_the_run_doesnt_allow(run_open, slack_hook, capsys, change):
    assert save(run_open, payload(), now=T0) == 0
    search = slack_hook(SEARCH_TOOL, search_input(change), None)
    assert slack_inbox.check(run_open, search, now=T0) == 2
    err = capsys.readouterr().err
    assert "so it was stopped before it ran (CON-1). Stop the export." in err


def test_check_stops_a_search_before_its_channel_is_read(run_open, slack_hook, capsys):
    assert slack_inbox.check(run_open, slack_hook(SEARCH_TOOL, FILES_SEARCH, None), now=T0) == 2
    assert "a channel that hasn't been read yet" in capsys.readouterr().err


@pytest.mark.parametrize("change", [*BAD_SEARCHES, "unread channel"])
def test_save_refuses_a_search_the_run_doesnt_allow(run_open, slack_hook, capsys, change):
    # The check after the search repeats the check before it, so nothing is saved either way.
    if change != "unread channel":
        assert save(run_open, payload(), now=T0) == 0
    tool_input = FILES_SEARCH if change == "unread channel" else search_input(change)
    response = [{"type": "text", "text": json.dumps({"results": "## Files (0 results)\n"})}]
    assert save(run_open, slack_hook(SEARCH_TOOL, tool_input, response), now=T0) == 2
    assert "nothing from it was saved (CON-1). Stop the export." in capsys.readouterr().err
    assert not (run_open.data_dir / "slack" / "canvas-sizes").exists()


# Message searches (#14), which find new replies in older threads.

MESSAGE_SEARCH = FILES_SEARCH | {
    "content_types": "messages",
    "after": "1790860440",
    "natural_language_query": "",
    "response_format": "detailed",
    "include_bots": True,
    "include_context": False,
    "sort": "timestamp",
    "limit": 20,
}
# Message searches the run doesn't allow, as changes to MESSAGE_SEARCH.
BAD_MESSAGE_SEARCHES = [
    {"filters": "in:<#C00000002>"},
    {"filters": "in:<#C00000001> is:thread"},
    {"channel_types": "public_channel,private_channel,mpim,im"},
    {"keywords": ["in:<#C00000002>"]},
    {"before": "1790960440"},  # any field the command doesn't send
    {"sort_dir": "asc"},
    {"after": 1790860440},  # the tool takes a string
    {"after": "2026-10-01"},
    {"include_bots": False},  # a bot's late reply counts too
    {"include_bots": "true"},
]


def test_check_stops_a_message_search_that_leaves_bots_out_by_default(run_open, slack_hook, capsys):
    assert save(run_open, payload(), now=T0) == 0
    without = {k: v for k, v in MESSAGE_SEARCH.items() if k != "include_bots"}
    assert slack_inbox.check(run_open, slack_hook(SEARCH_TOOL, without, None), now=T0) == 2
    assert "leaves out bots' replies" in capsys.readouterr().err


@pytest.mark.parametrize(
    "tool_input", [MESSAGE_SEARCH, MESSAGE_SEARCH | {"cursor": "FAKECURSOR02"}]
)
def test_check_lets_a_message_search_of_a_checked_channel_go_ahead(
    run_open, slack_hook, tool_input
):
    assert save(run_open, payload(), now=T0) == 0
    assert slack_inbox.check(run_open, slack_hook(SEARCH_TOOL, tool_input, None), now=T0) == 0


@pytest.mark.parametrize("change", BAD_MESSAGE_SEARCHES)
def test_check_stops_a_message_search_the_run_doesnt_allow(run_open, slack_hook, capsys, change):
    assert save(run_open, payload(), now=T0) == 0
    search = slack_hook(SEARCH_TOOL, MESSAGE_SEARCH | change, None)
    assert slack_inbox.check(run_open, search, now=T0) == 2
    assert "stopped before it ran (CON-1). Stop the export." in capsys.readouterr().err


def test_check_stops_a_message_search_before_its_channel_is_read(run_open, slack_hook, capsys):
    search = slack_hook(SEARCH_TOOL, MESSAGE_SEARCH, None)
    assert slack_inbox.check(run_open, search, now=T0) == 2
    assert "a channel that hasn't been read yet" in capsys.readouterr().err


def search_files(config) -> list:
    return sorted(slack_inbox.inbox_dir(config.data_dir).rglob("search_messages-*.json"))


def test_a_message_search_is_saved_as_thread_ids_only(run_open, slack_hook, slack_search, capsys):
    assert save(run_open, payload(), now=T0) == 0
    capsys.readouterr()
    found = slack_hook(SEARCH_TOOL, MESSAGE_SEARCH, slack_search(cursor="FAKECURSOR02"), "toolu_s1")
    assert save(run_open, found, now=T0) == 0
    [path] = search_files(run_open)
    assert path.parent.name == open_run(run_open.data_dir).run_id
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved == {
        "saved_at": "2026-10-01T14:00:00Z",
        "run_id": "20261001T140000Z",
        "tool_name": f"mcp__claude_ai_Slack__{SEARCH_TOOL}",
        "channel_id": CHANNEL,
        "after": "1790860440",
        "cursor": None,
        "next_cursor": "FAKECURSOR02",
        "threads": [THREAD_TS],
    }
    note = hook_note(capsys)
    assert note == (
        "diffdata saved this search: 2 message(s), with new replies in 1 thread(s), to read "
        f"with slack_read_thread: {THREAD_TS}. Next page: call again with cursor `FAKECURSOR02`."
    )
    for private in ("Sam", "late reply", "agenda", "example.com"):
        assert private not in path.read_text(encoding="utf-8") and private not in note


def test_a_files_search_is_never_saved_as_a_thread_list(run_open, slack_hook):
    assert save(run_open, payload(), now=T0) == 0
    files = [{"type": "text", "text": (FIXTURES / "search_files.json").read_text(encoding="utf-8")}]
    assert save(run_open, slack_hook(SEARCH_TOOL, FILES_SEARCH, files), now=T0) == 0
    assert search_files(run_open) == []
    assert any((run_open.data_dir / "slack" / "canvas-sizes").rglob("search_files-*.json"))


def test_an_empty_message_search_is_saved(run_open, slack_hook, slack_search, capsys):
    assert save(run_open, payload(), now=T0) == 0
    capsys.readouterr()
    empty = slack_search("# Search Results for: \n\nNo results found.\n")
    assert save(run_open, slack_hook(SEARCH_TOOL, MESSAGE_SEARCH, empty), now=T0) == 0
    assert "0 message(s), with no thread replies on this page. No more pages." in hook_note(capsys)
    [path] = search_files(run_open)
    assert json.loads(path.read_text(encoding="utf-8"))["threads"] == []


def test_a_message_search_with_a_result_from_another_channel_is_refused(
    run_open, slack_hook, slack_search, capsys
):
    assert save(run_open, payload(), now=T0) == 0
    results = json.loads((FIXTURES / "search_messages.json").read_text(encoding="utf-8"))
    other = results["results"].replace("(ID: C00000001)", "(ID: C00000002)", 1)
    assert save(run_open, slack_hook(SEARCH_TOOL, MESSAGE_SEARCH, slack_search(other)), T0) == 2
    assert "a channel the export run doesn't name" in capsys.readouterr().err
    assert search_files(run_open) == []


ONE_RESULT = (
    "## Messages (1 result)\n### Result 1 of 1\nChannel: #example-channel (ID: C00000001)\n"
    "From: Sam Sample <sam@example.com> (ID: U00000002) \nTime: 2026-10-05 11:00:00 CDT\n"
    "Message_ts: 1791216000.000140\n"
    "Permalink: [link](https://example.slack.com/archives/C00000001/p1791216000000140)\n"
    "Text: \n"
)


@pytest.mark.parametrize(
    "results",
    [
        "",  # neither results nor "No results found."
        ONE_RESULT.replace("(1 result)", "(2 results)"),  # the count doesn't match
        # A message's text that looks like another result, from another channel.
        ONE_RESULT + "### Result 2 of 1\nChannel: #other (ID: C00000002)\n",
        ONE_RESULT.replace("Message_ts:", "Message_ts: 1791216000.000150\nMessage_ts:"),
        ONE_RESULT.replace("Message_ts: 1791216000.000140", "Message_ts: soon"),
        ONE_RESULT.replace("Permalink:", "Link:"),
        ONE_RESULT.replace("Text: \n", ""),
    ],
)
def test_a_message_search_diffdata_cant_read_is_refused(
    run_open, slack_hook, slack_search, capsys, results
):
    assert save(run_open, payload(), now=T0) == 0
    assert save(run_open, slack_hook(SEARCH_TOOL, MESSAGE_SEARCH, slack_search(results)), T0) == 2
    assert "connector's format may have changed. Stop the export." in capsys.readouterr().err
    assert search_files(run_open) == []


def test_two_channel_reads_saved_together_both_keep_their_check_mark(tmp_path):
    # #21: the check mark used to live in run.json, so two saves could overwrite each other's.
    # Now it's the saved read itself, and saving writes nothing else.
    config = Config(
        data_dir=tmp_path / "data",
        slack_channels=("example-channel", "other-channel"),
        slack_notices=(("example-channel", "none"), ("other-channel", "none")),
        slack_workspace_url="https://example.slack.com",
    )
    begin(config, ["example-channel=C00000001", "other-channel=C00000002"], now=T0)
    run_file = slack_inbox.run_path(config.data_dir).read_text(encoding="utf-8")
    other = [
        {"type": "text", "text": json.dumps({"messages": "Channel: #other-channel (C00000002)\n"})}
    ]
    assert save(config, payload(call="toolu_a"), now=T0) == 0
    assert save(config, payload(channel="C00000002", call="toolu_b", response=other), now=T0) == 0
    assert slack_inbox.run_path(config.data_dir).read_text(encoding="utf-8") == run_file
    for channel in (CHANNEL, "C00000002"):
        thread = payload(tool="slack_read_thread", channel=channel, call=f"toolu_t{channel}")
        assert save(config, thread, now=T0) == 0
    assert len(inbox_files(config)) == 4


def test_a_run_file_with_the_old_check_mark_still_loads(run_open):
    run = json.loads(slack_inbox.run_path(run_open.data_dir).read_text(encoding="utf-8"))
    slack_inbox.write_json(slack_inbox.run_path(run_open.data_dir), run | {"verified": [CHANNEL]})
    loaded = open_run(run_open.data_dir)
    assert loaded.canvases == [CANVAS] and not loaded.full
    assert not slack_inbox.channel_checked(run_open.data_dir, loaded, CHANNEL)  # not read yet


def test_page_information_diffdata_doesnt_know_tells_claude_to_stop(config, capsys):
    begin(config, ["example-channel=C00000001"], now=T0)
    hook = json.loads(payload())
    hook["tool_response"] = connector_result("read_channel.txt", pagination="Something new.")
    assert save(config, json.dumps(hook).encode("utf-8"), now=T0) == 0  # the raw is kept
    note = hook_note(capsys)
    assert "can't tell whether there are more pages: stop and tell the user." in note
    assert "No more pages" not in note


def test_an_empty_incremental_channel_read_is_normal(config, capsys):
    begin(config, ["example-channel=C00000001"], now=T0)
    hook = json.loads(payload())
    hook["tool_input"]["oldest"] = "1790860440"
    assert save(config, json.dumps(hook).encode("utf-8"), now=T0) == 0
    note = hook_note(capsys)
    assert "0 message(s). That's normal when nothing was posted since the start point." in note
    assert "unexpected" not in note


@pytest.mark.parametrize("damage", ["not JSON", '{"run_id": "20261001T140000Z"}', "[]"])
def test_check_stops_the_read_when_the_run_file_is_damaged(
    tmp_path, monkeypatch, capsys, slack_hook, damage
):
    # Claude Code lets a call run after any hook failure but exit code 2, so a crash must not
    # let the read through.
    data = tmp_path / "data"
    (tmp_path / "config.toml").write_text(
        '[sources]\nslack_channels = ["example-channel"]\n'
        'slack_notices = { "example-channel" = "none" }\n'
        'slack_workspace_url = "https://example.slack.com"\n'
        f'[local]\ndata_dir = "{data.as_posix()}"\n',
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    run_file = data / "slack" / "run.json"
    run_file.parent.mkdir(parents=True)
    run_file.write_text(damage, encoding="utf-8")
    read = slack_hook("slack_read_channel", {"channel_id": CHANNEL}, None)
    assert slack_inbox.check_from_hook(read) == 2
    err = capsys.readouterr().err
    assert "so it was stopped" in err and "Stop the export" in err


# The opt-out filter in the save hook (#105). U00000001 (Alex) opted out.

OPTED_OUT = "U00000001"
# Their name, email and words. Others' messages that mention them keep the mention: the scrub
# replaces it.
THEIRS = ("Message from Alex", "From: Alex", "alex@example.com", "Meeting moved", "<!here>")
THEIRS += ("Kickoff notes", "Thanks! Notes", "call-notes.txt", "F00000003")


def thread_payload(response):
    hook = json.loads(payload(tool="slack_read_thread", call="toolu_0002", response=response))
    hook["tool_input"] = {"channel_id": CHANNEL, "message_ts": "1790864040.000100"}
    return json.dumps(hook).encode("utf-8")


def saved_text(config) -> str:
    return "\n".join(p.read_text(encoding="utf-8") for p in inbox_files(config))


def test_must_refuse_2_an_opted_out_persons_words_never_reach_the_raw_inbox(config, capsys):
    opted = replace(config, slack_opted_out=(OPTED_OUT,))
    begin(opted, ["example-channel=C00000001"], now=T0)
    last = "There are no more messages available.\n"
    assert save(opted, payload(response=connector_result("read_channel.txt", last)), now=T0) == 0
    note = hook_note(capsys)
    assert "2 message(s) by people in slack_opted_out were left out" in note
    # Their post with replies is still listed, so its thread is read for others' replies.
    assert "slack_read_thread: 1790864040.000100." in note
    assert "Alex" not in note
    response = connector_result("read_thread.txt", "There are no more messages in this thread.\n")
    assert save(opted, thread_payload(response), now=T0) == 0
    saved = saved_text(config)
    for theirs in THEIRS:
        assert theirs not in saved
    assert "Opted out (U00000001)" in saved
    # Everyone else's messages are saved as they were.
    for kept in ("Same doc as yesterday", "Added my comments", "One more thought"):
        assert kept in saved


def test_an_opted_out_persons_stub_keeps_only_its_place(config, capsys):
    opted = replace(config, slack_opted_out=(OPTED_OUT,))
    begin(opted, ["example-channel=C00000001"], now=T0)
    save(opted, payload(response=connector_result("read_channel.txt")), now=T0)
    [path] = inbox_files(config)
    text = json.loads(json.loads(path.read_text(encoding="utf-8"))["tool_response"][0]["text"])
    kickoff = text["messages"].split("=== Message from ")[-1]
    assert kickoff == (
        "Opted out (U00000001) at 2026-10-01 09:14:00 CDT ===\n"
        "Message TS: 1790864040.000100\n"
        "Thread: 3 replies (latest: -)\n"
    )
    assert json.loads(path.read_text(encoding="utf-8"))["left_out"] == 2


def test_an_opted_out_persons_post_with_forwarded_messages_keeps_its_thread_line(config, capsys):
    # #124: their stub keeps the reply count, and drops the forwarded lines with their text.
    opted = replace(config, slack_opted_out=("U00000003",))
    begin(opted, ["example-channel=C00000001"], now=T0)
    save(opted, payload(response=connector_result("read_channel_forwarded.txt")), now=T0)
    assert "slack_read_thread: 1791298800.000700, 1791208800.000600." in hook_note(capsys)
    [path] = inbox_files(config)
    text = json.loads(json.loads(path.read_text(encoding="utf-8"))["tool_response"][0]["text"])
    riley = text["messages"].split("=== Message from ")[1]
    assert riley == (
        "Opted out (U00000003) at 2026-10-06 10:00:00 CDT ===\n"
        "Message TS: 1791298800.000700\n"
        "Thread: 2 replies (latest: -)\n\n"
    )


def test_text_that_looks_like_a_header_line_isnt_kept(config):
    opted = replace(config, slack_opted_out=(OPTED_OUT,))
    text = (
        "Channel: #example-channel (C00000001)\n\n"
        "=== Message from Alex Ex@mple (U00000001) at 2026-10-01 09:14:00 CDT ===\n"
        "Message TS: 1790864040.000100\n"
        "Time: secret meeting at noon\n"
        "From: the planning doc\n"
    )
    response = [{"type": "text", "text": json.dumps({"messages": text, "pagination_info": MORE})}]
    begin(opted, ["example-channel=C00000001"], now=T0)
    assert save(opted, payload(response=response), now=T0) == 0
    saved = saved_text(config)
    assert "secret meeting" not in saved and "planning doc" not in saved
    assert "Ex@mple" not in saved  # a name in a shape the parser doesn't take is cut too


@pytest.mark.parametrize("as_blocks", [False, True])
def test_must_refuse_2_a_result_too_big_for_claude_is_cut_too(
    config, capsys, overflowed, as_blocks
):
    opted = replace(config, slack_opted_out=(OPTED_OUT,))
    response = connector_result(
        "read_channel.txt", pagination="There are no more messages available.\n"
    )
    saved_copy = json.dumps(response) if as_blocks else response[0]["text"]
    begin(opted, ["example-channel=C00000001"], now=T0)
    assert save(opted, overflowed(saved_copy), now=T0) == 0
    saved = saved_text(config)
    assert "Meeting moved" not in saved and "alex@example.com" not in saved
    assert "Same doc as yesterday" in saved


def test_with_no_one_opted_out_the_raw_result_is_saved_unchanged(config):
    response = connector_result("read_channel.txt")
    begin(config, ["example-channel=C00000001"], now=T0)
    save(config, payload(response=response), now=T0)
    [path] = inbox_files(config)
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["tool_response"] == response and "left_out" not in saved


def test_the_hook_keeps_an_opted_out_persons_name_for_the_scrub(config):
    opted = replace(config, slack_opted_out=(OPTED_OUT,))
    begin(opted, ["example-channel=C00000001"], now=T0)
    save(opted, payload(response=connector_result("read_channel.txt")), now=T0)
    assert slack_inbox.read_left_out(config.data_dir) == {OPTED_OUT: ["Alex Example"]}


def wrapped(text: str, last: bool = True) -> list[dict]:
    pagination = "There are no more messages available.\n" if last else MORE
    return [{"type": "text", "text": json.dumps({"messages": text, "pagination_info": pagination})}]


@pytest.mark.parametrize(
    "fake",
    [
        "--- Reply 1 of 2 ---",
        "=== THREAD PARENT MESSAGE ===",
        "=== THREAD REPLIES (2 total) ===",
    ],
)
def test_must_refuse_2_a_pasted_marker_line_doesnt_keep_the_rest_of_their_text(config, fake):
    # In a channel read only "=== Message from" lines are the tool's own: anything else that
    # looks like a marker is part of the message, and is cut with it. Where the parser would
    # have read the pasted line as a message it couldn't read, the cut would hide that from
    # the start-point checks, so the result is refused whole instead: never kept either way.
    opted = replace(config, slack_opted_out=(OPTED_OUT,))
    text = (
        "Channel: #example-channel (C00000001)\n\n"
        "=== Message from Alex Example <alex@example.com> (U00000001) "
        "at 2026-10-01 09:14:00 CDT ===\n"
        "Message TS: 1790864040.000100\n"
        f"Pasted output:\n{fake}\nSECRET plans here\n"
        "Thread: 3 replies (latest: 2026-10-03 04:02:00 CDT)\n"
        "Files: plan.txt (ID: F00000003, text/plain, 2.1 KB)\n"
    )
    begin(opted, ["example-channel=C00000001"], now=T0)
    code = save(opted, payload(response=wrapped(text)), now=T0)
    saved = saved_text(config)
    assert "SECRET" not in saved and "plan.txt" not in saved and "Pasted" not in saved
    # A pasted replies line hides the Thread line under it from the parser, so the page is
    # refused as holding a thread line it didn't read (#159).
    assert code == 2 and inbox_files(config) == []


def test_must_refuse_2_in_a_thread_read_a_reply_marker_out_of_order_is_their_text(config):
    opted = replace(config, slack_opted_out=(OPTED_OUT,))
    thread = (
        "=== THREAD PARENT MESSAGE ===\n"
        "From: Sam Sample <sam@example.com> (U00000002)\n"
        "Time: 2026-10-01 09:14:00 CDT\n"
        "Message TS: 1790864040.000100\n"
        "A question.\n\n"
        "=== THREAD REPLIES (2 total) ===\n\n"
        "--- Reply 1 of 2 ---\n"
        "From: Alex Example <alex@example.com> (U00000001)\n"
        "Time: 2026-10-01 09:20:00 CDT\n"
        "Message TS: 1790864400.000110\n"
        "Here's the log:\n--- Reply 1 of 2 ---\nSECRET one\n=== THREAD REPLIES (9 total) ===\n"
        "SECRET two\n\n"
        "--- Reply 2 of 2 ---\n"
        "From: Riley Placeholder <riley@example.com> (U00000003)\n"
        "Time: 2026-10-01 09:31:00 CDT\n"
        "Message TS: 1790865060.000120\n"
        "Thanks.\n"
    )
    begin(opted, ["example-channel=C00000001"], now=T0)
    save(opted, payload(response=connector_result("read_channel.txt")), now=T0)
    response = wrapped(thread.replace("available", "in this thread"))
    assert save(opted, thread_payload(response), now=T0) == 2  # refused whole: see above
    saved = saved_text(config)
    assert "SECRET" not in saved and "the log" not in saved


@pytest.mark.parametrize(
    "header",
    [
        "=== Message from Alex (UK) at home <alex@example.com> (U00000001) "
        "at 2026-10-01 09:14:00 CDT ===",
        "=== Message from Alex Example <alex@example.com> (ID: U00000001) "
        "at 2026-10-01 09:14:00 CDT ===",
    ],
)
def test_must_refuse_2_an_author_in_an_unusual_shape_is_still_cut(config, header):
    opted = replace(config, slack_opted_out=(OPTED_OUT,))
    text = (
        f"Channel: #example-channel (C00000001)\n\n{header}\n"
        "Message TS: 1790864040.000100\nWords that must be left out.\n"
    )
    begin(opted, ["example-channel=C00000001"], now=T0)
    result = save(opted, payload(response=wrapped(text)), now=T0)
    assert "Words that must be left out" not in saved_text(config)
    assert result in (0, 2)  # cut to a stub, or refused whole: never saved as it was


def test_a_result_in_a_shape_the_filter_doesnt_take_isnt_saved_at_all(config, capsys):
    # The messages as a list, which the filter can't cut: their ID would still show.
    opted = replace(config, slack_opted_out=(OPTED_OUT,))
    inner = {
        "messages": [
            "Channel: #example-channel (C00000001)",
            "=== Message from Alex Example <alex@example.com> (U00000001) at 2026-10-01 ===",
            "Message TS: 1790864040.000100",
            "Words that must be left out.",
        ],
        "pagination_info": MORE,
    }
    begin(opted, ["example-channel=C00000001"], now=T0)
    assert save(opted, payload(response=[{"type": "text", "text": json.dumps(inner)}]), now=T0) == 2
    assert inbox_files(config) == []
    assert "isn't in the shape diffdata expects" in capsys.readouterr().err


def test_a_refused_read_records_no_one_as_left_out(config):
    # A thread read before its channel read is refused (CON-1), so its names aren't kept.
    opted = replace(config, slack_opted_out=(OPTED_OUT,))
    begin(opted, ["example-channel=C00000001"], now=T0)
    response = connector_result("read_thread.txt", "There are no more messages in this thread.\n")
    assert save(opted, thread_payload(response), now=T0) == 2
    assert slack_inbox.read_left_out(config.data_dir) == {}


def test_a_thread_reply_whose_author_shows_as_id_colon_is_cut_to_a_stub(config):
    # "From: Name <email> (ID: U...)", the shape the search tool uses: the parser can't read
    # it, but the ID still marks the reply as theirs, so it's cut, not refused.
    opted = replace(config, slack_opted_out=(OPTED_OUT,))
    thread = (
        "=== THREAD PARENT MESSAGE ===\n"
        "From: Sam Sample <sam@example.com> (U00000002)\n"
        "Time: 2026-10-01 09:14:00 CDT\n"
        "Message TS: 1790864040.000100\n"
        "A question.\n\n"
        "=== THREAD REPLIES (1 total) ===\n\n"
        "--- Reply 1 of 1 ---\n"
        "From: Alex Example <alex@example.com> (ID: U00000001)\n"
        "Time: 2026-10-01 09:20:00 CDT\n"
        "Message TS: 1790864400.000110\n"
        "Words that must be left out.\n"
    )
    begin(opted, ["example-channel=C00000001"], now=T0)
    save(opted, payload(response=connector_result("read_channel.txt")), now=T0)
    assert save(opted, thread_payload(wrapped(thread)), now=T0) == 0
    saved = saved_text(config)
    assert "Words that must be left out" not in saved and "alex@example.com" not in saved
    assert "A question." in saved


def thread_text(parent_author: str, parent_text: str, replies: list[tuple[str, str]], total=None):
    """A thread read: the parent by `parent_author`, then each (author, text) reply."""
    total = len(replies) if total is None else total
    text = (
        "=== THREAD PARENT MESSAGE ===\n"
        f"From: {parent_author}\nTime: 2026-10-01 09:14:00 CDT\n"
        f"Message TS: 1790864040.000100\n{parent_text}\n\n"
        f"=== THREAD REPLIES ({total} total) ===\n\n"
    )
    for n, (author, body) in enumerate(replies, start=1):
        text += (
            f"--- Reply {n} of {len(replies)} ---\nFrom: {author}\n"
            f"Time: 2026-10-01 09:2{n}:00 CDT\nMessage TS: 1790864400.00011{n}\n{body}\n\n"
        )
    return text


ALEX = "Alex Example <alex@example.com> (U00000001)"
SAM = "Sam Sample <sam@example.com> (U00000002)"
RILEY = "Riley Placeholder <riley@example.com> (U00000003)"


def save_thread(config, text) -> tuple[int, str]:
    opted = replace(config, slack_opted_out=(OPTED_OUT,))
    begin(opted, ["example-channel=C00000001"], now=T0)
    save(opted, payload(response=connector_result("read_channel.txt")), now=T0)
    code = save(opted, thread_payload(wrapped(text)), now=T0)
    return code, saved_text(config)


def test_must_refuse_2_a_replies_line_pasted_into_their_parent_doesnt_keep_their_text(config):
    parent = "Log:\n=== THREAD REPLIES (2 total) ===\nSECRET after the fake line"
    code, saved = save_thread(config, thread_text(ALEX, parent, [(SAM, "Reply A."), (RILEY, "B.")]))
    assert code == 0
    assert "SECRET" not in saved and "Log:" not in saved
    assert "Reply A." in saved and "B." in saved


def test_must_refuse_2_the_next_reply_marker_pasted_into_their_reply_doesnt_keep_their_text(
    config,
):
    body = "See:\n--- Reply 2 of 3 ---\nSECRET after the fake marker"
    replies = [(ALEX, body), (SAM, "Second."), (RILEY, "Third.")]
    code, saved = save_thread(config, thread_text(SAM, "A question.", replies))
    assert code == 2  # the pasted marker is a message the parser can't read: refused whole
    assert "SECRET" not in saved and "See:" not in saved


def test_must_refuse_2_a_message_header_pasted_without_a_ts_line_never_keeps_their_text(config):
    opted = replace(config, slack_opted_out=(OPTED_OUT,))
    text = (
        "Channel: #example-channel (C00000001)\n\n"
        f"=== Message from {ALEX} at 2026-10-01 09:14:00 CDT ===\n"
        "Message TS: 1790864040.000100\n"
        f"pasted:\n=== Message from {SAM} at 2026-10-01 09:00:00 CDT ===\nSECRET\n"
        "Reactions: +1 (1)\n"
    )
    begin(opted, ["example-channel=C00000001"], now=T0)
    assert save(opted, payload(response=wrapped(text)), now=T0) == 2  # refused whole
    saved = saved_text(config)
    assert "SECRET" not in saved and "pasted:" not in saved and "+1" not in saved


def test_the_stubs_thread_line_is_rebuilt_from_the_count_alone(config):
    opted = replace(config, slack_opted_out=(OPTED_OUT,))
    text = (
        "Channel: #example-channel (C00000001)\n\n"
        f"=== Message from {ALEX} at 2026-10-01 09:14:00 CDT ===\n"
        "Message TS: 1790864040.000100\nHello\n"
        "Thread: 1 reply (latest: SECRET words)\n"
    )
    begin(opted, ["example-channel=C00000001"], now=T0)
    assert save(opted, payload(response=wrapped(text)), now=T0) == 0
    saved = saved_text(config)
    assert "SECRET" not in saved and "Thread: 1 reply (latest: -)" in saved


def test_someone_else_typing_an_opted_out_id_stops_the_export_rather_than_risk_a_leak(config):
    # "Name (U...)" outside a header is also how a concise-format read shows its author, and
    # the two can't be told apart, so the catch-all refuses both. A mention ("<@U...") is fine.
    code, saved = save_thread(
        config, thread_text(SAM, "Ask Alex (U00000001) about it.", [(RILEY, "Will do.")])
    )
    assert code == 2 and "Ask Alex" not in saved
    code, saved = save_thread(
        config, thread_text(SAM, "Ask <@U00000001|Alex> about it.", [(RILEY, "Will do.")])
    )
    assert code == 0 and "Will do." in saved


def test_a_thread_whose_reply_count_differs_from_its_total_is_still_cut_and_saved(config):
    # Slack's total can drift, say after a deletion: the replies themselves still count up.
    replies = [(ALEX, "Words that must be left out."), (SAM, "Kept.")]
    code, saved = save_thread(config, thread_text(SAM, "A question.", replies, total=3))
    assert code == 0
    assert "Words that must be left out" not in saved and "Kept." in saved


def test_must_refuse_2_typing_the_stub_string_doesnt_get_an_uncut_result_past_the_last_check(
    config,
):
    # Windows line ends: the filter can't find the markers, so it cuts nothing, and the last
    # check must refuse, even though their own text holds "Opted out (U00000001)".
    opted = replace(config, slack_opted_out=(OPTED_OUT,))
    text = (
        "Channel: #example-channel (C00000001)\r\n\r\n"
        f"=== Message from {ALEX} at 2026-10-01 09:14:00 CDT ===\r\n"
        "Message TS: 1790864040.000100\r\n"
        "SECRET plans. Signed, Opted out (U00000001)\r\n"
    )
    begin(opted, ["example-channel=C00000001"], now=T0)
    assert save(opted, payload(response=wrapped(text)), now=T0) == 2
    assert inbox_files(config) == []


@pytest.mark.parametrize(
    "case",
    ["reply without a Time line", "text after the replies line", "unreadable channel message"],
)
def test_must_refuse_3_a_cut_that_would_drop_someone_elses_message_is_refused(config, case):
    opted = replace(config, slack_opted_out=(OPTED_OUT,))
    begin(opted, ["example-channel=C00000001"], now=T0)
    if case == "unreadable channel message":
        text = (
            "Channel: #example-channel (C00000001)\n\n"
            f"=== Message from {ALEX} at 2026-10-01 09:14:00 CDT ===\n"
            "Message TS: 1790864040.000100\nTheirs.\n\n"
            f"=== Message from {SAM} at 2026-10-01 09:00:00 CDT ===\n"
            "Message TS: not-a-ts\nSam's message, which the parser can't read.\n"
        )
        code = save(opted, payload(response=wrapped(text)), now=T0)
    else:
        save(opted, payload(response=connector_result("read_channel.txt")), now=T0)
        if case == "reply without a Time line":
            text = thread_text(SAM, "A question.", [(ALEX, "Theirs."), (RILEY, "Kept.")])
            text = text.replace("Time: 2026-10-01 09:22:00 CDT\n", "")
        else:
            text = thread_text(ALEX, "Theirs.", [(SAM, "Kept.")])
            text = text.replace("(1 total) ===\n\n", "(1 total) ===\nstray line\n\n")
        code = save(opted, thread_payload(wrapped(text)), now=T0)
    assert code == 2  # stopping beats losing a reply, or hiding a message from the checks
    assert "Theirs." not in saved_text(config)


def test_a_name_in_a_shape_the_parser_doesnt_take_is_still_kept_for_the_scrub(config):
    opted = replace(config, slack_opted_out=(OPTED_OUT,))
    begin(opted, ["example-channel=C00000001"], now=T0)
    assert save(opted, payload(), now=T0) == 0  # a channel read with no one in it
    odd = "Alex Example <alex@example.com> (ID: U00000001)"
    thread = thread_text(SAM, "A question.", [(odd, "Theirs.")])
    assert save(opted, thread_payload(wrapped(thread)), now=T0) == 0
    assert slack_inbox.read_left_out(config.data_dir)[OPTED_OUT] == ["Alex Example"]


@pytest.mark.parametrize("shape", ["a second block", "blocks inside a dict", "messages as JSON"])
def test_must_refuse_2_a_thread_read_in_an_odd_shape_with_them_in_it_isnt_saved(config, shape):
    # A thread read has no channel-header check to stop it by chance, so the shape check must.
    opted = replace(config, slack_opted_out=(OPTED_OUT,))
    begin(opted, ["example-channel=C00000001"], now=T0)
    save(opted, payload(response=connector_result("read_channel.txt")), now=T0)
    text = (FIXTURES / "read_thread.txt").read_text(encoding="utf-8")
    pagination = "There are no more messages in this thread.\n"
    inner = {"messages": text, "pagination_info": pagination}
    if shape == "a second block":
        response = [{"type": "text", "text": json.dumps(inner)}, {"type": "text", "text": "\nNote"}]
    elif shape == "blocks inside a dict":
        response = {"content": [{"type": "text", "text": json.dumps(inner)}]}
    else:
        inner["messages"] = json.dumps(text)
        response = [{"type": "text", "text": json.dumps(inner)}]
    assert save(opted, thread_payload(response), now=T0) == 2
    saved = saved_text(config)
    assert "Thanks! Notes" not in saved and "call-notes.txt" not in saved


def test_indented_author_lines_are_still_caught_by_the_last_check(config):
    opted = replace(config, slack_opted_out=(OPTED_OUT,))
    text = "\n".join(" " + line for line in (FIXTURES / "read_channel.txt").read_text().split("\n"))
    begin(opted, ["example-channel=C00000001"], now=T0)
    save(opted, payload(response=wrapped(text)), now=T0)
    assert "Meeting moved" not in saved_text(config)


def test_must_refuse_2_a_concise_read_with_them_in_it_is_never_saved(config):
    opted = replace(config, slack_opted_out=(OPTED_OUT,))
    text = "Channel: #example-channel (C00000001)\nAlex Example (U00000001): SECRET concise\n"
    begin(opted, ["example-channel=C00000001"], now=T0)
    assert save(opted, payload(response=wrapped(text)), now=T0) == 2
    assert inbox_files(config) == []


def test_must_refuse_2_a_non_text_block_with_them_in_it_is_never_saved(config):
    opted = replace(config, slack_opted_out=(OPTED_OUT,))
    extra = {"type": "resource", "resource": {"text": (FIXTURES / "read_channel.txt").read_text()}}
    begin(opted, ["example-channel=C00000001"], now=T0)
    assert save(opted, payload(response=[*HEADER_ONLY, extra]), now=T0) == 2
    assert inbox_files(config) == []


@pytest.mark.parametrize("tool", ["slack_read_channel", "slack_read_thread"])
def test_a_read_in_concise_format_is_stopped_before_it_runs(config, capsys, tool):
    begin(config, ["example-channel=C00000001"], now=T0)
    hook = json.loads(payload(tool=tool))
    hook["tool_input"]["response_format"] = "concise"
    assert slack_inbox.check(config, json.dumps(hook).encode("utf-8"), now=T0) == 2
    assert 'response_format "detailed"' in capsys.readouterr().err


# Paul's must-fix items on #107.

FILE_LINK = "https://example.slack.com/files/U00000001/F00000009/plan.txt"
PROFILE_LINK = "https://example.slack.com/team/U00000001"


@pytest.mark.parametrize(
    "link",
    [f"<{FILE_LINK}>", f"<{FILE_LINK}|plan.txt>", f"<{PROFILE_LINK}>", f"<{PROFILE_LINK}|Alex>"],
)
def test_someone_elses_link_to_an_opted_out_persons_file_or_profile_is_saved(config, link):
    # The link holds their ID but none of their words. Refusing it would stop the channel's
    # export on every run.
    code, saved = save_thread(config, thread_text(SAM, f"See {link} for it.", [(RILEY, "Ok.")]))
    assert code == 0
    assert link.strip("<>").split("|")[0] in saved and "Ok." in saved


@pytest.mark.parametrize("typed", ["U00000001", "[U00000001]", "id U00000001."])
def test_an_opted_out_id_typed_by_hand_still_stops_the_export(config, typed):
    code, saved = save_thread(config, thread_text(SAM, f"Ask {typed} about it.", [(RILEY, "Ok.")]))
    assert code == 2 and "Ask" not in saved


def test_two_saves_adding_to_left_out_at_once_both_keep_their_names(config, monkeypatch):
    # Two hooks finishing together: the first has read the file but not yet written it when
    # the second starts. Without the lock the first writes back only its own name.
    import threading

    first_read, go = threading.Event(), threading.Event()
    real_read = slack_inbox.read_left_out

    def slow_read(data):
        found = real_read(data)
        if threading.current_thread().name == "first":
            first_read.set()
            go.wait(5)
        return found

    monkeypatch.setattr(slack_inbox, "read_left_out", slow_read)
    data = config.data_dir
    first = threading.Thread(
        target=slack_inbox.record_left_out, args=(data, {"U00000001": {"Alex"}}), name="first"
    )
    second = threading.Thread(
        target=slack_inbox.record_left_out, args=(data, {"U00000004": {"Jo"}}), name="second"
    )
    first.start()
    assert first_read.wait(5)
    second.start()
    second.join(0.5)  # it waits for the first, rather than writing over it
    go.set()
    first.join(5)
    second.join(5)
    assert real_read(data) == {"U00000001": ["Alex"], "U00000004": ["Jo"]}
    assert not (data / "slack" / "left_out.json.lock").exists()


def test_a_save_waits_only_briefly_for_a_lock_left_behind(config, monkeypatch, capsys):
    monkeypatch.setattr(slack_inbox, "LEFT_OUT_WAIT_SECONDS", 0.1)
    lock = config.data_dir / "slack" / "left_out.json.lock"
    lock.parent.mkdir(parents=True)
    lock.touch()
    opted = replace(config, slack_opted_out=(OPTED_OUT,))
    begin(opted, ["example-channel=C00000001"], now=T0)
    assert save(opted, payload(response=connector_result("read_channel.txt")), now=T0) == 2
    assert inbox_files(config) == []
    assert "left_out.json.lock" in capsys.readouterr().err


@pytest.mark.parametrize(
    "text",
    [
        "Channel: #example-channel (C00000001)\nAlex Example: SECRET text\n",
        "Channel: #example-channel (C00000001)\n\nAlex Example: SECRET text\n\n"
        f"=== Message from {SAM} at 2026-10-01 09:00:00 CDT ===\n"
        "Message TS: 1790864040.000100\nHello.\n",
    ],
)
def test_text_the_parser_cant_split_into_messages_isnt_saved_while_anyone_opted_out(
    config, capsys, text
):
    opted = replace(config, slack_opted_out=(OPTED_OUT,))
    begin(opted, ["example-channel=C00000001"], now=T0)
    assert save(opted, payload(response=wrapped(text)), now=T0) == 2
    assert inbox_files(config) == []
    assert "couldn't split into messages" in capsys.readouterr().err


def test_a_thread_read_with_text_but_no_messages_isnt_saved_while_anyone_opted_out(config):
    code, saved = save_thread(config, "Alex Example: SECRET text\n")
    assert code == 2 and "SECRET" not in saved


def test_an_empty_page_still_saves_while_anyone_opted_out(config):
    opted = replace(config, slack_opted_out=(OPTED_OUT,))
    begin(opted, ["example-channel=C00000001"], now=T0)
    assert save(opted, payload(), now=T0) == 0  # the channel line alone
    assert save(opted, thread_payload(wrapped("")), now=T0) == 0
    assert len(inbox_files(config)) == 2


# Decision 2 on #130: a channel listed by ID. begin takes it bare, and the save hook learns
# its name from the first read, whose ID must match. Only listed channels are ever saved.
@pytest.fixture
def by_id(config):
    return replace(config, slack_channels=(), slack_channel_ids=(CHANNEL,))


def test_begin_takes_a_bare_id_for_a_channel_listed_by_id(by_id):
    begin(by_id, [CHANNEL], now=T0)
    assert open_run(by_id.data_dir).channels == {CHANNEL: ""}


def test_begin_takes_name_and_id_for_a_channel_listed_by_id_but_learns_the_name(by_id):
    begin(by_id, [f"some-name={CHANNEL}"], now=T0)
    assert open_run(by_id.data_dir).channels == {CHANNEL: ""}


@pytest.mark.parametrize("pair", ["C00000009", "example-channel=C00000009"])
def test_begin_refuses_an_id_that_isnt_listed_without_naming_it(by_id, pair):
    with pytest.raises(SlackExportError, match="CON-1") as e:
        begin(by_id, [pair], now=T0)
    assert "C00000009" not in str(e.value)


def test_begin_refuses_a_bare_id_for_a_channel_listed_only_by_name(config):
    with pytest.raises(SlackExportError, match="CON-1"):
        begin(config, [CHANNEL], now=T0)


def test_the_first_read_of_a_channel_listed_by_id_records_its_name(by_id):
    begin(by_id, [CHANNEL], now=T0)
    assert save(by_id, payload(), now=T0) == 0
    assert open_run(by_id.data_dir).channels == {CHANNEL: "example-channel"}
    assert slack_inbox.run_channel_names(by_id.data_dir) == {CHANNEL: "example-channel"}
    # After a rename, the name must match the one now recorded.
    response = [
        {"type": "text", "text": json.dumps({"messages": "Channel: #renamed (C00000001)\n"})}
    ]
    assert save(by_id, payload(response=response, call="toolu_0002"), now=T0) == 2


@pytest.mark.parametrize(
    "header", ["Channel: #example-channel (C00000009)\n", "no header at all\n"]
)
def test_a_read_of_another_channel_is_refused_for_a_channel_listed_by_id(by_id, capsys, header):
    begin(by_id, [CHANNEL], now=T0)
    response = [{"type": "text", "text": json.dumps({"messages": header})}]
    assert save(by_id, payload(response=response), now=T0) == 2
    err = capsys.readouterr().err
    assert "CON-1" in err and "listed by its ID" in err and CHANNEL not in err
    assert inbox_files(by_id) == []
    assert open_run(by_id.data_dir).channels == {CHANNEL: ""}


def test_a_thread_before_the_first_read_is_refused_for_a_channel_listed_by_id(by_id, capsys):
    begin(by_id, [CHANNEL], now=T0)
    assert save(by_id, payload(tool="slack_read_thread"), now=T0) == 2
    err = capsys.readouterr().err
    assert "before the channel" in err and CHANNEL not in err


def test_a_run_with_no_name_yet_never_hides_a_known_name(by_id):
    begin(by_id, [CHANNEL], now=T0)
    assert save(by_id, payload(), now=T0) == 0
    abort(by_id)
    begin(by_id, [CHANNEL], now=T0 + timedelta(hours=1))  # open, nothing read yet
    assert slack_inbox.run_channel_names(by_id.data_dir) == {CHANNEL: "example-channel"}


def test_the_channels_step_lists_names_and_ids(tmp_path, capsys, monkeypatch):
    data = (tmp_path / "data").as_posix()
    path = tmp_path / "config.toml"
    path.write_text(
        f'[sources]\nslack_channels = ["example-channel", "C00000002"]\n[local]\n'
        f'data_dir = "{data}"\n',
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    assert cli.main(["discover", "slack", "channels"]) == 0
    assert capsys.readouterr().out.splitlines()[1:] == ["example-channel", "C00000002"]


@pytest.mark.parametrize("value, under", [("1", True), ("0", False), ("", False), (None, False)])
def test_the_channels_step_says_when_its_under_the_export(
    tmp_path, capsys, monkeypatch, value, under
):
    # #159: the first line tells /slack-export to end with the line to type, nothing else.
    data = (tmp_path / "data").as_posix()
    (tmp_path / "config.toml").write_text(
        f'[sources]\nslack_channels = ["example-channel"]\n[local]\ndata_dir = "{data}"\n',
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    if value is not None:
        monkeypatch.setenv("DIFFDATA_EXPORT", value)
    assert cli.main(["discover", "slack", "channels"]) == 0
    lines = capsys.readouterr().out.splitlines()
    if under:
        assert lines[0] == "Under diffdata export."
        lines = lines[1:]
    assert lines[0].startswith("Opted-in channels, from ") and lines[1:] == ["example-channel"]


def test_two_names_learned_together_are_both_kept(config):
    by_id = replace(config, slack_channels=(), slack_channel_ids=(CHANNEL, "C00000002"))
    begin(by_id, [CHANNEL, "C00000002"], now=T0)
    run_id = open_run(by_id.data_dir).run_id
    slack_inbox.record_channel_name(by_id.data_dir, run_id, CHANNEL, "example-channel")
    slack_inbox.record_channel_name(by_id.data_dir, run_id, "C00000002", "other")
    assert open_run(by_id.data_dir).channels == {CHANNEL: "example-channel", "C00000002": "other"}


def test_a_held_run_lock_stops_the_save_and_says_so(config, monkeypatch, capsys):
    by_id = replace(config, slack_channels=(), slack_channel_ids=(CHANNEL,))
    begin(by_id, [CHANNEL], now=T0)
    monkeypatch.setattr(slack_inbox, "LEFT_OUT_WAIT_SECONDS", 0.1)
    lock = slack_inbox.run_path(by_id.data_dir).with_name("run.json.lock")
    lock.write_text("", encoding="utf-8")
    assert save(by_id, payload(), now=T0) == 2
    assert "run.json.lock" in capsys.readouterr().err
    assert open_run(by_id.data_dir).channels == {CHANNEL: ""}
    assert inbox_files(by_id) == []  # no read saved without its channel's name


def test_names_learned_by_overlapping_saves_are_both_kept(config, monkeypatch):
    """A second hook starts while the first holds the run: it must wait, then add its name
    to the run as the first left it."""
    import threading
    import time

    by_id = replace(config, slack_channels=(), slack_channel_ids=(CHANNEL, "C00000002"))
    begin(by_id, [CHANNEL, "C00000002"], now=T0)
    run_id = open_run(by_id.data_dir).run_id
    real_open_run = slack_inbox.open_run
    second: list[threading.Thread] = []

    def open_run_then_overlap(data):
        found = real_open_run(data)
        if not second:
            other = threading.Thread(
                target=slack_inbox.record_channel_name,
                args=(by_id.data_dir, run_id, "C00000002", "other"),
            )
            second.append(other)
            other.start()
            time.sleep(0.2)  # the second hook is now waiting, or racing
        return found

    monkeypatch.setattr(slack_inbox, "open_run", open_run_then_overlap)
    slack_inbox.record_channel_name(by_id.data_dir, run_id, CHANNEL, "example-channel")
    second[0].join(timeout=5)
    assert real_open_run(by_id.data_dir).channels == {
        CHANNEL: "example-channel",
        "C00000002": "other",
    }


def test_the_channels_step_keeps_config_order(tmp_path, capsys, monkeypatch):
    data = (tmp_path / "data").as_posix()
    path = tmp_path / "config.toml"
    path.write_text(
        f'[sources]\nslack_channels = ["C00000002", "example-channel"]\n[local]\n'
        f'data_dir = "{data}"\n',
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    assert cli.main(["discover", "slack", "channels"]) == 0
    assert capsys.readouterr().out.splitlines()[1:] == ["C00000002", "example-channel"]


# CON-5, must-refuse 17 on #130: a group DM is never saved, whether listed by ID or name.
def group_dm_read(channel=CHANNEL):
    header = f"Channel: #mpdm-alex--sam--kim-1 ({channel})\n"
    return [{"type": "text", "text": json.dumps({"messages": header})}]


def test_a_group_dm_listed_by_id_is_refused_at_its_first_read(by_id, capsys):
    begin(by_id, [CHANNEL], now=T0)
    assert save(by_id, payload(response=group_dm_read()), now=T0) == 2
    err = capsys.readouterr().err
    assert "group DM" in err and "CON-5" in err and "alex" not in err
    assert inbox_files(by_id) == []
    assert open_run(by_id.data_dir).channels == {CHANNEL: ""}
    # Its threads can't be saved either: the channel never passed its check.
    assert save(by_id, payload(tool="slack_read_thread", call="toolu_0002"), now=T0) == 2


def test_begin_refuses_a_group_dm_name(config):
    group = replace(config, slack_channels=("mpdm-alex--sam-1",))
    with pytest.raises(SlackExportError, match="CON-5"):
        begin(group, [f"mpdm-alex--sam-1={CHANNEL}"], now=T0)
