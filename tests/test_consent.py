"""Approving, skipping and withdrawing the canvases and Google files the reference log finds,
typed in a terminal (CON-1, CON-3). One test or more for each item on the must-refuse list
in the plan on #65. Synthetic fixtures only."""

import io
import json
import os
import re
import unicodedata
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from test_google_fetch import TOKEN, FakeGoogle

from diffdata.cli import main
from diffdata.collect import google_fetch
from diffdata.common import export as producer_export
from diffdata.common.config import Config
from diffdata.consent import approvals, review
from diffdata.discover.slack_export import build, canvases_due
from diffdata.discover.slack_inbox import begin, check, open_run, save
from diffdata.scrub import run as scrub_run

CHANNEL = "C00000001"
PARENT = "1791295200.000100"
CANVAS = "F00000010"
T0 = datetime(2026, 10, 8, 12, 0, tzinfo=UTC)
LATER = T0 + timedelta(days=1)
FIXTURES = Path(__file__).parent / "fixtures" / "slack"
DOC = "google:FAKE-DOC-0010"
SHEET = "google:FAKE-SHEET-0010"
SLIDES = "google:FAKE-SLIDES-0010"
DRIVE = "google:FAKE-FILE-0010"
TEAM_NOTES = "slack-file:F00000013"
TAB = "slack-file:F00000014"
SHEET_LINK = "<https://docs.google.com/spreadsheets/d/FAKE-SHEET-0010/edit#gid=0|Budget sheet>"
DRIVE_LINK = "<https://drive.google.com/file/d/FAKE-FILE-0010/view?usp=sharing>"
# The list, oldest first: a) the doc, b) the Drive file, whose type isn't known, c) the
# canvas shared as an attachment, d) the canvas a tab notice names. Never the sheet or the
# slides (#167).
LISTED = [DOC, DRIVE, TEAM_NOTES, TAB]
# Nothing identifying may reach Claude's chat: the build's output and every error message.
PRIVATE = ("FAKE-", "F0000", "U0000", "Draft", "Budget", "Team notes", "Sam", "http")


@pytest.fixture
def config(tmp_path):
    config_file = tmp_path / "home" / ".diffdata" / "config.toml"
    config_file.parent.mkdir(parents=True)
    config_file.write_text("# synthetic: the tests pass their settings directly\n")
    return Config(
        data_dir=tmp_path / "data",
        slack_channels=("example-channel",),
        slack_notices=(("example-channel", "none"), ("other-channel", "none")),
        slack_workspace_url="https://example.slack.com",
        slack_canvases=(CANVAS,),
        path=config_file,
    )


@pytest.fixture
def export(config, slack_run, slack_response):
    """One /slack-export run, then the build: the channel, its thread and the listed canvas."""

    def run(when=T0, channel="references_channel.txt", settings=None):
        settings = settings or config
        canvas_text = (FIXTURES / "references_canvas.json").read_text(encoding="utf-8")
        reads = [
            ("slack_read_channel", {"channel_id": CHANNEL}, slack_response(channel)),
            (
                "slack_read_thread",
                {"channel_id": CHANNEL, "message_ts": PARENT},
                slack_response("references_thread.txt"),
            ),
            ("slack_read_canvas", {"canvas_id": CANVAS}, [{"type": "text", "text": canvas_text}]),
        ]
        slack_run(settings, when, reads)
        return build(settings)

    return run


@pytest.fixture
def terminal(monkeypatch):
    """A person at a terminal, wide enough that each item fits on one line. The tests of the
    check itself, and of wrapping, don't use this as it is."""
    monkeypatch.setattr(review, "is_terminal", lambda stream: True)
    monkeypatch.setattr(review, "screen_width", lambda stdout: 1000)


class Typed(io.StringIO):
    """What the person types. `meanwhile` runs while the list is on screen, before the
    answer arrives, as another command might."""

    def __init__(self, text: str, meanwhile=None):
        super().__init__(text)
        self.meanwhile = meanwhile

    def readline(self, *args):
        if self.meanwhile:
            self.meanwhile()
        return super().readline(*args)


class CtrlC(io.StringIO):
    def readline(self, *args):
        raise KeyboardInterrupt


def answer(config, text, step="review", meanwhile=None, settings=None):
    """Run review or withdraw with this answer. Returns the exit code and the screen."""
    screen = io.StringIO()
    run = review.run_review if step == "review" else review.run_withdraw
    stdin = text if isinstance(text, io.StringIO) else Typed(text, meanwhile)
    code = run(settings or config, stdin, screen, now=T0 + timedelta(hours=1))
    return code, screen.getvalue()


def approvals_file(config) -> Path:
    return config.path.parent / "approvals.jsonl"


def decisions(config) -> dict[str, str]:
    return approvals.read_decisions(approvals_file(config))


def items(screen: str) -> list[str]:
    return re.findall(r"^[a-z]+\) .*$", screen, re.MULTILINE)


def log(config) -> dict[str, dict]:
    path = config.data_dir / "references" / "references.jsonl"
    lines = path.read_text(encoding="utf-8").split("\n")
    return {entry["key"]: entry for entry in map(json.loads, filter(None, lines))}


def edited(tmp_path, fixture: str, old: str, new: str) -> str:
    text = (FIXTURES / fixture).read_text(encoding="utf-8")
    assert old in text
    path = tmp_path / f"edited-{len(list(tmp_path.glob('edited-*')))}-{fixture}"
    path.write_text(text.replace(old, new), encoding="utf-8")
    return str(path)


# The review screen


def test_the_screen_says_what_approving_means_then_lists_one_line_per_item(
    config, export, terminal
):
    export()
    code, screen = answer(config, "\n")
    assert code == 0
    for text in (
        "What approving means:",
        "reads an approved canvas on every /slack-export from now on,\n    and keeps every version",
        "Claude reads an approved canvas in full",
        "Approve only what your team agreed to share. A doc others wrote may\n    need their",
        "A skipped item isn't asked about again.",
        "An approved\n    Google Doc is fetched by uv run diffdata collect google-docs",
        "Other Google files aren't fetched.",
    ):
        assert text in screen
    assert "wait" not in screen.split("a)")[0]  # nothing approved waits for a fetcher (#97)
    for name in ("REVIEW_INTRO", "REVIEW_ANSWERS", "WITHDRAW_INTRO", "WITHDRAW_ANSWERS"):
        text = getattr(review, name).format(count=26)
        assert max(len(line) for line in text.split("\n")) < 80  # fits an 80-column window
    lines = items(screen)
    assert [line[:2] for line in lines] == ["a)", "b)", "c)", "d)"]
    assert lines[0] == (
        "a) Google Doc · https://docs.google.com/document/d/FAKE-DOC-0010/edit#heading=h.fake01"
        ' · "Draft plan" · first referenced 2026-10-06 in #example-channel'
    )
    assert lines[3] == (
        "d) Slack canvas · ID F00000014, with no link in the saved data"
        " · first referenced 2026-10-07 in #example-channel"
    )


def test_attachments_and_ordinary_links_are_never_on_the_list(config, export, terminal):
    # Must refuse 7: the fixture also holds 3 attachments and 4 ordinary links.
    export()
    _, screen = answer(config, "all\n")
    assert sorted(decisions(config)) == sorted(LISTED)
    for kept_out in ("review.pdf", "example.org", "code.example.com", "folders", "archives"):
        assert kept_out not in screen


def test_a_canvas_id_too_short_to_be_real_isnt_offered(config, export, terminal, tmp_path):
    # From the review: the approvals file takes only real-looking keys, so answering about
    # this one would write a line diffdata can't read back.
    short = SHEET_LINK + " <https://example.slack.com/docs/T00000000/F12345>"
    export(T0, edited(tmp_path, "references_channel.txt", SHEET_LINK, short))
    assert log(config)["slack-file:F12345"]["state"] == "new"
    _, screen = answer(config, "all\n")
    assert "F12345" not in screen
    assert sorted(decisions(config)) == sorted(LISTED)


