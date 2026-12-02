"""A canvas Slack refuses or can't find doesn't stop the export (#179, PR 1): Claude records
it with `discover slack canvas-unreadable`, the build warns, and the next export tries it
again. Synthetic fixtures only."""

import json
import re
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from diffdata import cli
from diffdata.collect import slack_canvas
from diffdata.common.config import Config
from diffdata.consent import approvals
from diffdata.discover import references
from diffdata.discover.slack_export import build, canvases_due
from diffdata.discover.slack_inbox import (
    SlackExportError,
    abort,
    begin,
    canvas_unreadable,
    open_run,
    run_path,
    save,
    unreadable_dir,
    write_json,
)
from diffdata.discover.slack_state import read_state

LISTED = "F00000003"  # listed in config.toml
APPROVED = "F00000004"  # approved at review
UNLISTED = "F00000008"  # neither
CHANNEL = "C00000001"
T0 = datetime(2026, 10, 4, 12, 0, tzinfo=UTC)
ROOT = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).parent / "fixtures" / "slack"
WARNING = (
    "1 canvas couldn't be read: Slack refused access or couldn't find it. If it was deleted "
    "or you no longer have access, withdraw it after this export with: uv run diffdata "
    "consent withdraw"
)
# What Claude Code shows when the canvas read itself fails, made up in the observed shape.
SLACK_ERROR = "Failed to run tool: execution_failed: access_denied"


def make_config(folder: Path) -> Config:
    config = Config(
        data_dir=folder / "data",
        path=folder / "fake-diffdata" / "config.toml",
        slack_channels=("example-channel",),
        slack_notices=(("example-channel", "none"),),
        slack_workspace_url="https://example.slack.com",
        slack_canvases=(LISTED,),
    )
    config.path.parent.mkdir(parents=True)
    key = approvals.CANVAS_PREFIX + APPROVED
    approvals.record(approvals.approvals_file(config), [(key, "approved")], "all", T0)
    return config


@pytest.fixture
def config(tmp_path):
    return make_config(tmp_path)


@pytest.fixture
def start(slack_hook, slack_response):
    """Begin a run, read the channel and its thread, and run canvases-due: both canvases are
    due, since neither has been read."""

    def run(config, when=T0, test=False):
        begin(config, ["example-channel=C00000001"], now=when, test=test)
        channel = slack_hook(
            "slack_read_channel",
            {"channel_id": CHANNEL},
            slack_response("read_channel.txt"),
            f"toolu_ch{when:%d%H%M}",
        )
        thread = slack_hook(
            "slack_read_thread",
            {"channel_id": CHANNEL, "message_ts": "1790864040.000100"},
            slack_response("read_thread.txt"),
            f"toolu_th{when:%d%H%M}",
        )
        assert save(config, channel, now=when) == 0
        assert save(config, thread, now=when) == 0
        canvases_due(config, now=when + timedelta(minutes=1))

    return run


@pytest.fixture
def read_canvas(slack_hook):
    def run(config, canvas, when=T0):
        text = (FIXTURES / "read_canvas_v1.json").read_text(encoding="utf-8")
        text = text.replace("F00000003", canvas)
        response = [{"type": "text", "text": text}]
        payload = slack_hook(
            "slack_read_canvas", {"canvas_id": canvas}, response, f"toolu_{canvas}"
        )
        assert save(config, payload, now=when + timedelta(minutes=2)) == 0

    return run


def recorded(config) -> list[Path]:
    return sorted(unreadable_dir(config.data_dir).rglob("*")) if config.data_dir.exists() else []


def approvals_bytes(config) -> bytes:
    return approvals.approvals_file(config).read_bytes()


# Recording, then the build's warning


def test_a_refused_canvas_is_recorded_and_the_build_warns(config, start, read_canvas):
    start(config)
    assert open_run(config.data_dir).due == [LISTED, APPROVED]
    note = canvas_unreadable(config, APPROVED, "refused", now=T0 + timedelta(minutes=2))
    assert "Recorded 1 canvas" in note and APPROVED not in note
    read_canvas(config, LISTED)
    [path] = [p for p in recorded(config) if p.is_file()]
    assert path == unreadable_dir(config.data_dir) / "20261004T120000Z" / f"{APPROVED}.json"
    assert json.loads(path.read_text(encoding="utf-8")) == {
        "canvas_id": APPROVED,
        "recorded_at": "2026-10-04T12:02:00Z",
        "kind": "refused",
    }
    built = build(config)
    assert WARNING in built.split("\n")
    assert "This run saved reads for 1 of 2 due canvas(es), 2 listed or approved." in built
    assert built.endswith("Closed export run 20261004T120000Z.")
    assert APPROVED not in built and LISTED not in built  # counts only


