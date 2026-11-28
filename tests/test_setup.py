"""`diffdata setup` (#130, team file from #132). One test or more per must-refuse item.

Every test runs in a fake home: HOME and USERPROFILE point at a temporary folder, and
config.toml's place is inside it. No test reads the real ~/.diffdata/. The team file, its key
and its client file are made up, with a marker that must never show in what setup prints.
Names are examples only.
"""

import json
import os
import re
import shlex
import socket
import stat
import tomllib
from pathlib import Path, PurePosixPath, PureWindowsPath

import pytest

from diffdata import cli
from diffdata.common import config as config_module
from diffdata.common import history, setup
from diffdata.common.setup import PSEUDONYM, Prompter, SetupError
from diffdata.store import push

LINK = "https://example.slack.com/archives/C00000002"
MARKER = "MADE-UP-KEY-MARKER"
KEY = {
    "type": "service_account",
    "private_key": f"-----BEGIN PRIVATE KEY-----\n{MARKER}\n-----END PRIVATE KEY-----\n",
    "client_email": f"{MARKER.lower()}@example-project.iam.gserviceaccount.com",
    "project_id": MARKER.lower(),
}
CLIENT = {"installed": {"client_id": f"{MARKER}.apps.example", "client_secret": MARKER}}
VALUES = {"bucket": "example-bucket", "folder": "team-a", "project": "example-project"}
POSIX = pytest.mark.skipif(os.name == "nt", reason="file modes are for macOS and Linux")


class Script(Prompter):
    """Answers in order, and everything setup said and asked. The send_not_approved question
    (#150, item 5) takes its answers from `not_approved`, kept apart so the other answers stay
    in the order they were before it was added."""

    def __init__(self, *answers: str, not_approved: tuple[str, ...] = ("n",)):
        self.answers = list(answers)
        self.not_approved = list(not_approved)
        self.shown: list[str] = []
        super().__init__(ask=self._ask, say=self.shown.append)

    def _ask(self, question: str) -> str:
        self.shown.append(question)
        if question.startswith(setup.NOT_APPROVED_QUESTION):
            assert self.not_approved, f"setup asked more than the test answered: {question!r}"
            return self.not_approved.pop(0)
        assert self.answers, f"setup asked more than the test answered: {question!r}"
        return self.answers.pop(0)

    @property
    def text(self) -> str:
        return "\n".join(self.shown)


@pytest.fixture
def home(tmp_path, monkeypatch):
    """A fake home, with config.toml's place inside it, and a neutral current folder."""
    fake = tmp_path / "fakeperson"
    fake.mkdir()
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(fake))
    for name in ("USER", "USERNAME", "LOGNAME"):
        monkeypatch.setenv(name, "fakeperson")
    monkeypatch.setattr(
        config_module, "user_config_file", lambda: fake / ".diffdata" / "config.toml"
    )
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    return fake


def team_file(home: Path, name="team-a", client=True, **changes) -> Path:
    """A made-up team file in the fake Downloads folder."""
    data = {"format": "diffdata-team", "version": 1, **VALUES, "store_key": KEY}
    if client:
        data["google_client"] = CLIENT
    data.update(changes)
    data = {k: v for k, v in data.items() if v is not None}
    path = home / "Downloads" / f"{name}.diffdata-team.json"
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def settings(home: Path) -> Path:
    return home / ".diffdata" / "config.toml"


def no_picker(kind: str):
    return None


def fixed(char="k"):
    return lambda chars: char


def enters(channels: str) -> list[str]:
    """Enter at each channel's notice question (revision 6): no entry is written. A channel
    whose notice link was pasted isn't asked (#156)."""
    return [""] * (len(setup.parse_channels(channels)[0]) - len(setup.pasted_notices(channels)))


def quick_answers(channels: str = f"example-channel, {LINK}") -> list[str]:
    """Answers for a first setup with a team file (#163): the channels, Enter at each notice,
    then the workspace if no link gave it. Nothing else is asked, and the team file is then
    deleted with no question (#159)."""
    space = [] if "/archives/" in channels else ["example.slack.com"]
    return [channels, *enters(channels), *space]


def fresh_answers(channels: str = f"example-channel, {LINK}") -> list[str]:
    """Answers for `diffdata settings`' change (#163), one question at a time, after a short
    first setup (which `run` answers first): use the team values, the data folder, the
    channels, the workspace, Enter at each notice, the handle, write."""
    return ["y", "", channels, "example.slack.com", *enters(channels), "", "y"]


def run(
    home, *answers, team="default", picker=no_picker, choose=None, steps=None, not_approved=None
) -> tuple[int, Script]:
    """Run setup with these answers. On a first setup with a team file given, `steps` (the
    default) runs the short first setup with quick_answers() first, then `diffdata settings`'
    change, so `answers` go through each question in turn, as fresh_answers() does.
    steps=False runs the short first setup only."""
    if team == "default":
        team = team_file(home)
    if steps is None:
        steps = team is not None and not settings(home).exists()
    script = Script(*answers, not_approved=not_approved or ("n",) * 3)
    choose = choose or fixed()
    if steps:
        script.answers[:0] = quick_answers()
        assert setup.setup(team_file=team, prompter=script, picker=no_picker, choose=choose) == 0
        return setup.change(prompter=script, picker=picker, choose=choose), script
    code = setup.setup(team_file=team, prompter=script, picker=picker, choose=choose)
    return code, script


def change(home, *answers, picker=no_picker, choose=None, not_approved=None) -> tuple[int, Script]:
    """`diffdata settings`' change (#163), on the config.toml in place, with these answers."""
    script = Script(*answers, not_approved=not_approved or ("n",) * 3)
    code = setup.change(prompter=script, picker=picker, choose=choose or fixed())
    return code, script


def write_key(home: Path, mode: int = 0o600, data: dict | None = None) -> Path:
    key = home / ".diffdata" / "store-key.json"
    key.parent.mkdir(parents=True, exist_ok=True)
    key.write_text(json.dumps(data or KEY), encoding="utf-8")
    os.chmod(key, mode)
    return key


def no_marker(text: str) -> bool:
    return MARKER not in text and MARKER.lower() not in text


EXISTING = """\
# My own comment.
[sources]
slack_channels = ["old-channel"]
slack_workspace_url = "https://example.slack.com"
slack_canvases = ["F00000001"]
canvas_refresh_days = 3
google_docs = ["1AbCdEfGhIjKlMnOpQrStUvWx"]
slack_opted_out = ["U00000001", "W00000002"]
slack_notices.old-channel = "none"
slack_notices.C00000002 = "https://example.slack.com/archives/C00000002/p1790900000000000"
folders = []

[local]
data_dir = "{data}"

[store]
backend = "gcs"
bucket = "example-bucket"
folder = "team-a"
producer = "saved-handle-1"
project = "example-project"
send_not_approved = "yes"
"""

# `diffdata settings`' change (#163): use the old team values; keep the data folder; new
# channels; keep the workspace; Enter at the notice; keep the handle; write.
CHANGE = ["y", "", "new-channel", "", "", "", "y"]


def existing(home: Path) -> Path:
    path = settings(home)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(EXISTING.format(data=(home / "old-data").as_posix()), encoding="utf-8")
    return path


# --- a first setup -----------------------------------------------------------------------


def test_a_first_setup_writes_a_config_that_push_takes(home):
    code, script = run(home, *fresh_answers())
    assert code == 0
    raw = tomllib.loads(settings(home).read_text(encoding="utf-8"))
    assert raw["sources"]["slack_channels"] == ["example-channel", "C00000002"]
    assert raw["sources"]["slack_workspace_url"] == "https://example.slack.com"
    assert raw["local"]["data_dir"] == "~/diffdata-data"
    assert raw["store"] == {
        "backend": "gcs",
        **VALUES,
        "producer": "example-project-kkkk",
        "send_not_approved": "no",
    }
    config = config_module.load_config(settings(home))
    assert config.slack_channel_ids == ("C00000002",)
    assert setup.push.read_key(home / ".diffdata" / "store-key.json") == KEY
    assert json.loads((home / ".diffdata" / "google-client.json").read_text()) == CLIENT
    assert (home / "diffdata-data").is_dir()
    assert "/slack-export" in script.text


@POSIX
def test_the_settings_folder_config_and_data_folder_are_private(home):
    run(home, *fresh_answers())
    folder = settings(home).parent
    for name in ("config.toml", "store-key.json", "google-client.json"):
        assert stat.S_IMODE((folder / name).stat().st_mode) == 0o600
    assert stat.S_IMODE(folder.stat().st_mode) == 0o700
    assert stat.S_IMODE((home / "diffdata-data").stat().st_mode) == 0o700


def test_the_handle_is_called_a_pseudonym_when_it_is_offered(home):
    _, script = run(home, *fresh_answers())
    assert PSEUDONYM in script.shown
    assert script.shown.index(PSEUDONYM) < next(
        i for i, line in enumerate(script.shown) if line.startswith("Producer handle")
    )


def test_a_no_at_the_last_question_writes_nothing(home):
    path = existing(home)
    before = path.read_bytes()
    code, script = change(home, *CHANGE[:-1], "n")  # Write this? no
    assert code == 0
    assert path.read_bytes() == before
    assert not (path.parent / setup.BACKUP_NAME).exists()
    assert setup.NOTHING_WRITTEN in script.text


def test_a_team_file_with_no_google_client_still_works(home):
    code, _ = run(home, *fresh_answers(), team=team_file(home, client=False))
    assert code == 0
    assert (home / ".diffdata" / "store-key.json").exists()
    assert not (home / ".diffdata" / "google-client.json").exists()


def test_with_no_team_file_and_no_config_setup_asks_for_one(home):
    path = team_file(home)
    code, script = run(home, "", str(path), *quick_answers(), team=None)
    assert code == 0
    assert "Give the team file" in script.text
    assert sum(line.startswith("Team file's path") for line in script.shown) == 2


# --- must refuse 1: only a person at a terminal ------------------------------------------


def test_must_refuse_1_setup_wont_run_outside_a_terminal(home, capsys):
    assert cli.main(["setup", str(team_file(home))]) == 1
    assert "only runs in a terminal" in capsys.readouterr().err
    assert not settings(home).parent.exists()


def test_must_refuse_1_the_check_comes_before_anything_else(home, monkeypatch):
    called = []
    monkeypatch.setattr(setup, "setup", lambda **kw: called.append(kw) or 0)
    assert cli.main(["setup"]) == 1
    assert called == []


# --- must refuse 2 and 3: no overwrite without a yes, no setting dropped -----------------


def test_must_refuse_2_an_existing_config_is_kept_without_a_yes(home):
    path = existing(home)
    before = path.read_bytes()
    code, script = run(home, "n", team=None)  # Change it?
    assert code == 0
    assert path.read_bytes() == before
    assert not (path.parent / setup.BACKUP_NAME).exists()
    assert "passes diffdata's checks" in script.text


def test_must_refuse_2_a_team_file_isnt_used_without_changing_the_config(home):
    path = existing(home)
    before = path.read_bytes()
    code, script = run(home, "n")  # put the key in place anyway? no
    assert code == 0
    assert path.read_bytes() == before
    assert "uv run diffdata settings" in script.text
    assert not (home / ".diffdata" / "store-key.json").exists()


def test_must_refuse_2_and_3_a_change_keeps_a_backup_and_every_other_setting(home):
    path = existing(home)
    before = path.read_bytes()
    old = tomllib.loads(before.decode("utf-8"))
    code, _ = change(home, *CHANGE, not_approved=("y",))  # the old "yes", typed again
    assert code == 0
    assert (path.parent / setup.BACKUP_NAME).read_bytes() == before
    new = tomllib.loads(path.read_text(encoding="utf-8"))
    assert new["sources"]["slack_channels"] == ["new-channel"]
    old["sources"]["slack_channels"] = ["new-channel"]
    assert new == old  # slack_opted_out, slack_notices, canvases, docs, refresh days, ...
    assert new["sources"]["slack_notices"]["old-channel"] == "none"  # kept exactly (#118)