def test_letters_go_past_z():
    assert review.letters(28)[:2] == ["a", "b"]
    assert review.letters(28)[-3:] == ["z", "aa", "ab"]


# Sheets and Slides are never offered (#167, must-refuse 8)

ONLY_DOCS = "only Google Docs are fetched"


def fetched_or_left_out(config) -> tuple[set[str], set[str]]:
    """The Google files to_fetch() keeps, and those it counts as "not a Google Doc"."""
    wanted = google_fetch.to_fetch(config)
    return (
        {f"google:{doc}" for doc, _ in wanted.docs},
        {f"google:{doc}" for doc in wanted.not_docs},
    )


def drive_link_as(tmp_path, *paths: str) -> str:
    """The channel with the Drive file also linked as each of these kinds of file."""
    links = [f"<https://docs.google.com/{path}/d/FAKE-FILE-0010/edit>" for path in paths]
    return edited(
        tmp_path, "references_channel.txt", DRIVE_LINK, " and ".join([DRIVE_LINK, *links])
    )


def keep_in_log(config, *keys: str, **changes) -> None:
    """Keep only these sources in the saved log, changed as given."""
    entries = [entry | changes for key, entry in log(config).items() if key in keys]
    assert len(entries) == len(keys)
    path = config.data_dir / "references" / "references.jsonl"
    path.write_text("".join(json.dumps(e) + "\n" for e in entries), encoding="utf-8")


# Not answers: a range, and letters past the list, where the sheet and slides would be.
@pytest.mark.parametrize(
    "typed, is_answer",
    [
        ("all", True),
        ("none", True),
        ("all but a", True),
        ("all but b-d", False),
        ("all but e", False),
        ("all but f", False),
    ],
)
def test_must_refuse_167_8_no_answer_reaches_a_new_sheet_or_slides_file(
    config, export, terminal, typed, is_answer
):
    export()
    code, screen = answer(config, typed + "\n")
    assert "FAKE-SHEET" not in screen and "FAKE-SLIDES" not in screen
    assert len(items(screen)) == 4 and "4 new canvas(es) and Google file(s)" in screen
    assert code == (0 if is_answer else 1)
    assert set(decisions(config)) == (set(LISTED) if is_answer else set())
    build(config)
    for key in (SHEET, SLIDES):
        assert (log(config)[key]["state"], log(config)[key]["reason"]) == (
            "not-collected",
            ONLY_DOCS,
        )


# Saved by a version from before #167, they're new.
@pytest.mark.parametrize("saved", ["new", "not-collected"])
def test_must_refuse_167_8_with_only_sheets_and_slides_nothing_is_waiting(
    config, export, terminal, saved, capsys
):
    export()
    reason = None if saved == "new" else ONLY_DOCS
    keep_in_log(config, SHEET, SLIDES, state=saved, reason=reason)
    assert answer(config, "all\n") == (0, "Nothing is waiting for review.\n")
    capsys.readouterr()  # what the saves above printed
    # The export's review says the same, so its rounds end with no question and no Claude.
    asked: list[str] = []
    said: list[str] = []
    assert producer_export.collect_canvases(
        config, lambda *a: asked.append("claude"), [], asked.append, said.append
    )
    assert asked == [] and said == ["\n== Review =="]
    assert capsys.readouterr().out == "Nothing is waiting for review.\n"
    assert not approvals_file(config).exists()


def test_must_refuse_167_8_the_build_doesnt_count_sheets_and_slides_as_waiting(
    config, export, terminal
):
    assert "4 canvas(es) or Google file(s) are waiting for review." in export()
    answer(config, "all\n")
    report = build(config)
    assert "waiting for review" not in report
    assert "4 Google file(s)" in report  # still in the log, and still counted in it
    assert {SHEET, SLIDES} <= set(log(config))


@pytest.mark.parametrize("key", [SHEET, SLIDES])
@pytest.mark.parametrize(
    "decision, state",
    [("approved", "approved"), ("skipped", "declined"), ("withdrawn", "withdrawn")],
)
def test_must_refuse_167_8_an_earlier_answer_never_changes(
    config, export, terminal, key, decision, state
):
    approvals.record(approvals_file(config), [(key, decision)], "all", T0)
    before = approvals_file(config).read_bytes()
    export()
    assert (log(config)[key]["state"], log(config)[key]["reason"]) == (state, ONLY_DOCS)
    assert approvals_file(config).read_bytes() == before  # the build never writes it
    code, screen = answer(config, "all\n")
    assert code == 0 and "FAKE-SHEET" not in screen and "FAKE-SLIDES" not in screen
    assert approvals_file(config).read_bytes().startswith(before)  # only added to
    assert decisions(config) == {key: decision} | dict.fromkeys(LISTED, "approved")
    build(config)
    assert log(config)[key]["state"] == state
    fetched, left_out = fetched_or_left_out(config)
    assert fetched == {DOC, DRIVE}
    assert left_out == ({key} if decision == "approved" else set())


@pytest.mark.parametrize("key, kind", [(SHEET, "Google Sheet"), (SLIDES, "Google Slides")])
def test_an_approved_sheet_or_slides_file_can_still_be_withdrawn(
    config, export, terminal, key, kind
):
    approvals.record(approvals_file(config), [(key, "approved")], "all", T0)
    export()
    assert fetched_or_left_out(config) == (set(), {key})
    code, screen = answer(config, "a\n", "withdraw")
    assert code == 0 and "Withdrawn: 1." in screen
    assert [line.split(" · ")[0] for line in items(screen)] == [f"a) {kind}"]
    assert decisions(config) == {key: "withdrawn"}
    assert fetched_or_left_out(config) == (set(), set())
    build(config)
    assert log(config)[key]["state"] == "withdrawn"
    assert "Nothing was approved at review" in answer(config, "\n", "withdraw")[1]
    assert len(items(answer(config, "\n")[1])) == 4


@pytest.mark.parametrize("path", ["spreadsheets", "presentation"])
def test_must_refuse_167_8_a_drive_link_found_to_be_a_sheet_or_slides_leaves_the_list(
    config, export, terminal, tmp_path, path
):
    export()
    assert "b) Google Drive file · https://drive.google.com/" in answer(config, "\n")[1]
    export(LATER, drive_link_as(tmp_path, path))
    _, screen = answer(config, "all\n")
    assert "FAKE-FILE" not in screen
    assert set(decisions(config)) == {DOC, TEAM_NOTES, TAB}
    assert log(config)[DRIVE]["reason"] == ONLY_DOCS
    # Linked as a Doc after that, it's offered: the last link read decides.
    export(LATER + timedelta(days=1), drive_link_as(tmp_path, path, "document"))
    assert [line.split(" · ")[0] for line in items(answer(config, "\n")[1])] == ["a) Google Doc"]


@pytest.mark.parametrize(
    "decision, state",
    [("approved", "approved"), ("skipped", "declined"), ("withdrawn", "withdrawn")],
)
def test_must_refuse_167_8_an_answer_about_a_drive_link_holds_whatever_its_type_becomes(
    config, export, terminal, tmp_path, decision, state
):
    approvals.record(approvals_file(config), [(DRIVE, decision)], "all", T0)
    approved = {DRIVE} if decision == "approved" else set()
    for days, paths, expected in (
        (0, [], (approved, set())),
        (1, ["spreadsheets"], (set(), approved)),
        (2, ["spreadsheets", "document"], (approved, set())),
    ):
        export(T0 + timedelta(days=days), drive_link_as(tmp_path, *paths))
        assert log(config)[DRIVE]["state"] == state
        assert "FAKE-FILE" not in answer(config, "\n")[1]
        assert fetched_or_left_out(config) == expected
    assert decisions(config) == {DRIVE: decision}