def test_two_unreadable_canvases_are_counted_together(config, start):
    start(config)
    canvas_unreadable(config, LISTED, "missing", now=T0 + timedelta(minutes=2))
    canvas_unreadable(config, APPROVED, "refused", now=T0 + timedelta(minutes=2))
    built = build(config)
    assert "2 canvases couldn't be read: Slack refused access or couldn't find them." in built
    assert WARNING not in built


def test_no_warning_without_a_record(config, start, read_canvas):
    start(config)
    read_canvas(config, LISTED)
    read_canvas(config, APPROVED)
    assert "couldn't be read" not in build(config)


def test_a_test_run_records_its_one_canvas_and_still_builds(config, start):
    # /slack-export test reads only the first due canvas, so only that one may be recorded.
    start(config, test=True)
    with pytest.raises(SlackExportError, match="isn't one canvases-due listed"):
        canvas_unreadable(config, APPROVED, "refused", now=T0 + timedelta(minutes=2))
    canvas_unreadable(config, LISTED, "refused", now=T0 + timedelta(minutes=2))
    built = build(config)
    assert WARNING in built and "Closed export run" in built


# Must refuse 1: a canvas this run isn't reading, and anything that isn't a plain due canvas


@pytest.mark.parametrize(
    "canvas",
    [UNLISTED, "", "f00000004", "F00000004 ", "F00000004\n", "../F00000004", "F0000000/4", "-F"],
)
def test_must_refuse_1_a_canvas_this_run_doesnt_read_is_never_recorded(config, start, canvas):
    start(config)
    with pytest.raises(SlackExportError, match="isn't one canvases-due listed"):
        canvas_unreadable(config, canvas, "refused", now=T0 + timedelta(minutes=2))
    assert recorded(config) == []


def test_must_refuse_1_a_listed_canvas_that_isnt_due_is_refused(config, start):
    start(config)
    run = open_run(config.data_dir)
    run.due = [LISTED]  # as when the approved canvas hasn't changed since its last read
    write_json(run_path(config.data_dir), asdict(run))
    with pytest.raises(SlackExportError, match="isn't one canvases-due listed"):
        canvas_unreadable(config, APPROVED, "refused", now=T0 + timedelta(minutes=2))
    assert recorded(config) == []


def test_must_refuse_1_before_canvases_due_nothing_is_recorded(config):
    begin(config, ["example-channel=C00000001"], now=T0)
    with pytest.raises(SlackExportError, match="isn't one canvases-due listed"):
        canvas_unreadable(config, LISTED, "refused", now=T0 + timedelta(minutes=1))
    assert recorded(config) == []


def test_must_refuse_1_an_odd_id_in_a_changed_run_file_is_refused(config, start):
    # Even if run.json were edited, the ID must look like a canvas ID before it names a file.
    start(config)
    run = open_run(config.data_dir)
    run.canvases.append("../../outside")
    run.due.append("../../outside")
    write_json(run_path(config.data_dir), asdict(run))
    with pytest.raises(SlackExportError, match="isn't one canvases-due listed"):
        canvas_unreadable(config, "../../outside", "refused", now=T0 + timedelta(minutes=2))
    assert recorded(config) == []
    assert not (config.data_dir / "slack" / "outside.json").exists()


@pytest.mark.parametrize("closed", ["none", "aborted", "built", "expired"])
def test_without_an_open_run_nothing_is_recorded(config, start, closed):
    when = T0 + timedelta(minutes=2)
    if closed != "none":
        start(config)
    if closed == "aborted":
        abort(config)
    elif closed == "built":
        build(config)
    elif closed == "expired":
        when = T0 + timedelta(minutes=61)
    with pytest.raises(SlackExportError, match="No export run is open"):
        canvas_unreadable(config, LISTED, "refused", now=when)
    assert recorded(config) == []