def test_a_rerun_says_typed_channels_replace_the_list(home):
    existing(home)
    _, script = change(home, *CHANGE)
    assert "what you type replaces this list" in script.text


def test_must_refuse_2_an_old_backup_is_replaced_only_on_a_second_yes(home):
    path = existing(home)
    backup = path.parent / setup.BACKUP_NAME
    backup.write_text("older backup\n", encoding="utf-8")
    before = path.read_bytes()
    code, script = change(home, *CHANGE, "n")
    assert code == 1
    assert path.read_bytes() == before
    assert backup.read_text(encoding="utf-8") == "older backup\n"
    assert setup.NOTHING_WRITTEN in script.text

    code, _ = change(home, *CHANGE, "y")
    assert code == 0
    assert backup.read_bytes() == before


@POSIX
def test_the_backup_is_private_and_replaces_the_old_one_in_one_step(home):
    path = existing(home)
    backup = path.parent / setup.BACKUP_NAME
    backup.write_text("older backup\n", encoding="utf-8")
    os.chmod(backup, 0o644)
    before = path.read_bytes()
    change(home, *CHANGE, "y")
    assert backup.read_bytes() == before
    assert stat.S_IMODE(backup.stat().st_mode) == 0o600
    assert not list(path.parent.glob(".config-bak-*"))


@POSIX
def test_a_backup_that_is_a_link_is_refused_and_its_target_kept(home):
    path = existing(home)
    target = home / "precious.txt"
    target.write_text("keep me\n", encoding="utf-8")
    (path.parent / setup.BACKUP_NAME).symlink_to(target)
    before = path.read_bytes()
    with pytest.raises(SetupError, match="is a link or a folder"):
        change(home, *CHANGE)
    assert target.read_text(encoding="utf-8") == "keep me\n"
    assert path.read_bytes() == before


@POSIX
def test_a_config_that_is_a_link_is_never_written_through(home):
    real = home / "elsewhere.toml"
    real.write_text(EXISTING.format(data=(home / "old-data").as_posix()), encoding="utf-8")
    settings(home).parent.mkdir(parents=True)
    settings(home).symlink_to(real)
    before = real.read_bytes()
    with pytest.raises(SetupError, match="is a link"):
        change(home, *CHANGE)
    assert real.read_bytes() == before
    assert settings(home).is_symlink()


def test_must_refuse_3_a_config_that_cant_be_read_is_never_replaced(home):
    path = settings(home)
    path.parent.mkdir(parents=True)
    path.write_text("[sources\nslack_opted_out = ['U00000001']\n", encoding="utf-8")
    with pytest.raises(SetupError, match="can't be read as TOML"):
        run(home)
    assert "U00000001" in path.read_text(encoding="utf-8")


def test_must_refuse_3_a_setting_setup_cant_write_again_stops_it(home):
    path = existing(home)
    path.write_text(path.read_text(encoding="utf-8") + "[extra]\nwhen = 1979-05-27\n")
    before = path.read_bytes()
    with pytest.raises(SetupError, match="can't keep when under"):
        change(home, *CHANGE)
    assert path.read_bytes() == before


@pytest.mark.parametrize(
    "value",
    ['quote " and back\\slash', "tab\tand new\nline", "café ☕", "del\x7fchar", "", "#[x]"],
)
def test_must_refuse_3_text_reads_back_exactly(value):
    raw = {"top": value, "sources": {"slack_channels": [value], "odd key": value, "n": 3}}
    assert tomllib.loads(setup.render(raw)) == raw


# --- must refuse 4 and 5: no file the tool refuses, no half file -------------------------


def test_must_refuse_4_a_config_the_tool_would_refuse_is_never_written(home):
    path = existing(home)
    # A misspelt opt-out key: load_config() refuses it, since it would leave no one out.
    path.write_text(path.read_text(encoding="utf-8").replace("folders = []", "slack_optout = []"))
    before = path.read_bytes()
    with pytest.raises(SetupError, match="don't pass diffdata's checks"):
        change(home, *CHANGE)
    assert path.read_bytes() == before
    assert sorted(p.name for p in path.parent.iterdir()) == ["config.toml", "config.toml.bak"]


def test_must_refuse_5_ctrl_c_while_writing_leaves_the_old_file(home, monkeypatch):
    path = existing(home)
    before = path.read_bytes()

    def interrupted(*args):
        raise KeyboardInterrupt

    monkeypatch.setattr(setup.os, "replace", interrupted)
    with pytest.raises(KeyboardInterrupt):
        change(home, *CHANGE)
    assert path.read_bytes() == before
    assert not list(path.parent.glob(".config-*"))


def test_an_os_error_after_the_write_says_the_config_was_written(home, monkeypatch):
    def cant_make(*args, **kwargs):
        raise PermissionError("made-up refusal")

    answers = fresh_answers()
    monkeypatch.setattr(setup, "install_team_file", cant_make)
    with pytest.raises(SetupError, match="was written, but then something failed"):
        run(home, *answers[:8])
    assert settings(home).exists()


# --- must refuse 6 and 17: only channels, typed or pasted --------------------------------


@pytest.mark.parametrize(
    "bad",
    [
        "a" * 81,  # too long
        "example/channel",
        "example.channel",
        "https://example.slack.com/docs/T00000001/F00000001",  # a canvas, not a channel
        f"{LINK}, https://other.slack.com/archives/C00000003",  # two workspaces
    ],
)
def test_must_refuse_6_a_channel_answer_that_isnt_channels_is_asked_again(home, bad):
    answers = quick_answers("example-channel")
    answers[0:1] = [bad, "example-channel"]
    code, script = run(home, *answers, steps=False)
    assert code == 0
    channels = tomllib.loads(settings(home).read_text())["sources"]["slack_channels"]
    assert channels == ["example-channel"]
    assert sum(line.startswith("Channels") for line in script.shown) == 2


@pytest.mark.parametrize(
    "dm",
    [
        "D00000001",  # a DM's ID
        "https://example.slack.com/archives/D00000001",
        "https://example.slack.com/archives/D00000001/p1700000000000100",
        "mpdm-alex--sam--kim-1",  # Slack's name for a group DM
        "#MPDM-alex--sam-1",
    ],
)
def test_must_refuse_17_a_dm_or_group_dm_is_never_listed(home, dm):
    answers = fresh_answers()
    answers[2:3] = [dm, "example-channel"]
    code, script = run(home, *answers)
    assert code == 0
    assert "direct message or a group DM" in script.text and "CON-5" in script.text
    channels = tomllib.loads(settings(home).read_text())["sources"]["slack_channels"]
    assert channels == ["example-channel"]


def test_must_refuse_6_no_channel_comes_from_the_team_file(home):
    code, _ = run(home, *fresh_answers("example-channel"))
    assert code == 0
    channels = tomllib.loads(settings(home).read_text())["sources"]["slack_channels"]
    assert channels == ["example-channel"]


def test_a_workspace_that_isnt_the_links_one_is_asked_again(home):
    answers = fresh_answers(LINK)
    answers[3:4] = ["https://other.slack.com", ""]
    code, script = run(home, *answers)
    assert code == 0
    assert "isn't the workspace your channel links are from" in script.text


@pytest.mark.parametrize("typed", ["example", "example.slack.com", "https://EXAMPLE.slack.com/"])
def test_the_workspace_address_can_be_typed_short(home, typed):
    answers = fresh_answers("example-channel")
    answers[3] = typed
    run(home, *answers)
    workspace = tomllib.loads(settings(home).read_text())["sources"]["slack_workspace_url"]
    assert workspace == "https://example.slack.com"


# --- must refuse 7: the data folder ------------------------------------------------------


@pytest.mark.parametrize("place", ["repo/data", "Dropbox/data"])
def test_must_refuse_7_a_chosen_folder_in_a_repo_or_synced_folder_is_refused(home, place):
    (home / "repo" / ".git").mkdir(parents=True)
    good = home / "good-data"
    picks = iter([home / place, good])
    answers = fresh_answers()
    answers[1:2] = ["c", ""]  # choose another; then use the good one
    code, script = run(home, *answers, picker=lambda kind: next(picks))
    assert code == 0
    assert "Choose another folder" in script.text
    assert tomllib.loads(settings(home).read_text())["local"]["data_dir"] == str(good)
    assert not (home / place).exists()


def test_must_refuse_7_a_refused_default_goes_straight_to_choosing(home, monkeypatch):
    path = team_file(home)
    synced = home / "OneDrive"
    synced.mkdir()
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(synced))
    typed = home / "typed-data"
    # The default is refused before any question, so no picker: the typed path; it's shown
    # again; Enter uses it. Then the short setup.
    code, script = run(home, str(typed), "", *quick_answers(), team=path, steps=False)
    assert code == 0
    assert "OneDrive" in script.text
    assert typed.is_dir()


def test_a_typed_relative_data_folder_is_saved_as_an_absolute_path(home):
    answers = fresh_answers()
    answers[1:2] = ["c", "../relative-data", ""]  # choose; no picker: type it; then use it
    code, _ = run(home, *answers)
    assert code == 0
    saved = tomllib.loads(settings(home).read_text())["local"]["data_dir"]
    assert saved == str((Path.cwd().parent / "relative-data").resolve())


def test_a_data_folder_that_is_a_file_is_asked_again(home):
    a_file = home / "a-file"
    a_file.write_text("x", encoding="utf-8")
    answers = fresh_answers()
    answers[1:2] = ["c", str(a_file), str(home / "good"), ""]  # refused: straight to typing
    code, script = run(home, *answers)
    assert code == 0
    assert "is a file, not a folder" in script.text
    assert tomllib.loads(settings(home).read_text())["local"]["data_dir"] == str(home / "good")


def test_a_settings_folder_in_a_synced_folder_is_refused_before_anything(home, monkeypatch):
    path = team_file(home)
    synced = home / "Dropbox" / ".diffdata" / "config.toml"
    monkeypatch.setattr(config_module, "user_config_file", lambda: synced)
    with pytest.raises(SetupError, match="synced folder"):
        run(home, team=path)
    assert not (home / "Dropbox").exists()


# --- must refuse 8: values push would refuse, and a team file that isn't one -------------


@pytest.mark.parametrize(
    ("changes", "named"),
    [
        ({"bucket": "Bad_Bucket"}, "bucket"),
        ({"folder": "team/a"}, "folder"),
        ({"project": None}, "no project"),
        ({"store_key": None}, "no store_key"),
        ({"extra": "x"}, "doesn't know"),
        ({"version": 2}, "version 1"),
        ({"version": True}, "version 1"),
        ({"format": "something-else"}, "isn't a diffdata team file"),
        ({"bucket": 3}, "must be text"),
        ({"store_key": {"type": "authorized_user", "refresh_token": MARKER}}, "store key"),
        ({"store_key": {**KEY, "token_uri": "https://example.com/token"}}, "store key"),
        ({"google_client": {"web": {"client_id": MARKER}}}, "Desktop app client"),
    ],
)
def test_must_refuse_8_a_bad_team_file_is_refused_without_quoting_it(home, changes, named):
    with pytest.raises(SetupError, match=named) as e:
        run(home, team=team_file(home, **changes))
    for value in ("Bad_Bucket", "team/a", "something-else"):
        assert value not in str(e.value)
    assert no_marker(str(e.value))
    assert not settings(home).parent.exists()


# Short ids: a test's id goes in an environment variable, which Windows caps at 32,767 characters.
@pytest.mark.parametrize(
    "content", ["not json", "[1, 2]", "x" * 300_000], ids=["not json", "a list", "too big"]
)
def test_must_refuse_8_a_file_that_isnt_json_or_is_too_big_is_refused(home, content):
    path = home / "Downloads" / "odd.diffdata-team.json"
    path.parent.mkdir()
    path.write_text(content, encoding="utf-8")
    with pytest.raises(SetupError, match="team file"):
        run(home, team=path)