def test_must_refuse_167_8_a_file_taken_out_of_config_isnt_offered_when_its_type_changes(
    config, export, terminal, tmp_path
):
    # Leaving google_docs withdraws it, and only its state in the log shows that. So the
    # state stays while it's known as a sheet.
    listed = replace(config, google_docs=(DRIVE.removeprefix("google:"),))
    export(T0, drive_link_as(tmp_path, "spreadsheets"), listed)
    assert log(config)[DRIVE]["state"] == "approved"
    assert fetched_or_left_out(listed) == (set(), {DRIVE})
    build(config)  # no longer listed
    assert log(config)[DRIVE]["state"] == "withdrawn"
    export(LATER, drive_link_as(tmp_path, "spreadsheets", "document"))
    assert (log(config)[DRIVE]["type"], log(config)[DRIVE]["state"]) == ("google-doc", "withdrawn")
    assert "FAKE-FILE" not in answer(config, "\n")[1]


def test_must_refuse_167_8_a_type_found_while_the_list_is_shown_records_nothing(
    config, export, terminal, capsys
):
    export()
    path = config.data_dir / "references" / "references.jsonl"

    def a_build_finds_its_type():
        text = path.read_text(encoding="utf-8")
        assert text.count('"google-file"') == 1
        path.write_text(text.replace('"google-file"', '"google-sheet"'), encoding="utf-8")

    assert answer(config, "all\n", meanwhile=a_build_finds_its_type)[0] == 1
    assert "Something changed while the list was shown" in capsys.readouterr().err
    assert not approvals_file(config).exists()


# A Doc's ID in a wrong link, which opens it as a Sheet or Slides file. A file counts as a
# Doc once any saved fetch got it, if it's opted in, withdrawn or skipped. It's never offered.
WRONG = "FAKE-WRONG-LINK-0000001"
WRONG_KEY = f"google:{WRONG}"
WITHDRAWN = "Withdrawn: collected, listed or approved before, but not now."
NOT_GOT = f"Not collected: {ONLY_DOCS}. Recorded as approved."
SAVES_NOTHING = "a failed fetch"


def cant_reach(reason: str) -> str:
    return f"Listed in config.toml or approved, but diffdata can't reach it: {reason}."


def saved_fetches(config) -> list[Path]:
    return sorted((config.data_dir / "documents" / "google-doc" / WRONG / "raw").glob("*"))


def fetch_each(config, *answers: str):
    """Fetch WRONG once for each answer from a fake Google, before the log has its link. An
    answer is "doc", "no access", "not found", SAVES_NOTHING, or another file's mimeType."""
    for day, said in enumerate(answers):
        google = FakeGoogle()
        if said != "not found":
            kind = google_fetch.GOOGLE_DOC if "/" not in said else said
            google.docs[WRONG] = google.doc(mimeType=kind)
        if said == "no access":
            google.fail[WRONG] = [403]
        if said == SAVES_NOTHING:
            google.fail[WRONG] = [500] * google_fetch.ATTEMPTS
        google_fetch.collect(
            replace(config, google_docs=(WRONG,)),
            opener=google,
            token=TOKEN,
            pause=lambda _: None,
            now=T0 + timedelta(days=day),
        )


def linked_as(tmp_path, *paths: str) -> str:
    """The channel with WRONG linked as each of these kinds of file, in order."""
    links = [f"<https://docs.google.com/{path}/d/{WRONG}/edit>" for path in paths]
    return edited(tmp_path, "references_channel.txt", SHEET_LINK, " and ".join(links))


def unwrapped(screen: str) -> str:
    return re.sub(r"\s+", "", screen)


def check_wrong_link(config, export, tmp_path, expected, text, path="spreadsheets", settings=None):
    """Build with a wrong link to WRONG, then check its state, its reason and what
    references.md says, and that neither review nor the build's count has it."""
    link = f"{path}/d/{WRONG}"
    channel = edited(tmp_path, "references_channel.txt", "spreadsheets/d/FAKE-SHEET-0010", link)
    report = export(LATER, channel, settings)
    entry = log(config)[WRONG_KEY]
    assert (entry["state"], entry["reason"]) == expected
    view = (config.data_dir / "references" / "references.md").read_text(encoding="utf-8")
    section = next(s for s in view.split("\n### ") if f"`{WRONG_KEY}`" in s)
    assert section.split("\n")[2] == text
    assert "4 canvas(es) or Google file(s) are waiting for review." in report
    _, screen = answer(config, "\n", settings=settings)
    assert len(items(screen)) == 4 and WRONG not in screen


@pytest.mark.parametrize("path", ["spreadsheets", "presentation"])
@pytest.mark.parametrize(
    "answers, expected, text",
    [
        (["doc", "not found"], ("unreachable", "not found"), cant_reach("not found")),
        (["doc", "no access"], ("unreachable", "no access"), cant_reach("no access")),
        (
            ["doc", "no access", "not found"],
            ("unreachable", "not found"),
            cant_reach("not found"),
        ),
        (
            ["no access", "doc", "not found"],
            ("unreachable", "not found"),
            cant_reach("not found"),
        ),
        (["not found"], ("approved", ONLY_DOCS), NOT_GOT),
        (["not found", "doc"], ("collected", None), "Collected."),
        (["doc", SAVES_NOTHING], ("collected", None), "Collected."),
        ([SAVES_NOTHING], ("approved", ONLY_DOCS), NOT_GOT),
    ],
)
def test_must_refuse_167_8_a_wrong_link_to_a_doc_never_offers_it(
    config, export, terminal, tmp_path, path, answers, expected, text
):
    approvals.record(approvals_file(config), [(WRONG_KEY, "approved")], "all", T0)
    fetch_each(config, *answers)
    check_wrong_link(config, export, tmp_path, expected, text, path)


@pytest.mark.parametrize(
    "kind", ["spreadsheet", "presentation", "folder", "shortcut", "not-google/pdf"]
)
def test_a_file_google_says_isnt_a_doc_never_counts_as_one(
    config, export, terminal, tmp_path, kind
):
    fetch_each(config, kind if "/" in kind else f"application/vnd.google-apps.{kind}")
    [saved] = saved_fetches(config)
    assert {p.name for p in saved.iterdir()} == {"access.json", "fetch.json"}
    approvals.record(approvals_file(config), [(WRONG_KEY, "approved")], "all", T0)
    check_wrong_link(config, export, tmp_path, ("approved", ONLY_DOCS), NOT_GOT)


def unfinished(fetch: Path) -> None:
    (fetch / "fetch.json").unlink()


def unreadable(fetch: Path) -> None:
    (fetch / "fetch.json").write_text("not JSON")


def no_proof(fetch: Path) -> None:  # a Sheet can have comments and revisions too
    for path in fetch.iterdir():
        if path.name not in ("fetch.json", "comments.json", "revisions.json"):
            path.unlink()


def only_refused(fetch: Path) -> None:  # whatever else is there, it says it got nothing
    (fetch / "access.json").write_text('{"reason": "no access"}')


def damaged_metadata(fetch: Path) -> None:
    (fetch / "metadata.json").write_bytes(b"\xff")


def only(name: str):
    def keep(fetch: Path) -> None:
        for path in fetch.iterdir():
            if path.name not in ("fetch.json", name):
                path.unlink()
        (fetch / name).write_text("{}")

    return keep


@pytest.mark.parametrize(
    "change, is_a_doc",
    [
        (unfinished, False),
        (unreadable, False),
        (no_proof, False),
        (only_refused, False),
        (damaged_metadata, True),
        (only("metadata.json"), True),
        (only("changelog.json"), True),
        (only("export.txt"), True),
        (only("revision-2.txt"), True),
    ],
)
def test_only_a_fetch_that_can_be_read_and_got_the_doc_shows_its_a_doc(
    config, export, terminal, tmp_path, change, is_a_doc
):
    fetch_each(config, "doc", "not found")
    change(saved_fetches(config)[0])
    approvals.record(approvals_file(config), [(WRONG_KEY, "approved")], "all", T0)
    if is_a_doc:
        expected, text = ("unreachable", "not found"), cant_reach("not found")
    else:
        expected, text = ("approved", ONLY_DOCS), NOT_GOT
    check_wrong_link(config, export, tmp_path, expected, text)