# Must refuse 2 and 3: only the two words, never Slack's error text


@pytest.mark.parametrize(
    "kind",
    ["", "Refused", "denied", "access_denied", "ratelimited", "refused missing", SLACK_ERROR],
)
def test_must_refuse_2_an_unknown_kind_is_refused(config, start, kind):
    start(config)
    with pytest.raises(SlackExportError, match='"refused" or "missing"') as refusal:
        canvas_unreadable(config, LISTED, kind, now=T0 + timedelta(minutes=2))
    assert recorded(config) == []
    if kind:
        assert kind not in str(refusal.value)


def write_cli_config(tmp_path: Path) -> None:
    data = (tmp_path / "data").as_posix()
    (tmp_path / "config.toml").write_text(
        f'[sources]\nslack_channels = ["example-channel"]\nslack_canvases = ["{LISTED}"]\n'
        'slack_notices = { "example-channel" = "none" }\n'
        'slack_workspace_url = "https://example.slack.com"\n'
        f'[local]\ndata_dir = "{data}"\n',
        encoding="utf-8",
    )


def test_must_refuse_3_the_cli_saves_and_shows_nothing_from_the_error(
    tmp_path, monkeypatch, capsys
):
    write_cli_config(tmp_path)
    monkeypatch.chdir(tmp_path)
    assert cli.main(["discover", "slack", "begin", "example-channel=C00000001"]) == 0
    assert cli.main(["discover", "slack", "canvases-due"]) == 0
    capsys.readouterr()
    step = ["discover", "slack", "canvas-unreadable", LISTED]
    assert cli.main([*step, SLACK_ERROR]) == 1
    out, err = capsys.readouterr()
    assert SLACK_ERROR not in out + err and "access_denied" not in out + err
    assert cli.main([*step, "refused"]) == 0
    out, _ = capsys.readouterr()
    assert out.startswith("Recorded 1 canvas") and LISTED not in out
    saved = [p for p in (tmp_path / "data").rglob("*") if p.is_file()]
    assert not any("access_denied" in p.read_text(encoding="utf-8") for p in saved)
    [path] = (tmp_path / "data" / "slack" / "unreadable-canvases").rglob("*.json")
    assert set(json.loads(path.read_text(encoding="utf-8"))) == {
        "canvas_id",
        "recorded_at",
        "kind",
    }


# Must refuse 4: the approvals file never changes; and the canvas stays due


def test_must_refuse_4_the_approvals_file_is_unchanged_and_the_canvas_is_due_again(
    config, start, read_canvas
):
    before = approvals_bytes(config)
    start(config)
    canvas_unreadable(config, APPROVED, "missing", now=T0 + timedelta(minutes=2))
    read_canvas(config, LISTED)
    build(config)
    assert approvals_bytes(config) == before
    assert approvals.approved_canvases(config) == [APPROVED]  # nothing withdrawn
    # It doesn't look read: no saved read, so the export's canvas rounds and the next run's
    # canvases-due still want it.
    assert slack_canvas.last_read(config.data_dir, APPROVED) is None
    assert references.canvases_read(config.data_dir) == {LISTED}
    later = T0 + timedelta(hours=1)
    begin(config, ["example-channel=C00000001"], now=later)
    due = canvases_due(config, now=later)
    assert APPROVED in open_run(config.data_dir).due
    assert "1 never read" in due and APPROVED in due  # the listed one is due too: no search
    assert approvals_bytes(config) == before


# Must refuse 5: start points don't move, or stay, because of it


def test_must_refuse_5_start_points_are_the_same_with_or_without_an_unreadable_canvas(
    tmp_path, start, read_canvas
):
    reports, states = [], []
    for name, unreadable in (("with", True), ("without", False)):
        config = make_config(tmp_path / name)
        start(config)
        read_canvas(config, LISTED)
        if unreadable:
            canvas_unreadable(config, APPROVED, "refused", now=T0 + timedelta(minutes=2))
        built = build(config).split("\n")
        reports.append([line for line in built if "start point" in line])
        states.append(read_state(config.data_dir))
    assert reports[0] == reports[1] == ["1 of 1 channel(s) moved their start point forward."]
    assert states[0] == states[1] and CHANNEL in states[0]