@POSIX
def test_must_refuse_8_a_team_file_that_is_a_link_is_refused(home):
    real = team_file(home)
    link = home / "link.diffdata-team.json"
    link.symlink_to(real)
    with pytest.raises(SetupError, match="not a folder or a link"):
        run(home, team=link)


def test_must_refuse_8_a_bad_handle_is_asked_again(home):
    answers = fresh_answers()
    answers[6:7] = ["my name", "a/b", "team-a-1"]
    code, _ = run(home, *answers)
    assert code == 0
    assert tomllib.loads(settings(home).read_text())["store"]["producer"] == "team-a-1"


# --- must refuse 9, 10 and 18: the key and the client file -------------------------------


def test_must_refuse_9_and_18_nothing_from_the_key_or_client_file_is_shown(home, capsys):
    _, script = run(home, *fresh_answers())
    assert no_marker(script.text)
    assert no_marker(capsys.readouterr().out)


@POSIX
def test_must_refuse_10_a_key_others_can_read_changes_only_on_a_typed_yes(home):
    existing(home)
    key = write_key(home, mode=0o644)
    run(home, "", "n", team=None)  # chmod? Enter asks again, then no
    assert stat.S_IMODE(key.stat().st_mode) == 0o644
    run(home, "y", team=None)
    assert stat.S_IMODE(key.stat().st_mode) == 0o600


def test_must_refuse_18_a_different_key_is_replaced_only_on_a_typed_yes(home):
    other = {**KEY, "client_email": "other@example-project.iam.gserviceaccount.com"}
    key = write_key(home, data=other)
    before = key.read_bytes()
    # replace the key? no: so the team file is kept
    _, script = run(home, *quick_answers(), "n", steps=False)
    assert key.read_bytes() == before
    assert "Kept the team file" in script.text

    settings(home).unlink()
    run(home, *quick_answers(), "y", steps=False)
    assert setup.push.read_key(key) == KEY


def test_the_team_file_is_deleted_by_itself_once_its_parts_are_saved(home):
    # #159: no question; the key and client file are saved and read back first.
    path = team_file(home)
    _, script = run(home, *fresh_answers(), team=path)
    assert not path.exists()
    assert setup.push.read_key(home / ".diffdata" / "store-key.json") == KEY
    assert json.loads((home / ".diffdata" / "google-client.json").read_text()) == CLIENT
    assert "Deleted the team file from Downloads. Its key is saved in ~/.diffdata." in script.text
    assert not any(line.startswith("Delete the team file") for line in script.shown)


def test_a_team_file_outside_downloads_is_named_when_deleted(home):
    path = team_file(home)
    elsewhere = home / "team-a.diffdata-team.json"
    path.rename(elsewhere)
    _, script = run(home, *fresh_answers(), team=elsewhere)
    assert not elsewhere.exists()
    assert f"Deleted the team file at {elsewhere}. Its key is saved in ~/.diffdata." in (
        script.text
    )


def test_must_refuse_3_the_team_file_is_never_deleted_before_the_key_reads_back(home, monkeypatch):
    # Saved, but reading it back doesn't give the team's key: the team file stays.
    path = team_file(home)
    monkeypatch.setattr(setup, "read_back", lambda target, data, label: "made-up reason")
    _, script = run(home, *fresh_answers(), team=path)
    assert path.exists()
    assert "Kept the team file" in script.text and "Deleted" not in script.text


def test_must_refuse_3_the_key_is_read_back_from_its_place(home, monkeypatch):
    # Without the read-back, a key place that changed after the write would still delete it.
    path = team_file(home)
    real_install = setup.install_file

    def install_then_lose(prompter, target, data, label):
        done = real_install(prompter, target, data, label)
        if label == "store key":
            target.write_text("{}", encoding="utf-8")
        return done

    monkeypatch.setattr(setup, "install_file", install_then_lose)
    _, script = run(home, *fresh_answers(), team=path)
    assert path.exists()
    assert "Kept the team file" in script.text and "isn't the team file's" in script.text


@POSIX
def test_must_refuse_3_a_team_file_that_became_a_link_is_never_deleted(home, monkeypatch):
    path = team_file(home)
    real = path.with_name("real.json")
    real_install = setup.install_file

    def swap_for_a_link(prompter, target, data, label):
        done = real_install(prompter, target, data, label)
        if label == "store key" and not path.is_symlink():
            path.rename(real)
            path.symlink_to(real)
        return done

    monkeypatch.setattr(setup, "install_file", swap_for_a_link)
    _, script = run(home, *fresh_answers(), team=path)
    assert path.is_symlink() and real.exists()
    assert "Kept the team file" in script.text and "no longer one plain file" in script.text


@POSIX
def test_with_the_settings_folder_a_link_the_real_reason_is_given(home):
    # #160 re-review: the key goes in through the link, but can't be checked through it.
    real = home / "real-settings"
    real.mkdir()
    (home / ".diffdata").symlink_to(real)
    path = team_file(home)
    _, script = run(home, *fresh_answers(), team=path)
    assert path.exists()
    assert "Kept the team file" in script.text
    assert f"{home / '.diffdata'} is a link" in script.text
    assert "not in place" not in script.text


def test_must_refuse_3_a_team_file_that_became_a_folder_is_never_deleted(home, monkeypatch):
    path = team_file(home)
    real_install = setup.install_file

    def swap_for_a_folder(prompter, target, data, label):
        done = real_install(prompter, target, data, label)
        if label == "store key" and path.is_file():
            path.unlink()
            path.mkdir()
        return done

    monkeypatch.setattr(setup, "install_file", swap_for_a_folder)
    _, script = run(home, *fresh_answers(), team=path)
    assert path.is_dir()
    assert "no longer one plain file" in script.text


def test_must_refuse_3_a_team_file_with_a_second_hard_link_is_never_deleted(home, monkeypatch):
    path = team_file(home)
    real_install = setup.install_file

    def add_a_link(prompter, target, data, label):
        done = real_install(prompter, target, data, label)
        if label == "store key":
            os.link(path, home / "second-name.json")
        return done

    monkeypatch.setattr(setup, "install_file", add_a_link)
    _, script = run(home, *fresh_answers(), team=path)
    assert path.exists()
    assert "no longer one plain file" in script.text


def test_must_refuse_3_a_team_file_with_another_key_now_is_never_deleted(home, monkeypatch):
    path = team_file(home)
    real_install = setup.install_file

    def swap_contents(prompter, target, data, label):
        done = real_install(prompter, target, data, label)
        if label == "store key":
            team_file(home, store_key={**KEY, "private_key_id": "another"})
        return done

    monkeypatch.setattr(setup, "install_file", swap_contents)
    _, script = run(home, *fresh_answers(), team=path)
    assert path.exists()
    assert "no longer one plain file holding this key" in script.text


def test_a_team_file_that_cant_be_deleted_is_said_and_setup_goes_on(home, monkeypatch):
    path = team_file(home)
    real_unlink = Path.unlink

    def refuse(self, *args, **kwargs):
        if self == path:
            raise PermissionError(13, "Permission denied")
        return real_unlink(self, *args, **kwargs)

    monkeypatch.setattr(Path, "unlink", refuse)
    code, script = run(home, *fresh_answers(), team=path)
    assert code == 0 and path.exists()
    assert "Couldn't delete the team file from Downloads (Permission denied)." in script.text
    assert "Delete the team file yourself." in script.text
    assert "Store key found." in script.text  # it went on to the end


@pytest.mark.parametrize(
    ("repo", "go"),
    [
        (
            PurePosixPath("/home/fake person/diff's repo"),
            "  cd '/home/fake person/diff'\"'\"'s repo'",
        ),
        (PurePosixPath("/home/fake/repo"), "  cd /home/fake/repo"),
        (
            PureWindowsPath(r"C:\Users\fake person\diff's [repo]"),
            r"  Set-Location -LiteralPath 'C:\Users\fake person\diff''s [repo]'",
        ),
    ],
)
def test_the_last_lines_say_what_to_type_after_day_7(repo, go):
    windows = isinstance(repo, PureWindowsPath)
    assert setup.next_lines(repo, windows=windows) == [go, "  uv run diffdata export"]


def test_the_last_lines_name_this_repo():
    assert setup.next_lines(windows=False)[0] == f"  cd {shlex.quote(str(history.REPO))}"


def test_with_no_change_a_team_file_for_another_folder_is_kept(home):
    # #160 review: setup says to run it again with this file, so it must still be there.
    existing(home)
    path = team_file(home, folder="team-b")
    code, script = run(home, "y", team=path)  # put in place anyway? yes
    assert code == 0 and path.exists()
    assert "push will fail" in script.text and "Kept the team file" in script.text
    assert "Deleted the team file" not in script.text


def test_setups_last_lines_are_the_export(home):
    _, script = first(home, "none", "none")
    end = script.shown[script.shown.index(setup.DONE) :]
    assert end[0] == "Setup is done. To see or change your settings: uv run diffdata settings"
    assert end[1] == "After day 7, when the project team tells you, run:"
    assert end[2].startswith(("  cd ", "  Set-Location -LiteralPath ")), end[2]
    assert end[3] == "  uv run diffdata export"
    assert len(end) == 4
    assert "/slack-export" not in "\n".join(end)


@POSIX
def test_must_refuse_18_a_key_place_that_is_a_link_is_never_written_through(home):
    target = home / "precious.txt"
    target.write_text("keep me\n", encoding="utf-8")
    folder = home / ".diffdata"
    folder.mkdir()
    (folder / "store-key.json").symlink_to(target)
    team = team_file(home)
    _, script = run(home, *fresh_answers(), team=team)
    assert target.read_text(encoding="utf-8") == "keep me\n"
    assert "store key wasn't put there" in script.text
    assert team.exists()


def test_must_refuse_18_a_key_write_cut_short_leaves_no_key(home, monkeypatch):
    key = home / ".diffdata" / "store-key.json"
    real_open, real_fdopen = setup.os.open, setup.os.fdopen
    key_fds = []

    def open_and_note(path, flags, *args):
        fd = real_open(path, flags, *args)
        if Path(path) == key:
            key_fds.append(fd)
        return fd

    class CutShort:
        def __init__(self, fd):
            self.fd = fd

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            os.close(self.fd)

        def write(self, data):
            raise KeyboardInterrupt

    def fdopen(fd, *args, **kwargs):
        return CutShort(fd) if fd in key_fds else real_fdopen(fd, *args, **kwargs)

    monkeypatch.setattr(setup.os, "open", open_and_note)
    monkeypatch.setattr(setup.os, "fdopen", fdopen)
    with pytest.raises(KeyboardInterrupt):
        run(home, *fresh_answers()[:8])
    assert key_fds and not key.exists()


def test_with_no_key_a_rerun_says_it_comes_in_the_team_file(home):
    existing(home)
    _, script = run(home, "n", team=None)
    assert "It comes in the team file" in script.text


# --- must refuse 11 and 12: no config moved, nothing sent --------------------------------


def test_must_refuse_11_a_second_config_here_stops_setup_and_stays(home):
    path = team_file(home)
    here = Path.cwd() / "config.toml"
    here.write_text("# a config in the current folder\n", encoding="utf-8")
    with pytest.raises(SetupError, match="Move that file away or delete it yourself"):
        run(home, team=path)
    assert here.read_text(encoding="utf-8") == "# a config in the current folder\n"
    assert not settings(home).exists()