def test_a_reason_that_cant_be_read_after_the_doc_was_fetched(config, export, terminal, tmp_path):
    fetch_each(config, "doc", "not found")
    (saved_fetches(config)[1] / "access.json").write_bytes(b"\xff")
    approvals.record(approvals_file(config), [(WRONG_KEY, "approved")], "all", T0)
    reason = "it couldn't be read"
    check_wrong_link(config, export, tmp_path, ("unreachable", reason), cant_reach(reason))


@pytest.mark.parametrize("newest", ["doc", "not found"])
def test_must_refuse_167_8_a_fetched_doc_withdrawn_under_a_wrong_link_stays_withdrawn(
    config, export, terminal, tmp_path, newest
):
    fetch_each(config, "doc", newest)
    approvals.record(approvals_file(config), [(WRONG_KEY, "withdrawn")], "a", T0)
    check_wrong_link(config, export, tmp_path, ("withdrawn", None), WITHDRAWN)


def test_must_refuse_167_8_a_fetched_doc_skipped_under_a_wrong_link_stays_skipped(
    config, export, terminal, tmp_path
):
    fetch_each(config, "doc", "not found")
    approvals.record(approvals_file(config), [(WRONG_KEY, "skipped")], "none", T0)
    text = "Declined: skipped at review, so it isn't asked about again."
    check_wrong_link(config, export, tmp_path, ("declined", None), text)


@pytest.mark.parametrize("path", ["spreadsheets", "presentation"])
def test_must_refuse_167_8_a_fetched_doc_with_no_answer_isnt_offered_under_a_wrong_link(
    config, export, terminal, tmp_path, path
):
    # Listed when it was fetched, but not now, and the log never had it. An earlier fetch
    # isn't an answer. If it made this one withdrawn, the log would keep that, over a skip
    # that couldn't be read at the time (see the test below).
    fetch_each(config, "doc", "not found")
    expected, text = ("not-collected", ONLY_DOCS), f"Not collected: {ONLY_DOCS}."
    check_wrong_link(config, export, tmp_path, expected, text, path)
    assert WRONG not in {s.id for s in scrub_run.sources(config)[0]}
    # Once its type is corrected, it's offered, like any Doc with no answer.
    export(LATER + timedelta(days=1), linked_as(tmp_path, path, "document"))
    assert (log(config)[WRONG_KEY]["state"], log(config)[WRONG_KEY]["reason"]) == ("new", None)
    assert WRONG in unwrapped(answer(config, "\n")[1])


@pytest.mark.parametrize("saved", ["new", "not-collected", "history-only", "taken-back"])
def test_must_refuse_167_8_no_saved_state_offers_a_fetched_doc_under_a_wrong_link(
    config, export, terminal, saved
):
    export()
    folder = config.data_dir / "documents" / "google-doc"
    fetch_each(config, "doc", "not found")
    (folder / WRONG).rename(folder / SHEET.removeprefix("google:"))
    keep_in_log(config, SHEET, state=saved)
    assert answer(config, "all\n") == (0, "Nothing is waiting for review.\n")
    build(config)
    # Not withdrawn, which the log would keep. None of these saved states is opted in.
    assert (log(config)[SHEET]["state"], log(config)[SHEET]["reason"]) == (
        "not-collected",
        ONLY_DOCS,
    )


NOT_YET = ("not-collected", ONLY_DOCS)
UNREACHABLE = ("unreachable", "not found")


# Each state: with the approvals unreadable under a wrong link, then readable again, then
# with the link corrected. The second and third are main's, and so is the first when the
# newest fetch holds the Doc. `first` is what a readable build saves before all that. With
# none, the unreadable build is the first to log the file.
@pytest.mark.parametrize("path", ["spreadsheets", "presentation"])
@pytest.mark.parametrize(
    "answers, decision, first, unreadable_state, after",
    [
        (["doc", "not found"], "skipped", ("declined", None), NOT_YET, ("declined", None)),
        (["doc", "not found"], "skipped", None, NOT_YET, ("declined", None)),
        (["doc", "not found"], "approved", UNREACHABLE, ("withdrawn", None), UNREACHABLE),
        (["doc", "not found"], "approved", None, NOT_YET, UNREACHABLE),
        (
            ["doc", "not found"],
            "withdrawn",
            ("withdrawn", None),
            ("withdrawn", None),
            ("withdrawn", None),
        ),
        (["doc", "not found"], "withdrawn", None, NOT_YET, ("withdrawn", None)),
        (["doc"], "skipped", None, ("withdrawn", None), ("withdrawn", None)),
        (["doc"], "approved", ("collected", None), ("withdrawn", None), ("collected", None)),
        (["doc"], "withdrawn", None, ("withdrawn", None), ("withdrawn", None)),
    ],
)
def test_must_refuse_167_8_an_answer_holds_after_the_approvals_couldnt_be_read(
    config, export, terminal, tmp_path, path, answers, decision, first, unreadable_state, after
):
    fetch_each(config, *answers)
    file = approvals_file(config)
    approvals.record(file, [(WRONG_KEY, decision)], "all", T0)
    good = file.read_bytes()
    damaged = good + b"not JSON\n"

    def check_state(expected, code, saved):
        entry = log(config)[WRONG_KEY]
        assert (entry["state"], entry["reason"]) == expected
        done, screen = answer(config, "\n")
        assert done == code and WRONG not in unwrapped(screen)
        if entry["reason"] == ONLY_DOCS:
            assert WRONG not in {s.id for s in scrub_run.sources(config)[0]}
        assert file.read_bytes() == saved

    if first:
        export(LATER, linked_as(tmp_path, path))
        check_state(first, 0, good)
    file.write_bytes(damaged)
    report = export(LATER + timedelta(days=1), linked_as(tmp_path, path))
    assert "approvals" in report
    check_state(unreadable_state, 1, damaged)
    file.write_bytes(good)
    build(config)
    check_state(after, 0, good)
    export(LATER + timedelta(days=2), linked_as(tmp_path, path, "document"))
    assert log(config)[WRONG_KEY]["type"] == "google-doc"
    check_state(after, 0, good)


@pytest.mark.parametrize("path", ["spreadsheets", "presentation"])
def test_must_refuse_167_8_a_fetched_doc_taken_out_of_config_stays_withdrawn_when_corrected(
    config, export, terminal, tmp_path, path
):
    # Here the log did have it as opted in, so it's withdrawn, as on main.
    fetch_each(config, "doc", "not found")
    listed = replace(config, google_docs=(WRONG,))
    export(LATER, linked_as(tmp_path, path), listed)
    assert log(config)[WRONG_KEY]["state"] == "unreachable"
    build(config)  # no longer listed
    assert (log(config)[WRONG_KEY]["state"], log(config)[WRONG_KEY]["reason"]) == (
        "withdrawn",
        None,
    )
    export(LATER + timedelta(days=1), linked_as(tmp_path, path, "document"))
    entry = log(config)[WRONG_KEY]
    assert (entry["type"], entry["state"]) == ("google-doc", "withdrawn")
    assert WRONG not in unwrapped(answer(config, "\n")[1])


def test_the_scrub_still_uses_a_docs_earlier_copy_under_a_wrong_link(
    config, export, terminal, tmp_path
):
    listed = replace(config, google_docs=(WRONG,))
    fetch_each(config, "doc", "not found")
    expected = ("unreachable", "not found")
    text = cant_reach("not found")
    check_wrong_link(config, export, tmp_path, expected, text, settings=listed)
    found = [s for s in scrub_run.sources(listed)[0] if s.kind == "google-doc"]
    assert [(s.id, s.original.is_file()) for s in found] == [(WRONG, True)]


# The answers


@pytest.mark.parametrize(
    "typed, skipped",
    [
        ("all", []),
        ("none", LISTED),
        ("all but b, d", [DRIVE, TAB]),
        ("all but b,d", [DRIVE, TAB]),
        ("  ALL  but  b   d ", [DRIVE, TAB]),
    ],
)
def test_each_answer_records_the_right_decisions(config, export, terminal, typed, skipped):
    export()
    code, screen = answer(config, typed + "\n")
    assert code == 0
    assert decisions(config) == {key: "skipped" if key in skipped else "approved" for key in LISTED}
    assert f"Recorded: {4 - len(skipped)} approved, {len(skipped)} skipped." in screen
    rows = [json.loads(line) for line in approvals_file(config).read_text().split("\n") if line]
    assert {row["answer"] for row in rows} == {" ".join(typed.lower().split())}
    assert {row["at"] for row in rows} == {"2026-10-08T13:00:00Z"}