# The command file


def slack_export_text() -> str:
    return (ROOT / ".claude" / "commands" / "slack-export.md").read_text(encoding="utf-8")


def test_must_refuse_2_step_8_skips_only_the_intended_error_codes():
    body = slack_export_text()
    step = body[body.index("8. **Read each canvas") : body.index("9. **Build.**")]
    bullets = [line for line in step.split("\n") if line.startswith("   - ")]
    codes = {line: re.findall(r"`([a-z_]+)`", line.split(": run ")[0]) for line in bullets}
    assert list(codes.values()) == [
        ["access_denied"],
        ["not_found", "canvas_not_found", "file_not_found", "file_deleted"],
    ]
    assert bullets[0].endswith("refused`") and bullets[1].endswith("missing`")
    assert "Only these exact codes are skipped. Any other error still stops the export" in step
    assert "never any of the error's text" in step and "If you aren't sure, stop." in step
    for stops in ("rate limit", "sign-in or token error", "timeout", "`diffdata:` message"):
        assert stops in step
    rules = body[body.index("- **Stop on a hook error") :]
    assert rules.startswith(
        "- **Stop on a hook error or a missing note.** The only exception is a canvas read that "
        "fails with one of the exact error codes in step 8."
    )


def test_the_command_may_run_the_new_step_and_nothing_new_from_slack():
    frontmatter = slack_export_text().split("\n---\n", 1)[0]
    tools = re.search(r"^allowed-tools: (.+)$", frontmatter, re.MULTILINE)[1]
    assert tools.endswith(" Bash(uv run diffdata discover slack *)")
    assert "canvas-unreadable" not in frontmatter and "slack_read_file" not in tools


def test_the_warning_is_never_left_out_of_the_short_message():
    body = slack_export_text()
    step = body[body.index("9. **Build.**") : body.index("10. **Waiting for review.**")]
    assert "(a canvas read recorded under step 8 doesn't count as a failure)" in step
    assert (
        "The line with `couldn't be read: Slack refused access` is a warning: always copy it "
        "whole, with the command it ends with. That command is for after the export, so step "
        "11's \"no commands\" doesn't apply to it." in step
    )
    routine = step[step.index("Leave out only these routine lines") :].split(".")[0]
    assert "couldn't be read" not in routine
    assert "couldn't be read: Slack refused access" in WARNING


def test_only_the_newest_built_run_not_a_test_counts_for_the_rounds(tmp_path):
    from diffdata.discover.slack_inbox import slack_dir, unreadable_after_last_build

    data = tmp_path / "data"

    def run_file(run_id, why="built", test=False, closed="2026-10-04T12:00:00Z", *canvases):
        write_json(slack_dir(data) / "runs" / f"{run_id}.json", {
            "run_id": run_id, "closed_why": why, "test": test, "closed_at": closed
        })  # fmt: skip
        for canvas in canvases:
            write_json(unreadable_dir(data) / run_id / f"{canvas}.json", {})

    assert unreadable_after_last_build(data) == set()
    run_file("20261004T110000Z", "built", False, "2026-10-04T11:05:00Z", LISTED)
    assert unreadable_after_last_build(data) == {LISTED}
    run_file("20261004T120000Z", "built", True, "2026-10-04T12:05:00Z", APPROVED)  # a test
    run_file("20261004T130000Z", "aborted", False, "2026-10-04T13:05:00Z", APPROVED)
    assert unreadable_after_last_build(data) == {LISTED}
    run_file("20261004T140000Z", "built", False, "2026-10-04T14:05:00Z")  # read them all
    assert unreadable_after_last_build(data) == set()
    run_file("not-a-run", "built", False, "2026-10-04T15:05:00Z", LISTED)  # ignored
    assert unreadable_after_last_build(data) == set()


def test_a_canvas_recorded_and_then_read_in_the_same_run_gives_no_warning(
    config, start, read_canvas
):
    start(config)
    canvas_unreadable(config, LISTED, "missing", now=T0 + timedelta(minutes=1))
    read_canvas(config, LISTED)  # a second try worked
    assert "couldn't be read" not in build(config)