def test_must_refuse_12_setup_makes_no_network_call(home, monkeypatch):
    def no_network(*args, **kwargs):
        raise AssertionError("setup opened a network connection")

    monkeypatch.setattr(socket, "socket", no_network)
    monkeypatch.setattr(socket, "create_connection", no_network)
    code, _ = run(home, *fresh_answers())
    assert code == 0


# --- must refuse 13 and 14: the handle ---------------------------------------------------


def test_must_refuse_13_the_default_handle_is_made_up(home):
    run(home, *fresh_answers(), choose=setup.secrets.choice)
    handle = tomllib.loads(settings(home).read_text())["store"]["producer"]
    assert handle.startswith("example-project-") and len(handle) == len("example-project-") + 4
    assert "fakeperson" not in handle


def test_must_refuse_13_a_long_project_name_still_gives_a_handle_push_takes():
    handle = setup.new_handle("p" * 64, fixed())
    assert setup.push.SEGMENT.fullmatch(handle)


def test_must_refuse_14_a_saved_handle_stays_the_default(home):
    existing(home)
    change(home, *CHANGE)
    assert tomllib.loads(settings(home).read_text())["store"]["producer"] == "saved-handle-1"


# --- must refuse 15 and 16: the team values ----------------------------------------------


def test_must_refuse_15_a_team_file_lying_around_is_never_read(home):
    for folder in (Path.cwd(), home / "Downloads", home / ".diffdata"):
        folder.mkdir(exist_ok=True)
        (folder / "found.diffdata-team.json").write_text(
            json.dumps({"format": "diffdata-team", "version": 1, "bucket": "found-bucket"}),
            encoding="utf-8",
        )
    path = team_file(home)
    code, script = run(home, str(path), *quick_answers(), team=None)
    assert code == 0
    assert "found" not in settings(home).read_text(encoding="utf-8")
    assert "Give the team file" in script.text


def test_must_refuse_15_a_rerun_offers_the_values_setup_wrote_before(home):
    existing(home)
    _, script = change(home, *CHANGE)
    assert "Your config.toml has these team values:" in script.text


def test_must_refuse_16_team_values_need_a_typed_yes(home):
    other = team_file(home, name="team-b", folder="team-b")
    # Enter alone asks again; no: give another file; yes to its values.
    answers = ["", "n", str(other), "y", *fresh_answers()[1:]]
    code, script = run(home, *answers)
    assert code == 0
    assert "Please type y or n." in script.text
    assert "bucket example-bucket, folder team-a" in script.text
    assert tomllib.loads(settings(home).read_text())["store"]["folder"] == "team-b"


def test_team_command_and_the_team_flag_are_gone(capsys):
    with pytest.raises(SystemExit):
        cli.main(["team-command", "--bucket", "x", "--folder", "y", "--project", "z"])
    with pytest.raises(SystemExit):
        cli.main(["setup", "--team", "bucket=x,folder=y,project=z"])


# --- revision 5: the short first setup ------------------------------------------------------


def asked(script: Script, start: str) -> int:
    return sum(line.startswith(start) for line in script.shown)


def test_a_short_first_setup_asks_only_for_the_channels(home):
    # #163: the channel answer is the opt-in; with a notice link pasted for each channel,
    # nothing else is asked, and everything else is the default.
    notice = f"{LINK}/p1790900000000000"
    code, script = run(home, notice, steps=False)
    assert code == 0
    assert script.answers == []
    assert [line for line in script.shown if line.endswith(": ")] == ["Channels: "]
    raw = tomllib.loads(settings(home).read_text(encoding="utf-8"))
    assert raw["sources"]["slack_channels"] == ["C00000002"]
    assert raw["sources"]["slack_notices"] == {"C00000002": notice}
    assert raw["sources"]["slack_workspace_url"] == "https://example.slack.com"
    assert raw["local"]["data_dir"] == setup.DEFAULT_DATA_DIR
    assert {k: raw["store"][k] for k in VALUES} == VALUES
    assert raw["store"]["producer"] == "example-project-kkkk"
    assert raw["store"]["send_not_approved"] == "yes"
    assert (home / "diffdata-data").is_dir()
    assert (home / ".diffdata" / "store-key.json").exists()
    for question in ("Use these?", "Workspace", "Producer handle", "Write this", "Notice link"):
        assert asked(script, question) == 0
    assert asked(script, setup.NOT_APPROVED_QUESTION) == 0
    assert "Press Enter to use it" not in script.text  # the data folder question


def test_must_refuse_19_every_chosen_value_is_shown_before_it_is_written(home, monkeypatch):
    path = team_file(home)
    shown_before = []
    real = setup.write_config
    monkeypatch.setattr(
        setup,
        "write_config",
        lambda *a: shown_before.append("\n".join(script.shown)) or real(*a),
    )
    script = Script(*quick_answers())
    setup.setup(team_file=path, prompter=script, picker=no_picker, choose=fixed())
    [before] = shown_before
    for shown in (
        f"Setup writes this to {settings(home)}:",
        "example-channel, C00000002 (a channel ID)",
        "https://example.slack.com",
        str(home / "diffdata-data"),
        "bucket example-bucket, folder team-a (the project code), project example-project",
        f"from the team file {path}",
        "Not approved:     yes, to the part never given to consumers",
        "example-project-kkkk (a pseudonym)",
        PSEUDONYM,
    ):
        assert shown in before, shown
    assert no_marker(script.text)


def test_setup_writes_without_a_summary_question(home):
    code, script = run(home, *quick_answers(), steps=False)
    assert code == 0 and settings(home).exists()
    assert asked(script, "Write this") == 0
    assert setup.DONE in script.shown


def test_must_refuse_28_an_empty_channel_answer_writes_nothing(home):
    path = team_file(home)
    for empty in ("", "   "):
        code, script = run(home, empty, team=path, steps=False)
        assert code == 0
        assert script.answers == []
        assert setup.NO_CHANNEL in script.shown
        assert not settings(home).parent.exists()
        assert not (home / "diffdata-data").exists()
        assert path.exists()  # the team file stays, for the next run


def test_must_refuse_28_only_channels_typed_or_pasted_are_written(home):
    # Nothing but the channel answer gives channels: not the team file, not a default.
    code, _ = run(home, "example-channel", "", "example.slack.com", steps=False)
    assert code == 0
    raw = tomllib.loads(settings(home).read_text(encoding="utf-8"))
    assert raw["sources"]["slack_channels"] == ["example-channel"]


@pytest.mark.parametrize(
    "channels",
    ["example-channel", LINK, f"{LINK}, example-channel", f"{LINK}/p1790900000000000, other"],
)
def test_must_refuse_29_a_channel_without_a_notice_link_always_gets_the_notice_question(
    home, channels
):
    without = len(setup.parse_channels(channels)[0]) - len(setup.pasted_notices(channels))
    code, script = run(home, *quick_answers(channels), steps=False)
    assert code == 0
    assert asked(script, "Paste the link, type none") == without
    raw = tomllib.loads(settings(home).read_text(encoding="utf-8"))
    # Enter at each: none is never written by itself.
    assert "none" not in raw["sources"].get("slack_notices", {}).values()


def test_a_typed_none_at_the_notice_question_is_written(home):
    code, _ = run(home, "example-channel", "none", "example.slack.com", steps=False)
    assert code == 0
    raw = tomllib.loads(settings(home).read_text(encoding="utf-8"))
    assert raw["sources"]["slack_notices"] == {"example-channel": "none"}


def test_with_names_only_the_notice_link_gives_the_workspace(home):
    notice = "https://example.slack.com/archives/C00000003/p1790900000000000"
    code, script = run(home, "example-channel", notice, steps=False)
    assert code == 0
    assert asked(script, "Workspace address") == 0
    raw = tomllib.loads(settings(home).read_text(encoding="utf-8"))
    assert raw["sources"]["slack_workspace_url"] == "https://example.slack.com"
    assert raw["sources"]["slack_notices"] == {"example-channel": notice}


def test_with_names_only_a_second_notice_from_another_workspace_is_asked_again(home):
    one = "https://example.slack.com/archives/C00000003/p1790900000000000"
    other = "https://other.slack.com/archives/C00000004/p1790900000000000"
    code, script = run(home, "one, two", one, other, "none", steps=False)
    assert code == 0
    assert "from another workspace" in script.text
    raw = tomllib.loads(settings(home).read_text(encoding="utf-8"))
    assert raw["sources"]["slack_notices"] == {"one": one, "two": "none"}


def test_with_no_link_at_all_the_workspace_is_asked_last(home):
    code, script = run(home, *quick_answers("example-channel"), steps=False)
    assert code == 0
    assert asked(script, "Workspace address") == 1
    questions = [line for line in script.shown if line.endswith(": ")]
    assert questions[-1].startswith("Workspace address")
    raw = tomllib.loads(settings(home).read_text(encoding="utf-8"))
    assert raw["sources"]["slack_workspace_url"] == "https://example.slack.com"


def test_a_config_that_appears_while_setup_waits_is_never_written_over(home):
    path = settings(home)

    class Appearing(Script):
        def _ask(self, question):
            if question.startswith("Paste the link"):
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("# made meanwhile\n", encoding="utf-8")
            return super()._ask(question)

    script = Appearing(*quick_answers())
    with pytest.raises(SetupError, match="appeared"):
        setup.setup(team_file=team_file(home), prompter=script, picker=no_picker, choose=fixed())
    assert path.read_text(encoding="utf-8") == "# made meanwhile\n"


def test_a_refused_default_data_folder_is_asked_before_the_channels(home):
    (home / "diffdata-data").write_text("not a folder", encoding="utf-8")
    good = home / "good-data"
    # No picker: type the path; it's shown again; Enter uses it. Then the short setup.
    code, script = run(home, str(good), "", *quick_answers(), steps=False)
    assert code == 0
    assert "is a file, not a folder" in script.text
    raw = tomllib.loads(settings(home).read_text(encoding="utf-8"))
    assert raw["local"]["data_dir"] == str(good.resolve())


def test_a_change_has_no_c(home):
    existing(home)
    before = settings(home).read_bytes()
    _, script = change(home, *CHANGE[:-1], "c", "n")
    assert asked(script, "Write this to") == 2  # c isn't an answer there: asked again
    assert settings(home).read_bytes() == before


def test_a_link_with_a_bad_workspace_asks_for_the_channels_again(home):
    bad = "https://-example.slack.com/archives/C00000002"
    code, script = run(home, bad, *quick_answers(), steps=False)
    assert code == 0
    assert asked(script, "Channels") == 2
    assert "Give the channels again." in script.text
    raw = tomllib.loads(settings(home).read_text(encoding="utf-8"))
    assert raw["sources"]["slack_workspace_url"] == "https://example.slack.com"


def test_a_bad_link_workspace_in_a_change_asks_for_the_channels_again(home):
    existing(home)
    bad = "https://-example.slack.com/archives/C00000002"
    # yes to the team values; data folder; a bad link, then a good one; workspace; notice;
    # handle; write.
    code, script = change(home, "y", "", bad, LINK, "", "", "", "y")
    assert code == 0
    assert "Give the channels again." in script.text


def test_printable_replaces_control_characters():
    assert setup.printable(Path("team\x1b[2Ja\x07.json")) == "team?[2Ja?.json"


@POSIX  # Windows refuses control characters in file names
def test_a_team_file_path_with_control_characters_is_shown_safely(home):
    path = team_file(home, name="team\x1b[2Ja")
    _, script = run(home, *quick_answers(), team=path, steps=False)
    assert "\x1b" not in script.text
    assert "team?[2Ja.diffdata-team.json" in script.text


def test_a_first_run_never_reads_a_config(home, monkeypatch):
    calls = []
    real = setup.read_raw
    monkeypatch.setattr(setup, "read_raw", lambda p: calls.append(p) or real(p))
    code, _ = run(home, *quick_answers(), steps=False)
    assert code == 0
    assert calls == []  # a first run never reads a config


# --- round 3: explicit y/n, key install on "no change", capital names ----------------------