HAND_RUN = "uv run diffdata collect google-docs sign-in"


def test_by_hand_the_review_says_the_steps_to_run_next(config, export, terminal):
    export()
    code, screen = answer(config, "all\n")
    assert code == 0 and HAND_RUN in screen and "The next /slack-export reads" in screen


def test_under_the_export_the_review_leaves_out_the_hand_run_steps(config, export, terminal):
    # #165: the export runs those steps itself, and says what comes next.
    export()
    screen = io.StringIO()
    code = review.run_review(
        config, Typed("all\n"), screen, now=T0 + timedelta(hours=1), under_export=True
    )
    assert code == 0
    assert "Recorded: 4 approved, 0 skipped." in screen.getvalue()
    assert HAND_RUN not in screen.getvalue()
    assert "The next /slack-export reads" not in screen.getvalue()
    assert set(decisions(config).values()) == {"approved"}  # recorded as by hand


def test_the_approvals_file_holds_keys_decisions_times_and_answers_only(config, export, terminal):
    # Must refuse 14: no titles, names or link text in the approvals file.
    export()
    answer(config, "all but a\n")
    text = approvals_file(config).read_text(encoding="utf-8")
    for line in filter(None, text.split("\n")):
        assert sorted(json.loads(line)) == ["answer", "at", "decision", "key"]
    for private in ("Draft", "Budget", "Team notes", "Sam", "example-channel", "http"):
        assert private not in text


@pytest.mark.parametrize(
    "typed", ["yes", "a, b", "all but z", "all but", "all but b,", "approve all", "all, but b"]
)
def test_an_answer_review_doesnt_take_records_nothing(config, export, terminal, typed):
    # Must refuse 2.
    export()
    code, screen = answer(config, typed + "\n")
    assert code == 1
    assert "That isn't an answer review takes, so nothing was recorded." in screen
    assert "Type all, none, or all but and the letters to skip, such as: all but b, d" in screen
    assert not approvals_file(config).exists()


@pytest.mark.parametrize("typed", ["\n", "   \n", "", CtrlC()])
def test_no_answer_approves_nothing_and_the_items_stay_on_the_list(config, export, terminal, typed):
    # Must refuse 4: an empty line, closed input ("" is end of input) or Ctrl+C.
    export()
    code, screen = answer(config, typed)
    assert code == 0
    assert "No answer, so nothing was recorded." in screen
    assert not approvals_file(config).exists()
    assert len(items(answer(config, "\n")[1])) == 4
    build(config)
    assert {log(config)[key]["state"] for key in LISTED} == {"new"}


# Not a terminal


def test_review_and_withdraw_refuse_when_they_arent_in_a_terminal(config, export, capsys):
    # Must refuse 1: Claude's tools give a command neither a terminal to read nor to show.
    export()
    approvals_file(config).write_text(
        json.dumps(
            {"key": TAB, "decision": "approved", "at": "2026-10-08T12:30:00Z", "answer": "all"}
        )
        + "\n"
    )
    before = approvals_file(config).read_bytes()
    for step in ("review", "withdraw"):
        code, screen = answer(config, "all\n", step)
        assert code == 1 and screen == ""
        err = capsys.readouterr().err
        assert f"diffdata consent {step} only runs in a terminal you type in" in err
        assert not any(private in err for private in PRIVATE)
    assert approvals_file(config).read_bytes() == before


@pytest.mark.parametrize("step", ["review", "withdraw"])
@pytest.mark.parametrize("real", ["input", "output"])
def test_a_terminal_on_one_side_only_isnt_enough(config, export, monkeypatch, capsys, step, real):
    # Must refuse 1: input and output must both be a terminal. One alone can mean a program is
    # typing the answer, or that nobody can read the list.
    export()
    approvals.record(approvals_file(config), [(TAB, "approved")], "all", T0)
    before = approvals_file(config).read_bytes()
    monkeypatch.setattr(review, "is_terminal", lambda s: isinstance(s, Typed) == (real == "input"))
    code, screen = answer(config, "all\n", step)
    assert code == 1 and screen == ""
    err = capsys.readouterr().err
    assert f"diffdata consent {step} only runs in a terminal you type in" in err
    assert approvals_file(config).read_bytes() == before


def test_the_null_device_isnt_a_terminal():
    # On Windows, isatty() is true for NUL, where Claude Code's tools point a command's input.
    with open(os.devnull) as null:
        assert not review.is_terminal(null)
    assert not review.is_terminal(io.StringIO("all\n"))


def test_the_command_refuses_without_a_terminal(config, export, no_real_config, capsys):
    export()
    no_real_config.parent.mkdir(parents=True, exist_ok=True)
    data = config.data_dir.as_posix()
    no_real_config.write_text(f'[local]\ndata_dir = "{data}"\n[sources]\nslack_channels = []\n')
    assert main(["consent", "review"]) == 1
    assert "only runs in a terminal you type in" in capsys.readouterr().err
    assert not (no_real_config.parent / "approvals.jsonl").exists()


def test_outside_a_terminal_a_config_error_shows_nothing_of_the_config(no_real_config, capsys):
    # Must refuse 14: config.toml's errors can quote its text and paths, so the terminal
    # check comes first.
    no_real_config.parent.mkdir(parents=True, exist_ok=True)
    no_real_config.write_text("[FAKE-PRIVATE-DOC]\n[FAKE-PRIVATE-DOC]\n")
    for step in ("review", "withdraw"):
        assert main(["consent", step]) == 1
        err = capsys.readouterr().err
        assert "only runs in a terminal you type in" in err
        assert "FAKE-PRIVATE-DOC" not in err and str(no_real_config.parent) not in err


# Changes while the list is shown


def test_a_build_while_the_list_is_shown_records_nothing(config, export, terminal, capsys):
    # Must refuse 3: the build changes what's listed, so the letters may mean something else.
    export()
    listed_now = replace(config, slack_canvases=(CANVAS, "F00000014"))
    code, _ = answer(config, "all\n", meanwhile=lambda: build(listed_now))
    assert code == 1
    assert "Something changed while the list was shown" in capsys.readouterr().err
    assert not approvals_file(config).exists()


def test_another_review_while_the_list_is_shown_records_nothing(config, export, terminal, capsys):
    export()

    def another_review():
        approvals.record(approvals_file(config), [(DRIVE, "skipped")], "none", T0)

    code, _ = answer(config, "all\n", meanwhile=another_review)
    assert code == 1
    assert "Something changed while the list was shown" in capsys.readouterr().err
    assert decisions(config) == {DRIVE: "skipped"}


def test_a_withdrawal_while_the_withdraw_list_is_shown_records_nothing(
    config, export, terminal, capsys
):
    export()
    answer(config, "all\n")

    def another_withdrawal():
        approvals.record(approvals_file(config), [(TAB, "withdrawn")], "f", T0)

    code, _ = answer(config, "all\n", "withdraw", meanwhile=another_withdrawal)
    assert code == 1
    assert "Something changed while the list was shown" in capsys.readouterr().err
    assert list(decisions(config).values()).count("withdrawn") == 1


@pytest.mark.parametrize("step", ["review", "withdraw"])
def test_a_new_title_on_the_same_items_while_the_list_is_shown_records_nothing(
    config, export, terminal, capsys, step
):
    # Must refuse 3: the items are the same, but the person read something else.
    export()
    if step == "withdraw":
        answer(config, "all\n")
    before = decisions(config)
    path = config.data_dir / "references" / "references.jsonl"

    def retitle():
        text = path.read_text(encoding="utf-8")
        assert "Team notes" in text
        path.write_text(text.replace("Team notes", "Renamed notes"), encoding="utf-8")

    code, _ = answer(config, "all\n", step, meanwhile=retitle)
    assert code == 1
    assert "Something changed while the list was shown" in capsys.readouterr().err
    assert decisions(config) == before