def test_a_safety_question_takes_only_y_or_n():
    script = Script("", "maybe", "Y", "", "no")
    assert script.yes("Go?") is True
    assert script.yes("Go?") is False
    assert script.text.count("Please type y or n.") == 3


def test_must_refuse_16_enter_at_a_change_question_asks_again(home):
    answers = fresh_answers()
    answers.insert(0, "")  # Use these?
    code, script = run(home, *answers)
    assert code == 0
    assert asked(script, "Use these?") == 2


def test_enter_at_replacing_an_old_backup_asks_again(home):
    path = existing(home)
    (path.parent / setup.BACKUP_NAME).write_text("older backup\n", encoding="utf-8")
    _, script = change(home, *CHANGE, "", "n")
    assert sum(line.startswith("There's an older") for line in script.shown) == 2


def test_enter_at_replacing_a_key_asks_again(home):
    other = {**KEY, "client_email": "other@example-project.iam.gserviceaccount.com"}
    key = write_key(home, data=other)
    before = key.read_bytes()
    # replace? Enter asks again, then no (so the team file is kept)
    _, script = run(home, *quick_answers(), "", "n", steps=False)
    assert sum(line.startswith("There's a different store key") for line in script.shown) == 2
    assert key.read_bytes() == before


def test_with_no_change_the_team_files_parts_can_still_be_put_in_place(home):
    path = existing(home)
    before = path.read_bytes()
    team = team_file(home)
    code, script = run(home, "y", team=team)  # put the key and client file in place anyway? yes
    assert code == 0
    assert path.read_bytes() == before  # the team values weren't used (16)
    assert setup.push.read_key(home / ".diffdata" / "store-key.json") == KEY
    assert (home / ".diffdata" / "google-client.json").exists()
    assert team.exists()  # its values weren't used, so it's kept (#160)
    assert "Kept the team file" in script.text
    assert no_marker(script.text)


def test_with_no_change_and_a_no_the_team_file_is_left_alone(home):
    existing(home)
    team = team_file(home)
    _, script = run(home, "n", team=team)
    assert script.answers == []
    assert not (home / ".diffdata" / "store-key.json").exists()
    assert team.exists()


@pytest.mark.parametrize("name", ["GENERAL", "CAREERS", "DESIGNS", "GROUPCHAT"])
def test_a_name_typed_in_capitals_stays_a_name(home, name):
    answers = fresh_answers(name)
    code, _ = run(home, *answers)
    assert code == 0
    channels = tomllib.loads(settings(home).read_text())["sources"]["slack_channels"]
    assert channels == [name.lower()]


def test_with_no_change_a_matching_team_file_says_it_matches(home):
    existing(home)  # bucket example-bucket, folder team-a, project example-project
    _, script = run(home, "n", team=team_file(home))
    assert "bucket example-bucket, folder team-a, project example-project" in script.text
    assert "These match your config.toml." in script.text
    assert "push will fail" not in script.text


def test_with_no_change_a_team_file_for_another_folder_warns_before_the_offer(home):
    path = existing(home)
    before = path.read_bytes()
    other = team_file(home, name="team-b", folder="team-b")
    # Put in place anyway? Enter asks again, then no
    _, script = run(home, "", "n", team=other)
    text = script.text
    assert "folder team-b" in text
    assert "don't match" in text and "push will fail" in text
    assert "run uv run diffdata settings, answer y to Change something and n to Use these" in text
    assert text.index("push will fail") < text.index("in place anyway?")
    assert sum(line.startswith("Put the team file's") for line in script.shown) == 2
    assert path.read_bytes() == before
    assert not (home / ".diffdata" / "store-key.json").exists()


def test_an_id_typed_by_hand_is_marked_and_lowercase_is_suggested(home):
    _, script = run(home, *fresh_answers(f"GROUP2026, {LINK}, example-channel"))
    text = script.text
    assert "GROUP2026 is stored as a channel ID" in text and "lowercase" in text
    assert "C00000002 is stored as a channel ID" not in text  # from a link: no note
    assert "GROUP2026 (a channel ID), C00000002 (a channel ID), example-channel" in text
    channels = tomllib.loads(settings(home).read_text())["sources"]["slack_channels"]
    assert channels == ["GROUP2026", "C00000002", "example-channel"]


# --- round 6: the team file is kept until every part of it is in place ------------------


def test_must_refuse_18_a_kept_different_key_keeps_the_team_file(home):
    other = {**KEY, "client_email": "other@example-project.iam.gserviceaccount.com"}
    write_key(home, data=other)
    team = team_file(home)
    _, script = run(home, *quick_answers(), "n", team=team, steps=False)  # replace the key? no
    assert team.exists()
    assert "Kept the team file" in script.text and "store key is not in place" in script.text
    assert "Deleted the team file" not in script.text


def test_must_refuse_18_a_kept_client_file_keeps_the_team_file(home):
    folder = home / ".diffdata"
    folder.mkdir()
    (folder / "google-client.json").write_text('{"installed": {"client_id": "other"}}\n')
    team = team_file(home)
    # replace the client file? no
    _, script = run(home, *quick_answers(), "n", team=team, steps=False)
    assert team.exists()
    assert setup.push.read_key(folder / "store-key.json") == KEY  # the key went in
    assert "Google client file is not in place" in script.text
    assert "Deleted the team file" not in script.text


def test_with_every_part_already_the_same_the_team_file_is_deleted(home):
    team = team_file(home)
    run(home, *quick_answers(), team=team, steps=False)  # puts both in place; deletes the file
    settings(home).unlink()
    team = team_file(home)
    _, script = run(home, *quick_answers(), team=team, steps=False)
    assert "is the same as the team file's" in script.text
    assert not team.exists()


def test_a_dm_shaped_capitals_entry_in_config_says_to_retype_in_lowercase(tmp_path):
    data = (tmp_path / "data").as_posix()
    path = tmp_path / "config.toml"
    path.write_text(
        f'[sources]\nslack_channels = ["DESIGN2024"]\n[local]\ndata_dir = "{data}"\n',
        encoding="utf-8",
    )
    with pytest.raises(config_module.ConfigError, match="type it in lowercase") as e:
        config_module.load_config(path)
    assert "Entry 1" in str(e.value) and "DESIGN2024" not in str(e.value)


# --- round 7: JSON comparison, lowercase hint, typed data folder ------------------------


def test_a_hand_saved_key_with_the_same_contents_counts_as_the_same(home):
    key = home / ".diffdata" / "store-key.json"
    key.parent.mkdir()
    key.write_text(json.dumps(KEY, separators=(",", ":")), encoding="utf-8")  # no newline
    os.chmod(key, 0o600)  # so there's no chmod question
    before = key.read_bytes()
    answers = fresh_answers()  # no replace question
    _, script = run(home, *answers)
    assert "is the same as the team file's" in script.text
    assert not any(line.startswith("There's a different") for line in script.shown)
    assert key.read_bytes() == before  # left as it was


def test_a_key_with_different_contents_is_still_different(home):
    write_key(home, data={**KEY, "private_key_id": "another"})
    _, script = run(home, *quick_answers(), "n", steps=False)  # replace? no
    assert any(line.startswith("There's a different store key") for line in script.shown)


def test_a_hand_saved_client_file_with_the_same_contents_counts_as_the_same(home):
    folder = home / ".diffdata"
    folder.mkdir()
    (folder / "google-client.json").write_text(json.dumps(CLIENT, indent=4), encoding="utf-8")
    answers = fresh_answers()
    _, script = run(home, *answers)
    assert "The Google client file at" in script.text and "is the same" in script.text


@pytest.mark.parametrize("entry", ["DESIGN2024", "DEV1TEAM"])
def test_a_dm_shaped_capitals_entry_at_setup_says_to_type_it_in_lowercase(home, entry):
    answers = fresh_answers()
    answers[2:3] = [entry, entry.lower()]
    code, script = run(home, *answers)
    assert code == 0
    assert "type it in lowercase" in script.text
    channels = tomllib.loads(settings(home).read_text())["sources"]["slack_channels"]
    assert channels == [entry.lower()]


def test_a_real_dm_link_gets_no_lowercase_hint(home):
    answers = fresh_answers()
    answers[2:3] = ["https://example.slack.com/archives/D00000001", "example-channel"]
    _, script = run(home, *answers)
    assert "direct message" in script.text and "lowercase" not in script.text


def test_a_path_typed_at_the_data_folder_prompt_is_checked_and_used(home):
    good = home / "typed-here"
    answers = fresh_answers()
    answers[1:2] = [str(good), ""]  # a typed path; it's shown again; Enter uses it
    code, _ = run(home, *answers)
    assert code == 0
    assert tomllib.loads(settings(home).read_text())["local"]["data_dir"] == str(good)
    assert good.is_dir()


@pytest.mark.parametrize("place", ["repo/data", "Dropbox/data"])
def test_a_path_typed_at_the_data_folder_prompt_gets_the_same_checks(home, place):
    (home / "repo" / ".git").mkdir(parents=True)
    good = home / "good-data"
    answers = fresh_answers()
    # A refused typed path goes to choosing: no picker, so a typed path again; then Enter.
    answers[1:2] = [str(home / place), str(good), ""]
    code, script = run(home, *answers)
    assert code == 0
    assert "Choose another folder" in script.text
    assert tomllib.loads(settings(home).read_text())["local"]["data_dir"] == str(good)
    assert not (home / place).exists()


# --- revision 6: each channel's notice link (must-refuse 20 to 24) -----------------------

# Made-up notice links. LINK's channel is C00000002.
NOTICE = "https://example.slack.com/archives/C00000002/p1700000000000100"
OTHER_CHANNEL = "https://example.slack.com/archives/C00000003/p1700000000000200"
OTHER_SPACE = "https://other.slack.com/archives/C00000002/p1700000000000100"
REPLY = f"{NOTICE}?thread_ts=1700000000.000050&cid=C00000002"
ASK_NOTICE = "Paste the link, type none if everyone agreed directly"


def notices(home: Path) -> dict | None:
    raw = tomllib.loads(settings(home).read_text(encoding="utf-8"))
    return raw["sources"].get("slack_notices")


def first(home, *notice_answers: str, channels: str = f"example-channel, {LINK}"):
    """A short first setup with these answers at the notice questions (and any asked again),
    then the workspace if no link gives it."""
    gives = any("/archives/" in answer for answer in (channels, *notice_answers))
    space = [] if gives else ["example.slack.com"]
    return run(home, channels, *notice_answers, *space, steps=False)


def test_each_channel_gets_one_notice_question_after_the_channels(home):
    code, script = first(home, "", "")
    assert code == 0
    assert asked(script, ASK_NOTICE) == 2
    help_lines = [line for line in script.shown if line.startswith("Notice link for")]
    tail = (
        ": paste the link of the notice you pinned in it (its menu, Copy link). Its time starts "
        "the 7 days. If everyone in it agreed directly and there's no notice, type none."
    )
    assert help_lines == [
        f"Notice link for example-channel{tail}",
        f"Notice link for C00000002 (a channel ID){tail}",
    ]
    assert "or press Enter to add it later: " in script.text
    assert script.text.index("Channels") < script.text.index("Notice link for")


def test_enter_at_every_notice_still_gives_a_working_setup(home):
    code, script = first(home, "", "")
    assert code == 0
    assert notices(home) is None
    push = setup.push
    push.settings(config_module.load_config(settings(home)))  # passes every check
    assert script.text.count(setup.NOT_ADDED) == 2
    assert (
        "No notice link yet for: example-channel, C00000002 (a channel ID). /slack-export "
        "stops until each listed channel has one." in script.text
    )
    assert setup.NEXT_STEP not in script.text


def test_must_refuse_20_enter_never_writes_none(home):
    first(home, "", "")
    text = settings(home).read_text(encoding="utf-8").lower()
    assert not [line for line in text.splitlines() if "none" in line and not line.startswith("#")]
    assert notices(home) is None


@pytest.mark.parametrize("typed", ["none", "NONE", " None "])
def test_must_refuse_20_a_typed_none_is_written(home, typed):
    code, script = first(home, typed, "none")
    assert code == 0
    assert notices(home) == {"example-channel": "none", "C00000002": "none"}
    assert script.text.count(setup.NONE_SHOWN) == 2
    assert setup.NEXT_STEP in script.text
    assert "No notice link yet" not in script.text


def test_a_link_for_the_channel_is_written_and_shown_by_its_time(home):
    code, script = first(home, "", NOTICE)
    assert code == 0
    assert notices(home) == {"C00000002": NOTICE}
    assert f"C00000002 (a channel ID): the notice posted {setup.notice_time('1700000000')}" in (
        script.text
    )
    assert NOTICE not in script.text
    assert "No notice link yet for: example-channel." in script.text


def test_a_notice_time_is_shown_in_local_time():
    shown = setup.notice_time("1700000000")
    assert shown.startswith(("2023-11-14", "2023-11-15"))


@pytest.mark.parametrize(
    "bad",
    [
        "not a link",
        LINK,  # the channel's link, not the notice's
        REPLY,  # a reply in a thread
        "https://example.slack.com/docs/T00000001/F00000001",  # a canvas
        OTHER_SPACE,
        OTHER_CHANNEL,
        "https://example.slack.com/archives/D00000004/p1700000000000100",  # a DM
    ],
    ids=["text", "channel-link", "reply", "canvas", "other-workspace", "other-channel", "dm"],
)
def test_must_refuse_21_a_bad_link_is_asked_again_and_not_printed(home, bad):
    code, script = first(home, "", bad, NOTICE)
    assert code == 0
    assert asked(script, ASK_NOTICE) == 3
    assert bad not in script.text
    assert NOTICE not in script.text
    assert notices(home) == {"C00000002": NOTICE}


def test_must_refuse_21_another_workspace_and_channel_say_why(home):
    _, script = first(home, "", OTHER_SPACE, OTHER_CHANNEL, NOTICE)
    assert "That link is from another workspace, not https://example.slack.com." in script.text
    assert "That link is to a message in another channel." in script.text


def test_must_refuse_21_a_name_listed_channel_cant_take_another_listed_channels_link(home):
    # example-channel is listed by name, so its ID isn't known offline; C00000002 is listed.
    code, script = first(home, NOTICE, "", "")
    assert code == 0
    assert "another channel" in script.text
    assert notices(home) is None


def test_must_refuse_21_two_name_listed_channels_cant_share_a_link(home):
    code, script = first(
        home, OTHER_CHANNEL, OTHER_CHANNEL, "none", channels="alpha-channel, beta-channel"
    )
    assert code == 0
    assert "another channel" in script.text
    assert notices(home) == {"alpha-channel": OTHER_CHANNEL, "beta-channel": "none"}


def test_must_refuse_21_a_link_keyed_channel_is_matched_by_its_id():
    with pytest.raises(SetupError, match="another channel"):
        setup.check_notice(OTHER_CHANNEL, "C00000002", "https://example.slack.com", {})
    assert setup.check_notice(NOTICE, "C00000002", "https://example.slack.com", {}) == NOTICE


# A re-run: change it; use the team values; keep the data folder; these channels; keep the
# workspace; then the notice answers; keep the handle; write.
def rerun(home, channels: str, *notice_answers: str):
    return change(home, "y", "", channels, "", *notice_answers, "", "y")


KEPT = {
    "old-channel": "none",
    "C00000002": "https://example.slack.com/archives/C00000002/p1790900000000000",
}


def test_must_refuse_22_enter_keeps_every_entry_on_a_rerun(home):
    existing(home)
    code, script = rerun(home, f"old-channel, {LINK}", "", "")
    assert code == 0
    assert notices(home) == KEPT
    assert f"press Enter to keep {setup.NONE_SHOWN}: " in script.text
    assert f"press Enter to keep the notice posted {setup.notice_time('1790900000')}: " in (
        script.text
    )
    assert KEPT["C00000002"] not in script.text


def test_must_refuse_22_entries_for_unlisted_channels_stay(home):
    existing(home)
    code, script = change(home, *CHANGE)  # only new-channel, Enter at its notice
    assert code == 0
    assert notices(home) == KEPT
    assert "No notice link yet for: new-channel." in script.text


def test_must_refuse_22_a_typed_answer_changes_only_its_entry(home):
    existing(home)
    code, _ = rerun(home, f"old-channel, {LINK}", "", NOTICE)
    assert code == 0
    assert notices(home) == {**KEPT, "C00000002": NOTICE}


def test_a_rerun_keeps_an_entry_keyed_by_link_under_its_key(home):
    path = existing(home)
    text = path.read_text(encoding="utf-8").replace(
        "slack_notices.C00000002", f'slack_notices."{LINK}"'
    )
    path.write_text(text, encoding="utf-8")
    code, script = rerun(home, f"old-channel, {LINK}", "", NOTICE)
    assert code == 0
    assert notices(home) == {"old-channel": "none", LINK: NOTICE}
    assert "press Enter to keep the notice posted" in script.text


def test_must_refuse_23_the_link_check_makes_no_network_call(home, monkeypatch):
    def no_network(*args, **kwargs):
        raise AssertionError("setup opened a network connection")

    monkeypatch.setattr(socket, "socket", no_network)
    monkeypatch.setattr(socket, "create_connection", no_network)
    code, _ = first(home, "none", OTHER_CHANNEL, NOTICE)
    assert code == 0
    assert notices(home) == {"C00000002": NOTICE, "example-channel": "none"}


def test_must_refuse_24_each_notice_is_shown_before_it_is_written(home):
    code, script = first(home, "none", NOTICE)
    assert code == 0
    screen = script.shown.index(next(s for s in script.shown if s.startswith("Wrote ")))
    before = script.shown[:screen]
    assert f"  Notices:          example-channel: {setup.NONE_SHOWN}" in before
    assert (
        f"                    C00000002 (a channel ID): the notice posted "
        f"{setup.notice_time('1700000000')}" in before
    )


def test_must_refuse_24_a_rerun_shows_each_notice_before_its_yes(home):
    existing(home)
    _, script = rerun(home, "new-channel, old-channel", "", "")
    screen = script.shown.index(next(s for s in script.shown if s.startswith("Write this to")))
    before = script.shown[:screen]
    assert f"  Notices:          new-channel: {setup.NOT_ADDED}" in before
    assert f"                    old-channel: {setup.NONE_SHOWN}" in before


def test_a_change_asks_each_notice_with_the_saved_one_as_default(home):
    # The short setup: Enter, then a link. Then the change: yes to the team values; Enter at
    # every question (the notices too); write.
    first(home, "", NOTICE)
    code, script = change(home, "y", "", "", "", "", "", "", "y")
    assert code == 0
    assert "press Enter to keep the notice posted" in script.text
    assert notices(home) == {"C00000002": NOTICE}


def test_a_slack_notices_that_isnt_a_table_stops_a_rerun(home):
    path = existing(home)
    text = path.read_text(encoding="utf-8")
    text = text.replace('slack_notices.old-channel = "none"\n', "").replace(
        f'slack_notices.C00000002 = "{KEPT["C00000002"]}"', 'slack_notices = "none"'
    )
    path.write_text(text, encoding="utf-8")
    before = path.read_bytes()
    with pytest.raises(SetupError, match="slack_notices in your config.toml isn't a table"):
        rerun(home, "old-channel", "")
    assert path.read_bytes() == before


def test_a_kept_link_from_another_workspace_says_so(home):
    existing(home)
    # Change it; team values; data folder; the channel; a new workspace; Enter keeps the
    # notice; handle; write.
    code, script = change(home, "y", "", "C00000002", "other.slack.com", "", "", "y")
    assert code == 0
    assert "keep the notice posted" in script.text
    assert script.text.count(", from another workspace") == 2  # the question and the screen
    assert notices(home) == KEPT


def test_a_new_link_also_changes_the_same_notice_keyed_by_id(home):
    path = existing(home)
    text = path.read_text(encoding="utf-8").replace(
        'slack_notices.old-channel = "none"',
        f'slack_notices.old-channel = "{KEPT["C00000002"]}"',
    )
    path.write_text(text, encoding="utf-8")
    code, script = rerun(home, "old-channel", NOTICE)
    assert code == 0
    assert notices(home) == {"old-channel": NOTICE, "C00000002": NOTICE}
    assert "old-channel: the notice posted" in script.text
    assert ", also under its channel ID" in script.text
    setup.push.settings(config_module.load_config(settings(home)))


def test_a_link_to_another_channel_never_changes_the_id_keyed_entry(home):
    path = existing(home)
    text = path.read_text(encoding="utf-8").replace(
        'slack_notices.old-channel = "none"',
        f'slack_notices.old-channel = "{KEPT["C00000002"]}"',
    )
    path.write_text(text, encoding="utf-8")
    code, _ = rerun(home, "old-channel", OTHER_CHANNEL)
    assert code == 0
    assert notices(home) == {"old-channel": OTHER_CHANNEL, "C00000002": KEPT["C00000002"]}


def test_none_never_changes_the_id_keyed_entry(home):
    path = existing(home)
    text = path.read_text(encoding="utf-8").replace(
        'slack_notices.old-channel = "none"',
        f'slack_notices.old-channel = "{KEPT["C00000002"]}"',
    )
    path.write_text(text, encoding="utf-8")
    code, _ = rerun(home, "old-channel", "none")
    assert code == 0
    assert notices(home) == {"old-channel": "none", "C00000002": KEPT["C00000002"]}


def test_a_link_keyed_entry_with_the_same_notice_is_changed_too(home):
    path = existing(home)
    text = (
        path.read_text(encoding="utf-8")
        .replace(
            'slack_notices.old-channel = "none"',
            f'slack_notices.old-channel = "{KEPT["C00000002"]}"',
        )
        .replace(
            f'slack_notices.C00000002 = "{KEPT["C00000002"]}"',
            f'slack_notices."{LINK}" = "{KEPT["C00000002"]}/"',
        )
    )
    path.write_text(text, encoding="utf-8")
    code, _ = rerun(home, "old-channel", NOTICE)
    assert code == 0
    assert notices(home) == {"old-channel": NOTICE, LINK: NOTICE}


def test_a_notice_time_has_a_short_offset_not_a_zone_name():
    assert re.fullmatch(r"\d{4}-\d\d-\d\d \d\d:\d\d UTC[+-]\d{4}", setup.notice_time("1700000000"))


def test_a_channel_named_like_the_opt_out_list_can_have_a_notice(home):
    code, _ = first(home, "none", channels="opt-out-feedback")
    assert code == 0
    assert notices(home) == {"opt-out-feedback": "none"}


# --- send_not_approved (#150, item 5; must refuse 25 to 27) ---------------------------------


def written_send(home) -> str:
    return tomllib.loads(settings(home).read_text(encoding="utf-8"))["store"]["send_not_approved"]


def test_a_first_run_sends_not_approved_copies_without_asking(home):
    # #163: a default taken without asking, shown before it's written.
    code, script = run(home, *quick_answers(), steps=False, not_approved=())
    assert code == 0
    assert written_send(home) == "yes"
    assert setup.NOT_APPROVED_QUESTION not in script.text
    written = script.shown.index(next(s for s in script.shown if s.startswith("Wrote ")))
    before = "\n".join(script.shown[:written])
    assert "Not approved:     yes, to the part never given to consumers" in before