def test_an_item_leaving_the_list_while_it_is_shown_records_nothing(
    config, export, terminal, capsys
):
    # Must refuse 3: a saved read takes an item off the list, with the log, the approvals and
    # config.toml all as they were, so the letters may now mean something else.
    export()
    canvas = TAB.removeprefix("slack-file:")
    raw = config.data_dir / "documents" / "slack-canvas" / canvas / "raw" / "FAKE-RUN"

    def a_read_is_saved():
        raw.mkdir(parents=True)
        (raw / "read.json").write_text("{}")

    code, _ = answer(config, "all\n", meanwhile=a_read_is_saved)
    assert code == 1
    assert "Something changed while the list was shown" in capsys.readouterr().err
    assert not approvals_file(config).exists()


@pytest.mark.parametrize("step", ["review", "withdraw"])
def test_a_config_change_while_the_list_is_shown_records_nothing(
    config, export, terminal, capsys, step
):
    # Must refuse 3: a canvas listed or unlisted changes the list, and the run keeps the
    # settings it loaded at the start, so only the file on disk can show the change.
    export()
    if step == "withdraw":
        answer(config, "all\n")
    before = decisions(config)

    def edit_the_config():
        config.path.write_text("# synthetic: edited while the list is shown\n")

    code, _ = answer(config, "all\n", step, meanwhile=edit_the_config)
    assert code == 1
    assert "Something changed while the list was shown" in capsys.readouterr().err
    assert decisions(config) == before


@pytest.mark.parametrize("step", ["review", "withdraw"])
def test_an_answer_recorded_just_before_this_one_is_never_undone(
    config, export, terminal, monkeypatch, capsys, step
):
    # Must refuse 3, from Codex's review: another answer recorded after the list's last check
    # but before this write would be lost when this one writes its copy. So the last check
    # comes after taking hold of the file. Here the other answer lands just before that.
    export()
    if step == "withdraw":
        answer(config, "all\n")
    hold = approvals.locked

    def another_answer_first(path):
        approvals.record(path, [(TAB, "withdrawn")], "f", T0)
        return hold(path)

    monkeypatch.setattr(approvals, "locked", another_answer_first)
    assert answer(config, "all\n", step)[0] == 1
    assert "Something changed while the list was shown" in capsys.readouterr().err
    assert decisions(config)[TAB] == "withdrawn"


def test_an_answer_isnt_recorded_while_another_is_being_recorded(config, export, terminal, capsys):
    export()
    lock = approvals_file(config).with_name("approvals.jsonl.lock")
    lock.write_text("")
    assert answer(config, "all\n")[0] == 1
    assert "Another review or withdraw is recording its answer right now" in capsys.readouterr().err
    assert not approvals_file(config).exists()
    assert lock.exists()  # someone else's: left alone
    lock.unlink()
    assert answer(config, "all\n")[0] == 0
    assert not lock.exists()  # this one's own: removed once recorded


# What the export reads


def test_an_approved_canvas_is_in_the_next_run_and_read_as_never_read(config, export, terminal):
    export()
    answer(config, "all\n")
    report = begin(config, [f"example-channel={CHANNEL}"], now=LATER)
    assert "Export run 20261009T120000Z is open for 1 channel(s) and 3 canvas(es)." in report
    assert "2 of the canvases were approved at review" in report
    assert open_run(config.data_dir).canvases == [CANVAS, "F00000013", "F00000014"]
    due = canvases_due(config, now=LATER + timedelta(minutes=1))
    assert due.startswith("3 of 3 listed or approved canvas(es) to read.")
    # The two approved canvases. The listed one was read before, but this run has no search.
    assert "2 never read, 1 not in this run's files search." in due
    assert due.endswith(f"Canvases to read: {CANVAS}, F00000013, F00000014")


@pytest.mark.parametrize("decision", ["skipped", "withdrawn", None])
def test_a_canvas_neither_listed_nor_approved_is_stopped_and_not_saved(
    config, export, slack_hook, decision
):
    # Must refuse 5: skipped, withdrawn, or new with no decision yet.
    export()
    if decision:
        approvals.record(approvals_file(config), [(TEAM_NOTES, "approved")], "all", T0)
        approvals.record(approvals_file(config), [(TEAM_NOTES, decision)], "x", T0)
    begin(config, [f"example-channel={CHANNEL}"], now=LATER)
    assert open_run(config.data_dir).canvases == [CANVAS]
    read = slack_hook("slack_read_canvas", {"canvas_id": "F00000013"}, None)
    assert check(config, read, now=LATER) == 2
    text = json.dumps({"canvas_id": "F00000013", "markdown_content": "# Team notes\n"})
    result = slack_hook(
        "slack_read_canvas", {"canvas_id": "F00000013"}, [{"type": "text", "text": text}]
    )
    assert save(config, result, now=LATER) == 2
    assert not (config.data_dir / "documents" / "slack-canvas" / "F00000013").exists()


def test_a_history_only_canvas_isnt_read(config, export, slack_hook):
    export()
    elsewhere = replace(config, slack_channels=("other-channel",), slack_canvases=())
    begin(replace(elsewhere, slack_channels=("example-channel",)), [f"example-channel={CHANNEL}"])
    read = slack_hook("slack_read_canvas", {"canvas_id": "F00000013"}, None)
    assert check(config, read) == 2


# Every Slack read the connector offered on 2026-10-09 that the export never makes.
UNUSED_READS = [
    "slack_get_reactions",
    "slack_list_channel_members",
    "slack_list_user_channels",
    "slack_read_file",
    "slack_read_list",
    "slack_read_user_profile",
    "slack_search_emojis",
    "slack_search_public",
    "slack_search_users",
    "slack_some_tool_added_later",
]


@pytest.mark.parametrize("tool", UNUSED_READS)
def test_a_slack_read_the_export_doesnt_use_is_stopped(config, export, slack_hook, capsys, tool):
    # Must refuse 6: even with a run open, and even for a file the run's channel holds.
    export()
    begin(config, [f"example-channel={CHANNEL}"], now=LATER)
    payload = slack_hook(tool, {"file_id": "F00000011", "channel_id": CHANNEL}, None)
    assert check(config, payload, now=LATER) == 2
    assert f"/slack-export never uses {tool}, so it was stopped before it ran." in (
        capsys.readouterr().err
    )


def test_finding_a_channels_id_goes_ahead_before_the_run_opens(config, slack_hook):
    payload = slack_hook("slack_search_channels", {"keywords": "example-channel"}, None)
    assert open_run(config.data_dir) is None
    assert check(config, payload) == 0


# What's never asked about again


def test_a_skipped_item_isnt_asked_about_again_even_when_linked_again(
    config, export, terminal, tmp_path
):
    # Must refuse 8.
    export()
    answer(config, "all but a\n")
    again = (
        SHEET_LINK + " and the plan again: <https://docs.google.com/document/d/FAKE-DOC-0010/edit>"
    )
    export(LATER, edited(tmp_path, "references_channel.txt", SHEET_LINK, again))
    assert len(log(config)[DOC]["places"]) == 4  # one more place than before
    assert log(config)[DOC]["state"] == "declined"
    assert answer(config, "\n")[1] == "Nothing is waiting for review.\n"


def test_a_source_only_from_places_no_longer_opted_in_isnt_listed(config, export, terminal):
    # Must refuse 9: the channel left config.toml, and so did the canvas linking the doc.
    export()
    elsewhere = replace(config, slack_channels=("other-channel",), slack_canvases=())
    assert answer(config, "\n", settings=elsewhere)[1] == "Nothing is waiting for review.\n"