def test_must_refuse_25_another_answer_asks_again_and_enter_takes_y_with_no_answer_yet(home):
    # #161: Enter takes y when there's no answer yet, with one plain sentence on what it means.
    path = existing(home)
    path.write_text(
        path.read_text(encoding="utf-8").replace('send_not_approved = "yes"\n', ""),
        encoding="utf-8",
    )
    code, script = change(home, *CHANGE, not_approved=("maybe", ""))
    assert code == 0
    assert written_send(home) == "yes"
    assert script.text.count(f"{setup.NOT_APPROVED_QUESTION} [Y/n]") == 2
    assert "Please type y or n, or press Enter for y." in script.text
    assert setup.NOT_APPROVED_HELP in script.text
    assert "never given to consumers" in setup.NOT_APPROVED_HELP
    assert setup.NOT_APPROVED_HELP.count(". ") == 0  # one sentence


def test_must_refuse_25_the_answer_is_on_the_screen_before_the_typed_y(home):
    existing(home)
    _, script = change(home, *CHANGE, not_approved=("",))
    question = next(i for i, line in enumerate(script.shown) if line.startswith("Write this to"))
    before = "\n".join(script.shown[:question])
    assert "Not approved:     yes, to the part never given to consumers" in before


def test_must_refuse_25_n_writes_no(home):
    existing(home)
    change(home, *CHANGE, not_approved=("n",))
    assert written_send(home) == "no"


def saved_send(home, value: str) -> Path:
    """The existing config, with send_not_approved's TOML value replaced by `value`."""
    path = existing(home)  # send_not_approved = "yes"
    text = path.read_text(encoding="utf-8")
    path.write_text(
        text.replace('send_not_approved = "yes"', f"send_not_approved = {value}"),
        encoding="utf-8",
    )
    return path


def test_must_refuse_26_a_rerun_shows_yes_and_enter_keeps_it(home):
    path = saved_send(home, '"yes"')
    old = tomllib.loads(path.read_text(encoding="utf-8"))
    code, script = change(home, *CHANGE, not_approved=("maybe", ""))
    assert code == 0
    assert "Your config.toml says: yes." in script.text
    assert script.text.count(f"{setup.NOT_APPROVED_QUESTION} [Y/n]") == 2
    new = tomllib.loads(path.read_text(encoding="utf-8"))
    assert new["store"]["send_not_approved"] == "yes"
    for table in ("local",):
        assert new[table] == old[table]
    assert {k: v for k, v in new["sources"].items() if k != "slack_channels"} == {
        k: v for k, v in old["sources"].items() if k != "slack_channels"
    }


@pytest.mark.parametrize(
    ("value", "shown"),
    [('"no"', "no"), ('"No"', "No"), ('"n"', "n"), ("false", "False"), ('""', ""),
     ('"YES"', "YES"), ("true", "True")],
)  # fmt: skip
def test_must_refuse_25_any_saved_value_but_yes_has_no_default(home, value, shown):
    # #162: Enter means yes only with no answer yet or an exact "yes": a saved "No", "n",
    # false or "" needs a typed y or n, so Enter never turns it into yes.
    saved_send(home, value)
    code, script = change(home, *CHANGE, not_approved=("", "", "n"))
    assert code == 0
    assert f"Your config.toml says: {shown}." in script.text
    assert script.text.count(f"{setup.NOT_APPROVED_QUESTION} [y/n]") == 3
    assert script.text.count("Please type y or n.") == 2
    assert written_send(home) == "no"


def test_must_refuse_25_with_no_saved_value_enter_means_yes(home):
    path = existing(home)
    path.write_text(
        path.read_text(encoding="utf-8").replace('send_not_approved = "yes"\n', ""),
        encoding="utf-8",
    )
    code, script = change(home, *CHANGE, not_approved=("",))
    assert code == 0 and "Your config.toml says" not in script.text
    assert written_send(home) == "yes"


def test_must_refuse_26_a_rerun_n_changes_only_that_key(home):
    path = existing(home)
    old = tomllib.loads(path.read_text(encoding="utf-8"))
    change(home, *CHANGE, not_approved=("n",))
    new = tomllib.loads(path.read_text(encoding="utf-8"))
    assert new["store"].pop("send_not_approved") == "no"
    assert old["store"].pop("send_not_approved") == "yes"
    # CHANGE also answers a new channel list; everything else must be as it was.
    assert new["sources"].pop("slack_channels") == ["new-channel"]
    old["sources"].pop("slack_channels")
    assert new == old


def test_must_refuse_26_change_it_no_leaves_the_value_alone(home):
    path = existing(home)
    before = path.read_bytes()
    code, script = run(home, team=None, not_approved=())
    assert code == 0
    assert path.read_bytes() == before
    assert setup.NOT_APPROVED_QUESTION not in script.text


@pytest.mark.parametrize("answer, written", [("y", "yes"), ("n", "no")])
def test_must_refuse_27_only_yes_or_no_is_written_and_push_takes_it(home, answer, written):
    existing(home)
    change(home, *CHANGE, not_approved=(answer,))
    assert written_send(home) == written
    push.settings(config_module.load_config(settings(home)))  # raises if push refuses it


def test_must_refuse_27_push_still_refuses_a_hand_typed_value(home):
    path = existing(home)
    path.write_text(
        path.read_text(encoding="utf-8").replace(
            'send_not_approved = "yes"', 'send_not_approved = "Yes "'
        ),
        encoding="utf-8",
    )
    with pytest.raises(push.PushError, match="send_not_approved"):
        push.settings(config_module.load_config(path))


# --- the notice's link at the channel question (#156) --------------------------------------

NOTICE_TWO = "https://example.slack.com/archives/C00000002/p1700000000000300"
DM_MESSAGE = "https://example.slack.com/archives/D00000004/p1700000000000100"


def test_156_a_pasted_notice_link_gives_the_channel_and_its_notice(home):
    code, script = first(home, "none", channels=f"example-channel, {NOTICE}")
    assert code == 0
    raw = tomllib.loads(settings(home).read_text(encoding="utf-8"))
    assert raw["sources"]["slack_channels"] == ["example-channel", "C00000002"]
    assert raw["sources"]["slack_workspace_url"] == "https://example.slack.com"
    assert notices(home) == {"example-channel": "none", "C00000002": NOTICE}
    # Only example-channel's notice is asked; the workspace isn't asked either.
    assert asked(script, ASK_NOTICE) == 1
    assert "Notice link for C00000002" not in script.text
    assert not asked(script, "Workspace address")
    # Must-refuse 3: the time comes from the link, and the link itself is never printed.
    when = setup.notice_time("1700000000")
    assert f"Notice for C00000002 (a channel ID): the notice posted {when}" in script.text
    assert f"C00000002 (a channel ID): the notice posted {when}" in script.text
    assert NOTICE not in script.text
    assert setup.NEXT_STEP in script.text


def test_156_the_channel_question_asks_for_the_notices_link_first(home):
    _, script = first(home, "none", channels=f"example-channel, {NOTICE}")
    assert setup.CHANNELS_HELP in script.shown
    assert "paste the link of the notice you pinned in it" in setup.CHANNELS_HELP
    assert "paste the channel's link or type its name instead" in setup.CHANNELS_HELP


@pytest.mark.parametrize(
    "link",
    [REPLY, LINK, f"{NOTICE}?cid=C00000002"],
    ids=["thread reply", "channel link", "with a query"],
)
def test_156_must_refuse_2_any_other_link_gives_the_channel_only(home, link):
    code, script = first(home, "", channels=link)
    assert code == 0
    raw = tomllib.loads(settings(home).read_text(encoding="utf-8"))
    assert raw["sources"]["slack_channels"] == ["C00000002"]
    assert asked(script, ASK_NOTICE) == 1
    assert "Notice link for C00000002 (a channel ID)" in script.text
    assert notices(home) is None


def test_156_must_refuse_2_a_reply_then_the_notice_question_takes_a_link(home):
    code, _ = first(home, NOTICE, channels=REPLY)
    assert code == 0
    assert notices(home) == {"C00000002": NOTICE}


def test_156_must_refuse_1_a_dm_message_link_is_refused(home):
    code, script = run(
        home, DM_MESSAGE, f"example-channel, {NOTICE}", "none", "y", "n", steps=False
    )
    assert code == 0
    assert "Channel 1 is a direct message or a group DM" in script.text
    text = settings(home).read_text(encoding="utf-8")
    assert "D00000004" not in text
    assert notices(home) == {"example-channel": "none", "C00000002": NOTICE}


def test_156_must_refuse_5_two_notice_links_for_one_channel_are_refused():
    with pytest.raises(SetupError, match="two different notice links for the channel C00000002"):
        setup.pasted_notices(f"{NOTICE}, {NOTICE_TWO}")
    # The same notice twice is one notice.
    assert setup.pasted_notices(f"{NOTICE} {NOTICE}/") == {"C00000002": NOTICE}


def test_156_must_refuse_5_nothing_is_written_and_the_channels_are_asked_again(home):
    # Two notices: refused, nothing written, asked again. Then the answer with one notice.
    script = Script(f"example-channel, {NOTICE}, {NOTICE_TWO}", f"example-channel, {NOTICE}",
                    "none")  # fmt: skip
    code = setup.setup(team_file=team_file(home), prompter=script, picker=no_picker,
                       choose=fixed())  # fmt: skip
    assert code == 0
    assert "two different notice links" in script.text
    assert asked(script, "Channels") == 2
    assert notices(home) == {"example-channel": "none", "C00000002": NOTICE}


def test_156_must_refuse_4_a_rerun_shows_old_and_new_and_n_changes_nothing(home):
    path = existing(home)
    before = path.read_bytes()
    code, script = change(home, "y", "", f"old-channel, {NOTICE}", "", "", "", "n")
    assert code == 0
    assert path.read_bytes() == before
    assert "Notice link for C00000002" not in script.text
    screen = script.shown.index(next(s for s in script.shown if s.startswith("Write this to")))
    old = setup.notice_time("1790900000")
    new = setup.notice_time("1700000000")
    assert (
        f"                    C00000002 (a channel ID): the notice posted {new} "
        f"(was: the notice posted {old})" in script.shown[:screen]
    )
    # An unchanged notice shows no "was".
    assert f"  Notices:          old-channel: {setup.NONE_SHOWN}" in script.shown[:screen]
    assert setup.NOTHING_WRITTEN in script.text


def test_156_must_refuse_4_a_rerun_changes_the_notice_only_after_y(home):
    existing(home)
    code, _ = change(home, "y", "", f"old-channel, {NOTICE}", "", "", "", "y")
    assert code == 0
    assert notices(home) == {"old-channel": "none", "C00000002": NOTICE}


def test_156_a_rerun_shows_a_notice_added_where_there_was_none(home):
    existing(home)
    _, script = change(home, "y", "", f"new-channel, {OTHER_CHANNEL}", "", "", "", "n")
    when = setup.notice_time("1700000000")
    assert (
        f"C00000003 (a channel ID): the notice posted {when} (was: {setup.NOT_ADDED})"
        in script.text
    )


def test_156_enter_never_turns_a_saved_message_link_into_a_notice(home):
    # An older config lists a channel by a message link. Enter keeps the list, and the notice
    # question is still asked: the saved link is never taken as the notice.
    path = existing(home)
    path.write_text(
        path.read_text(encoding="utf-8")
        .replace('slack_channels = ["old-channel"]', f'slack_channels = ["{NOTICE}"]')
        .replace(
            'slack_notices.C00000002 = "https://example.slack.com/archives/C00000002/'
            'p1790900000000000"\n',
            "",
        ),
        encoding="utf-8",
    )
    code, script = change(home, "y", "", "", "", "", "", "y")
    assert code == 0
    assert asked(script, ASK_NOTICE) == 1
    assert "Notice for C00000002" not in script.text
    assert notices(home) == {"old-channel": "none"}


NAME_KEYED = (
    'slack_notices.my-channel = "https://example.slack.com/archives/C00000002/p1790900000000000"'
)