def test_a_canvas_no_longer_approved_stops_counting_as_a_place(config, export, terminal):
    # The doc is linked from the channel and from the canvas: with the channel gone and the
    # canvas approved instead of listed, the canvas's link still counts; withdrawn, it doesn't.
    export()
    approvals.record(approvals_file(config), [(f"slack-file:{CANVAS}", "approved")], "all", T0)
    elsewhere = replace(config, slack_channels=("other-channel",), slack_canvases=())
    _, screen = answer(config, "\n", settings=elsewhere)
    assert [line[:16] for line in items(screen)] == ["a) Google Doc · "]
    approvals.record(approvals_file(config), [(f"slack-file:{CANVAS}", "withdrawn")], "a", T0)
    assert answer(config, "\n", settings=elsewhere)[1] == "Nothing is waiting for review.\n"


def test_a_source_with_no_link_left_in_any_latest_read_isnt_listed(
    config, export, terminal, tmp_path
):
    # Must refuse 10: no link, then link, then no link.
    without = edited(tmp_path, "references_channel.txt", DRIVE_LINK, "the recording")
    export(T0, without)
    export(T0 + timedelta(days=1))
    export(T0 + timedelta(days=2), without)
    _, screen = answer(config, "\n")
    assert len(items(screen)) == 3
    assert "FAKE-FILE" not in screen


# Withdraw


def test_a_withdrawn_canvas_isnt_read_from_the_next_run_or_asked_about_again(
    config, export, terminal, slack_hook
):
    # Must refuse 11. Approved, sorted by key: a) and b) the Google files, c) and d) canvases.
    export()
    answer(config, "all\n")
    code, screen = answer(config, "c\n", "withdraw")
    assert code == 0
    assert "collected stays in your data folder for now" in screen
    assert "Withdrawn: 1. diffdata stops reading them from the next /slack-export," in screen
    assert decisions(config)[TEAM_NOTES] == "withdrawn"
    begin(config, [f"example-channel={CHANNEL}"], now=LATER)
    assert open_run(config.data_dir).canvases == [CANVAS, "F00000014"]
    read = slack_hook("slack_read_canvas", {"canvas_id": "F00000013"}, None)
    assert check(config, read, now=LATER) == 2
    build(config)
    assert log(config)[TEAM_NOTES]["state"] == "withdrawn"
    assert answer(config, "\n")[1] == "Nothing is waiting for review.\n"
    assert len(items(answer(config, "\n", "withdraw")[1])) == 3


def test_withdrawing_a_canvas_also_listed_in_config_says_to_remove_it_there(
    config, export, terminal
):
    export()
    answer(config, "all\n")
    listed_too = replace(config, slack_canvases=(CANVAS, "F00000014"))
    code, screen = answer(config, "d\n", "withdraw", settings=listed_too)
    assert code == 0
    assert "d) Slack canvas · ID F00000014" in screen and "· also listed in config.toml" in screen
    assert decisions(config)[TAB] == "withdrawn"  # still recorded
    assert "Also listed in slack_canvases in config.toml: d." in screen
    begin(listed_too, [f"example-channel={CHANNEL}"], now=LATER)
    assert "F00000014" in open_run(config.data_dir).canvases  # config.toml is its own opt-in


def test_withdrawing_a_google_doc_also_listed_in_config_says_to_remove_it_there(
    config, export, terminal
):
    # A listed doc is fetched whatever the approvals say, so withdraw must say so (#97).
    export()
    _, recorded = answer(config, "all\n")
    assert "pick them at sign-in" in recorded
    assert "then run: uv run diffdata collect google-docs" in recorded
    assert "wait" not in recorded
    listed_too = replace(config, google_docs=(DOC.removeprefix("google:"),))
    code, screen = answer(config, "a\n", "withdraw", settings=listed_too)
    assert code == 0
    assert items(screen)[0].startswith("a) Google Doc")
    assert items(screen)[0].endswith("· also listed in config.toml")
    assert not any("also listed" in line for line in items(screen)[1:])
    assert "a Google Doc from google_docs" in screen
    assert decisions(config)[DOC] == "withdrawn"  # still recorded
    assert "stops fetching them from the next collect google-docs" in screen
    assert "Also listed in google_docs in config.toml: a." in screen
    assert "Also listed in slack_canvases" not in screen


@pytest.mark.parametrize("typed", ["all", "b, d", "none"])
def test_withdraw_takes_all_letters_or_none(config, export, terminal, typed):
    export()
    answer(config, "all\n")
    code, _ = answer(config, typed + "\n", "withdraw")
    assert code == 0
    withdrawn = {key for key, decision in decisions(config).items() if decision == "withdrawn"}
    keys = sorted(LISTED)
    assert withdrawn == {"all": set(keys), "b, d": {keys[1], keys[3]}, "none": set()}[typed]


@pytest.mark.parametrize("typed", ["yes", "all but a", "z", "\n"])
def test_withdraw_records_nothing_for_an_answer_it_doesnt_take(config, export, terminal, typed):
    export()
    answer(config, "all\n")
    before = approvals_file(config).read_bytes()
    code, screen = answer(config, typed + "\n", "withdraw")
    if typed == "\n":
        assert code == 0 and "No answer, so nothing was recorded." in screen
    else:
        assert code == 1 and "That isn't an answer withdraw takes" in screen
    assert approvals_file(config).read_bytes() == before


def test_withdraw_with_nothing_approved_says_how_to_unlist_a_canvas(config, export, terminal):
    export()
    _, screen = answer(config, "\n", "withdraw")
    assert "Nothing was approved at review" in screen
    assert "a canvas from slack_canvases, a Google Doc from google_docs" in screen


# Where the approvals file goes


def moved(config, tmp_path, folder: Path) -> Config:
    """The same settings, with config.toml in `folder`."""
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "config.toml").write_text(config.path.read_text())
    return replace(config, path=folder / "config.toml")


@pytest.mark.parametrize("step", ["review", "withdraw"])
def test_the_approvals_file_is_never_written_in_a_git_repo(
    config, export, terminal, tmp_path, capsys, step
):
    # Must refuse 12.
    export()
    (tmp_path / "repo" / ".git").mkdir(parents=True)
    in_repo = moved(config, tmp_path, tmp_path / "repo" / "settings")
    code, screen = answer(config, "all\n", step, settings=in_repo)
    assert code == 1 and screen == ""
    err = capsys.readouterr().err
    assert "inside a git repository or a folder a sync app looks after" in err
    assert "Move config.toml to the .diffdata folder in your home folder" in err
    assert not (tmp_path / "repo" / "settings" / "approvals.jsonl").exists()


def test_the_approvals_file_is_never_written_in_a_synced_folder(config, export, terminal, tmp_path):
    export()
    synced = moved(config, tmp_path, tmp_path / "OneDrive - Example" / ".diffdata")
    assert answer(config, "all\n", settings=synced)[0] == 1
    assert not (tmp_path / "OneDrive - Example" / ".diffdata" / "approvals.jsonl").exists()


def test_the_approvals_file_is_checked_after_following_a_shortcut(
    config, export, terminal, tmp_path
):
    export()
    (tmp_path / "repo" / ".git").mkdir(parents=True)
    (tmp_path / "repo" / "settings").mkdir()
    shortcut = tmp_path / "home" / "linked"
    try:
        shortcut.symlink_to(tmp_path / "repo" / "settings", target_is_directory=True)
    except OSError:
        pytest.skip("this system doesn't let tests make symlinks")
    linked = moved(config, tmp_path, shortcut)
    assert answer(config, "all\n", settings=linked)[0] == 1
    assert not (tmp_path / "repo" / "settings" / "approvals.jsonl").exists()


def test_the_approvals_file_is_refused_when_a_shortcut_in_a_repo_leads_out_of_it(
    config, export, terminal, tmp_path
):
    # The same check the other way round: the file would land outside, but a tool working in
    # the repo can reach it through the shortcut.
    export()
    (tmp_path / "repo" / ".git").mkdir(parents=True)
    (tmp_path / "outside").mkdir()
    shortcut = tmp_path / "repo" / "linked"
    try:
        shortcut.symlink_to(tmp_path / "outside", target_is_directory=True)
    except OSError:
        pytest.skip("this system doesn't let tests make symlinks")
    linked = moved(config, tmp_path, shortcut)
    assert answer(config, "all\n", settings=linked)[0] == 1
    assert not (tmp_path / "outside" / "approvals.jsonl").exists()


# An approvals file diffdata can't read


DAMAGE = [
    "not JSON",
    json.dumps({"key": TAB, "decision": "maybe", "at": "2026-10-08T12:30:00Z", "answer": "all"}),
    json.dumps({"key": "url:https://example.org/", "decision": "approved", "at": "", "answer": ""}),
    json.dumps({"key": TAB, "decision": ["approved"], "at": "", "answer": ""}),
]


@pytest.mark.parametrize("damage", DAMAGE)
def test_an_approvals_file_diffdata_cant_read_is_never_written(
    config, export, terminal, capsys, damage
):
    # Must refuse 13: review and withdraw refuse, so no earlier skip or withdrawal is lost.
    export()
    answer(config, "all but c\n")
    with approvals_file(config).open("a") as f:
        f.write(damage + "\n")
    before = approvals_file(config).read_bytes()
    for step in ("review", "withdraw"):
        assert answer(config, "all\n", step) == (1, "")
        err = capsys.readouterr().err
        assert "Couldn't read the approvals file next to config.toml" in err
        assert not any(private in err for private in PRIVATE)
    assert approvals_file(config).read_bytes() == before


def test_with_an_unreadable_approvals_file_the_export_reads_config_canvases_only(
    config, export, terminal
):
    export()
    answer(config, "all\n")
    with approvals_file(config).open("a") as f:
        f.write("not JSON\n")
    report = begin(config, [f"example-channel={CHANNEL}"], now=LATER)
    assert open_run(config.data_dir).canvases == [CANVAS]
    assert "this run reads only the canvases config.toml lists" in report
    built = build(config)
    assert "Couldn't read the approvals file next to config.toml" in built
    assert "waiting for review" not in built


def damage_the_reference_log(config):
    path = config.data_dir / "references" / "references.jsonl"
    assert path.exists()
    path.write_text("not JSON\n", encoding="utf-8")


def test_review_refuses_a_reference_log_diffdata_cant_read(config, export, terminal, capsys):
    # "Nothing is waiting" would hide what's new, so it refuses instead.
    export()
    damage_the_reference_log(config)
    code, screen = answer(config, "all\n")
    assert code == 1 and screen == ""
    err = capsys.readouterr().err
    assert "Couldn't read the reference log" in err
    assert not any(private in err for private in PRIVATE)
    assert not approvals_file(config).exists()


def test_withdraw_works_when_diffdata_cant_read_the_reference_log(config, export, terminal):
    # CON-3: a damaged log must not stop someone withdrawing, which only ever collects less.
    # The log only describes the items, so they show by ID.
    export()
    answer(config, "all\n")
    damage_the_reference_log(config)
    code, screen = answer(config, "all\n", "withdraw")
    assert code == 0
    assert "Withdrawn: 4." in screen
    assert len(items(screen)) == 4
    assert TAB.removeprefix("slack-file:") in screen
    assert set(decisions(config).values()) == {"withdrawn"}


def test_the_latest_decision_wins(tmp_path):
    path = tmp_path / "approvals.jsonl"
    for decision in ("approved", "withdrawn", "approved"):
        approvals.record(path, [(TAB, decision)], "all", T0)
    assert approvals.read_decisions(path) == {TAB: "approved"}
    approvals.record(path, [(TAB, "withdrawn")], "f", T0)
    assert approvals.read_decisions(path) == {TAB: "withdrawn"}


# What reaches Claude, and what the screen shows


def test_the_build_says_how_many_are_waiting_with_counts_only(config, export, terminal):
    # Must refuse 14.
    report = export()
    assert "4 canvas(es) or Google file(s) are waiting for review." in report
    assert "uv run diffdata consent review" in report
    answer(config, "all but b\n")
    report = build(config)
    assert "waiting for review" not in report
    states = {key: entry["state"] for key, entry in log(config).items() if key in LISTED}
    assert states == {key: "declined" if key == DRIVE else "approved" for key in LISTED}
    for private in PRIVATE:
        assert private not in report


def test_a_crafted_title_cant_pose_as_another_item(config, export, terminal):
    # Must refuse 15: line breaks, an escape sequence and a right-to-left mark in a title.
    export()
    path = config.data_dir / "references" / "references.jsonl"
    entries = list(log(config).values())
    for entry in entries:
        if entry["key"] == TEAM_NOTES:
            entry["title"] = (
                "Team notes\r\nb) Google Doc · https://docs.google.com/document/d/FAKE-OTHER-0001"
                "\x1b[2J\u202e\u2028"
            )
    path.write_text("".join(json.dumps(e) + "\n" for e in entries), encoding="utf-8")
    _, screen = answer(config, "\n")
    lines = items(screen)
    assert [line[:2] for line in lines] == ["a)", "b)", "c)", "d)"]
    assert lines[2].startswith(
        'c) Slack canvas · ID F00000013, with no link in the saved data · "Team notes b) '
    )
    assert "FAKE-OTHER-0001" not in "".join(lines[:2] + lines[3:])
    assert "\x1b" not in screen and "\u202e" not in screen and "\u2028" not in screen


def test_a_long_title_is_cut_short_so_it_cant_wrap_onto_a_line_of_its_own(config, export, terminal):
    # From the review: a title long enough to wrap could put "b) ..." at the start of a
    # line on screen. The link is never cut, so the real link always shows.
    export()
    path = config.data_dir / "references" / "references.jsonl"
    entries = list(log(config).values())
    for entry in entries:
        if entry["key"] == DOC:
            entry["title"] = (
                "x" * 200 + " b) Google Doc \u00b7 https://docs.google.com/FAKE-OTHER-0002"
            )
    path.write_text("".join(json.dumps(e) + "\n" for e in entries), encoding="utf-8")
    first = items(answer(config, "\n")[1])[0]
    assert f'"{"x" * 79}\u2026"' in first
    assert "FAKE-OTHER-0002" not in first
    assert "https://docs.google.com/document/d/FAKE-DOC-0010/edit#heading=h.fake01" in first


def shown_width(line: str) -> int:
    """How many columns a terminal draws a line in: two for a wide character."""
    return sum(2 if unicodedata.east_asian_width(ch) in "WF" else 1 for ch in line)


# Before the fake item: plain letters (Codex's second review), and characters a terminal
# draws two columns wide (the final /review-pr), Chinese ones and an emoji.
PADDING = ["x" * 12] + ["\u8868" * count for count in (1, 3, 6, 10, 20, 40)] + ["\U0001f600" * 5]


@pytest.mark.parametrize("width", [60, 80, 120])
@pytest.mark.parametrize("padding", PADDING)
def test_a_title_that_wraps_at_the_windows_edge_cant_start_a_line_like_an_item(
    config, export, terminal, monkeypatch, width, padding
):
    # Must refuse 15: a title under the length limit could still reach the window's edge, so
    # that the terminal starts the next line with "b) ...". The screen wraps each item itself,
    # and indents every line after an item's first, and every line fits the window.
    monkeypatch.setattr(review, "screen_width", lambda stdout: width)
    export()
    path = config.data_dir / "references" / "references.jsonl"
    entries = list(log(config).values())
    fake = "b) Google Doc \u00b7 https://docs.google.com/document/d/FAKE-OTHER-0001"
    for entry in entries:
        if entry["key"] == DOC:
            entry["title"] = padding + " " + fake
    path.write_text("".join(json.dumps(e) + "\n" for e in entries), encoding="utf-8")
    screen = answer(config, "\n")[1]
    assert [line[:2] for line in items(screen)] == ["a)", "b)", "c)", "d)"]
    block = screen.split("\n")
    block = block[block.index(items(screen)[0]) :]
    block = block[: block.index("")]  # the items, down to the blank line after them
    assert all(re.match(r"[a-d]\) |    \S", line) for line in block)
    assert all(shown_width(line) < width for line in block)
    # The real link is all there, split only across indented lines.
    joined = "".join(line.removeprefix("    ") for line in block)
    assert "https://docs.google.com/document/d/FAKE-DOC-0010/edit#heading=h.fake01" in joined