def name_keyed(home: Path) -> Path:
    """A config whose notice for C00000002 is keyed by the channel's name only."""
    path = existing(home)
    text = path.read_text(encoding="utf-8")
    text = text.replace(
        'slack_notices.C00000002 = "https://example.slack.com/archives/C00000002/'
        'p1790900000000000"',
        NAME_KEYED,
    ).replace('slack_channels = ["old-channel"]', 'slack_channels = ["my-channel"]')
    path.write_text(text, encoding="utf-8")
    return path


def test_156_a_pasted_notice_also_changes_the_old_one_keyed_by_name(home):
    name_keyed(home)
    code, script = change(home, "y", "", NOTICE, "", "", "y")
    assert code == 0
    assert notices(home) == {"old-channel": "none", "my-channel": NOTICE, "C00000002": NOTICE}
    old = setup.notice_time("1790900000")
    new = setup.notice_time("1700000000")
    assert (
        f"  Notices:          C00000002 (a channel ID): the notice posted {new}, also under the "
        f"name my-channel (was: the notice posted {old})" in script.shown
    )
    # The export reads one notice for the channel, by its ID or its name, with no conflict.
    loaded = config_module.load_config(settings(home))
    assert loaded.notice("C00000002", "my-channel") == loaded.notice("C00000002")


def test_156_a_notice_from_the_same_minute_still_shows_it_changed(home):
    existing(home)
    same_minute = "https://example.slack.com/archives/C00000002/p1790900005000000"
    _, script = change(home, "y", "", same_minute, "", "", "n")
    old = setup.notice_time("1790900000", seconds=True)
    new = setup.notice_time("1790900005", seconds=True)
    assert f"(was: the notice posted {old}, now the notice posted {new})" in script.text
    assert old != new


def two_names(home: Path) -> Path:
    """Two name keys whose notices link to C00000002, with different notices."""
    path = name_keyed(home)
    text = path.read_text(encoding="utf-8").replace(
        NAME_KEYED,
        NAME_KEYED + '\nslack_notices.my-old-channel = "https://example.slack.com/archives/'
        'C00000002/p1790800000000000"',
    )
    path.write_text(text, encoding="utf-8")
    return path


def test_156_every_name_key_that_changes_is_on_the_summary(home):
    two_names(home)
    _, script = change(home, "y", "", NOTICE, "", "", "n")
    line = next(s for s in script.shown if "C00000002 (a channel ID)" in s and "Notices" in s)
    assert f"was: the notice posted {setup.notice_time('1790900000')}" in line
    assert (
        f"under the name my-old-channel was: the notice posted {setup.notice_time('1790800000')}"
        in line
    )


def test_156_keeping_a_name_keyed_notice_never_looks_like_removing_it(home):
    name_keyed(home)
    # The channel's own link, then Enter at its notice question: the name-keyed notice stays.
    code, script = change(home, "y", "", LINK, "", "", "", "y")
    assert code == 0
    old = setup.notice_time("1790900000")
    assert f"press Enter to keep the notice posted {old}" in script.text
    assert (
        f"  Notices:          C00000002 (a channel ID): the notice posted {old}, under the "
        "name my-channel" in script.shown
    )
    assert "was:" not in script.text
    assert "No notice link yet" not in script.text
    assert notices(home)["my-channel"].endswith("p1790900000000000")


def test_156_a_key_that_isnt_a_channel_name_is_never_changed_or_printed(home):
    path = existing(home)
    odd = "https://app.slack.com/client/T00000001/C00000002"
    text = path.read_text(encoding="utf-8").replace(
        'slack_notices.C00000002 = "https://example.slack.com/archives/C00000002/'
        'p1790900000000000"',
        f'slack_notices."{odd}" = "https://example.slack.com/archives/C00000002/p1790900000000000"',
    )
    path.write_text(text, encoding="utf-8")
    before = path.read_bytes()
    code, script = change(home, "y", "", NOTICE, "", "", "n")
    assert code == 0
    assert odd not in script.text
    assert "also under the name" not in script.text
    assert path.read_bytes() == before


# --- #161: `diffdata settings` -------------------------------------------------------------


def test_settings_shows_each_setting_and_how_to_change_them(home, capsys):
    path = existing(home)
    path.write_text(
        path.read_text(encoding="utf-8").replace(
            'slack_channels = ["old-channel"]', 'slack_channels = ["old-channel", "C00000002"]'
        ),
        encoding="utf-8",
    )
    before = path.read_bytes()
    assert cli.main(["settings"]) == 0
    out = capsys.readouterr().out
    for shown in (
        f"Your settings, from {path}:",
        "Channels:         old-channel, C00000002 (a channel ID)",
        "old-channel: none (everyone agreed directly)",
        "C00000002 (a channel ID): the notice posted",
        "Workspace:        example.slack.com",
        "bucket example-bucket, folder team-a (the project code), project example-project",
        "Producer handle:  saved-handle-1 (a pseudonym)",
        "Not approved:     send yes",
        "2 opted-out people, 1 canvases, 1 Google Docs listed",
        "run `uv run diffdata settings` in your own terminal and answer y to Change something",
        f"editing {path}",
    ):
        assert shown in out, shown
    # Counts and times only: no opted-out ID, canvas, doc or notice link.
    for private in ("U00000001", "W00000002", "F00000001", "1AbCdEf", "/archives/", "://"):
        assert private not in out
    assert path.read_bytes() == before  # it only reads


def test_settings_without_a_config_says_to_run_setup(home, capsys):
    assert cli.main(["settings"]) == 1
    assert "There's no config.toml yet. Run `uv run diffdata setup" in capsys.readouterr().out


def test_settings_with_a_config_that_isnt_toml_says_so(home, capsys):
    path = settings(home)
    path.parent.mkdir(parents=True)
    path.write_text("not = [toml", encoding="utf-8")
    assert cli.main(["settings"]) == 1
    out = capsys.readouterr().out
    assert "can't be read as TOML" in out and setup.NOTHING_WRITTEN not in out


SETTINGS_ODD = """\
[sources]
slack_channels = ["https://example.slack.com/archives/C00000004", "#Old-Channel", "a b", 7]
slack_workspace_url = "https://example.slack.com"
slack_notices."https://example.slack.com/archives/C00000004" = "{notice}"
slack_notices.old-channel = "none"
slack_opted_out = "U00000001"

[local]
data_dir = 5

[store]
bucket = "https://example.com/not-a-bucket"
folder = true
project = ["example-project"]
producer = ""
send_not_approved = false
"""


def test_settings_never_prints_a_link_and_shows_odd_values_sanely(home, capsys):
    path = settings(home)
    path.parent.mkdir(parents=True)
    notice = "https://example.slack.com/archives/C00000004/p1790900000000000"
    path.write_text(SETTINGS_ODD.format(notice=notice), encoding="utf-8")
    assert cli.main(["settings"]) == 0
    out = capsys.readouterr().out
    assert "://" not in out and "/archives/" not in out and "example.com" not in out
    assert "Channels:         C00000004 (a channel ID), old-channel, an entry setup can't" in out
    # A notice keyed by the channel's link is found for the channel listed by its link.
    assert "C00000004 (a channel ID): the notice posted" in out
    assert "old-channel: none (everyone agreed directly)" in out
    assert "Data folder:      5" in out
    assert "bucket a link (not shown), folder true (the project code), project a value" in out
    assert "Producer handle:  not set" in out
    assert "Not approved:     send false" in out
    assert "? opted-out people" in out and "U00000001" not in out


@pytest.mark.parametrize(
    "text",
    ['[sources]\nslack_channels = "general"\n', "sources = 3\n", "[store\n"],
)
def test_settings_with_bad_types_says_what_to_fix_without_a_traceback(home, capsys, text):
    path = settings(home)
    path.parent.mkdir(parents=True)
    path.write_text(text, encoding="utf-8")
    assert cli.main(["settings"]) == 1
    out = capsys.readouterr().out
    assert out.startswith("diffdata settings: ") and "Traceback" not in out


# --- #163: `diffdata settings` asks whether to change them; a re-run of setup changes nothing


def settings_run(home, *answers, person=True, not_approved=("n",)) -> tuple[int, Script]:
    script = Script(*answers, not_approved=not_approved)
    code = setup.settings_command(person, prompter=script, picker=no_picker, choose=fixed())
    return code, script


@pytest.mark.parametrize("answer", ["", "n", "No"])
def test_settings_shows_then_enter_or_n_changes_nothing(home, answer):
    path = existing(home)
    before = path.read_bytes()
    code, script = settings_run(home, answer)
    assert code == 0 and script.answers == []
    assert script.shown[0].startswith("Your settings, from ")
    assert script.shown[-1] == setup.CHANGE_QUESTION
    assert setup.SETTINGS_CHANGE in script.shown
    assert path.read_bytes() == before


def test_settings_y_asks_each_question_with_the_current_values_as_defaults(home):
    path = existing(home)
    code, script = settings_run(home, "y", *CHANGE)
    assert code == 0
    assert "Your config.toml has these team values:" in script.text
    assert "Channels [Enter keeps: old-channel; what you type replaces this list]" in script.text
    assert "Producer handle [Enter for saved-handle-1]" in script.text
    assert tomllib.loads(path.read_text(encoding="utf-8"))["sources"]["slack_channels"] == [
        "new-channel"
    ]
    assert (path.parent / setup.BACKUP_NAME).exists()


def test_settings_another_answer_asks_again(home):
    existing(home)
    _, script = settings_run(home, "maybe", "")
    assert asked(script, setup.CHANGE_QUESTION) == 2
    assert "Please type y or n, or press Enter for n." in script.text


def test_settings_outside_a_terminal_only_shows_them(home):
    path = existing(home)
    before = path.read_bytes()
    code, script = settings_run(home, person=False)
    assert code == 0
    assert setup.CHANGE_QUESTION not in script.shown
    assert script.shown[-1] == setup.SETTINGS_ELSEWHERE
    assert path.read_bytes() == before


def test_the_settings_command_asks_only_a_person_and_never_under_claude(home, monkeypatch):
    seen = []
    monkeypatch.setattr(setup, "settings_command", lambda person: seen.append(person) or 0)
    monkeypatch.setattr(cli.review, "in_terminal", lambda i, o: True)
    monkeypatch.delenv("CLAUDECODE", raising=False)
    assert cli.main(["settings"]) == 0
    monkeypatch.setenv("CLAUDECODE", "1")
    assert cli.main(["settings"]) == 0
    monkeypatch.setattr(cli.review, "in_terminal", lambda i, o: False)
    monkeypatch.delenv("CLAUDECODE")
    assert cli.main(["settings"]) == 0
    assert seen == [True, False, False]


def test_a_rerun_of_setup_points_to_settings_and_changes_nothing(home):
    path = existing(home)
    before = path.read_bytes()
    code, script = run(home, team=None, not_approved=())
    assert code == 0 and script.answers == []
    assert setup.ALREADY.format(path=path) in script.shown
    assert not any(line.endswith(("? [y/n] ", ": ")) for line in script.shown)
    assert path.read_bytes() == before
    assert not (path.parent / setup.BACKUP_NAME).exists()


def test_must_refuse_30_a_team_file_that_doesnt_match_is_never_applied_without_a_question(home):
    path = existing(home)
    before = path.read_bytes()
    other = team_file(home, name="team-b", folder="team-b")
    code, script = run(home, "y", team=other)  # put its key in place anyway? yes
    assert code == 0
    assert "don't match" in script.text
    assert asked(script, "Put the team file's") == 1
    assert path.read_bytes() == before  # its team values were never applied
    assert tomllib.loads(path.read_text(encoding="utf-8"))["store"]["folder"] == "team-a"
    assert other.exists()


def test_a_change_needs_a_config(home):
    with pytest.raises(SetupError, match="There's no config.toml yet"):
        change(home)
