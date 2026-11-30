"""Scrubbed copies (SCR-2): people, Slack IDs and emails replaced, and the must-refuse list
from the plan on Issue #66, one test per item. Synthetic fixtures only."""

import hashlib
import json
import os
import random
import re
import shutil
import string
import sys
import time
import unicodedata
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from diffdata import cli
from diffdata.common.config import Config
from diffdata.discover.slack_export import build
from diffdata.scrub import run as scrub_run
from diffdata.scrub import secrets
from diffdata.scrub.people import People, Person, read_people, render
from diffdata.scrub.run import ScrubError, scrub
from diffdata.scrub.text import LATIN, MAYBE_SECRET, Flag, Scrubber

CHANNEL = "C00000001"
PARENT = "1790864040.000100"
CANVAS = "F00000003"
T0 = datetime(2026, 10, 6, 12, 0, tzinfo=UTC)
FIXTURES = Path(__file__).parent / "fixtures"
PEOPLE_READ = FIXTURES / "scrub" / "read_channel_people.txt"
DAY = "slack/export/C00000001/2026-10-0{}.md"
CANVAS_COPY = "documents/current/slack-canvas_F00000003.md"
# The invented values in the fixtures that no copy, manifest or printed line may show.
NAMES = ("Alex", "Example", "Sam", "Sample", "Riley", "Placeholder", "Casey", "Silentia")
NAMES += ("José", "Ejemplo", "Jamie", "Tester", "Fakename", "Jordan")
REAL = (*NAMES, "example.com", "U0000", "W0000", "C0000", "F0000", "Kickoff")


@pytest.fixture
def config(tmp_path):
    return Config(
        data_dir=tmp_path / "data",
        slack_channels=("example-channel",),
        slack_notices=(("example-channel", "none"), ("other-channel", "none")),
        slack_workspace_url="https://example.slack.com",
        slack_canvases=(CANVAS,),
    )


@pytest.fixture
def export(config, slack_run, slack_response):
    """One /slack-export run and its build: the channel, its thread and the canvas, then,
    unless told not to, a second channel read with the people these tests need."""

    def run(when=T0, people=True):
        canvas = (FIXTURES / "slack" / "read_canvas_v2.json").read_text(encoding="utf-8")
        thread = {"channel_id": CHANNEL, "message_ts": PARENT}
        reads = [
            ("slack_read_channel", {"channel_id": CHANNEL}, slack_response("read_channel.txt")),
            ("slack_read_thread", thread, slack_response("read_thread.txt")),
            ("slack_read_canvas", {"canvas_id": CANVAS}, [{"type": "text", "text": canvas}]),
        ]
        if people:
            read = slack_response(str(PEOPLE_READ))
            reads.append(("slack_read_channel", {"channel_id": CHANNEL}, read))
        slack_run(config, when, reads)
        build(config)

    return run


@pytest.fixture
def scrubbed(config, export):
    """One export, then one scrub. Returns the scrub's report."""
    export()
    return scrub(config)


def copies(config) -> dict[str, str]:
    folder = config.data_dir / "scrubbed"
    return {
        path.relative_to(folder).as_posix(): path.read_bytes().decode("utf-8")
        for path in sorted(folder.rglob("*"))
        if path.is_file()
    }


def originals(config) -> dict[str, bytes]:
    """Every file in the data folder outside the scrub's own folders, as bytes."""
    data = config.data_dir
    ours = {"scrubbed", "scrubbed-in-progress", "private"}
    return {
        path.relative_to(data).as_posix(): path.read_bytes()
        for path in sorted(data.rglob("*"))
        if path.is_file() and path.relative_to(data).parts[0] not in ours
    }


def people_file(config) -> Path:
    return config.data_dir / "private" / "people.toml"


def flags(config) -> str:
    return (config.data_dir / "private" / "flags.md").read_text(encoding="utf-8")


def placeholders(config) -> dict[str, str]:
    return {p.slack_ids[0]: p.placeholder for p in read_people(people_file(config)).people}


def has_word(name: str, text: str) -> bool:
    """Whether `name` is in `text` as a whole word, in any case."""
    return (
        re.search(rf"(?<![^\W\d_]){re.escape(name)}(?![^\W\d_])", text, re.IGNORECASE) is not None
    )


def write_config(path: Path, data: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        f"[local]\ndata_dir = '{data.as_posix()}'\n\n[sources]\n"
        'slack_channels = ["example-channel"]\n'
        'slack_workspace_url = "https://example.slack.com"\n'
        f'slack_canvases = ["{CANVAS}"]\n'
        'slack_notices = { "example-channel" = "none" }\n',
        encoding="utf-8",
    )


# What a copy holds


def test_each_opted_in_day_and_canvas_gets_a_copy_named_by_id_only(config, scrubbed):
    assert set(copies(config)) == {
        *(DAY.format(day) for day in "1235"),
        CANVAS_COPY,
        "manifest.json",
    }


def test_people_are_numbered_in_slack_id_order(config, scrubbed):
    assert placeholders(config) == {
        "U00000001": "[Person 1]",
        "U00000002": "[Person 2]",
        "U00000003": "[Person 3]",
        "U00000004": "[Person 4]",  # known only from a mention's label
        "U00000005": "[Person 5]",
        "U00000006": "[Person 6]",
        "U00000007": "[Person 7]",
        "U00000009": "[Person 8]",  # known only from a canvas mention
    }


def test_every_way_a_name_shows_up_becomes_the_same_placeholder(config, scrubbed):
    found = copies(config)
    first, notice, later = (found[DAY.format(day)] for day in "125")
    assert "**[Person 1]** · 14:14 UTC" in first  # an author
    assert "Added my comments, @[Person 1]." in first  # a mention with its label
    assert "One more thought on this, @[Person 2]." in first  # a mention without one
    assert "[Person 1] made updates to a canvas tab" in notice  # in plain text
    assert "Owner: @[Person 1]." in found[CANVAS_COPY]  # in a canvas
    assert "Thanks [Person 3]!" in later  # a first name on its own, in lowercase
    assert "Looping in @[Person 4]," in later  # someone who never posts
    assert "Ask @[Person 8] about the timing" in found[CANVAS_COPY]
    # An accented name, typed two ways: composed in the author's name, decomposed in text.
    assert unicodedata.normalize("NFD", "José") in PEOPLE_READ.read_text(encoding="utf-8")
    assert "**[Person 6]** · 12:10 UTC" in later and "notes from [Person 6] are" in later


def test_emails_and_slack_ids_are_replaced(config, scrubbed):
    found = copies(config)
    assert "the interview guide go to [email]." in found[DAY.format(1)]
    assert "My old account was [name?]." in found[DAY.format(5)]  # an ID nobody has
    assert "/files/[Person 1]/F00000009/diagram.png" in found[CANVAS_COPY]


def test_channel_file_and_team_ids_are_kept(config, scrubbed):
    found = copies(config)
    assert "channel_id: C00000001" in found[DAY.format(1)]
    assert "/docs/T00000001/F00000002" in found[CANVAS_COPY]
    assert "Files: call-notes.txt (F00000003, text/plain)" in found[DAY.format(1)]


def test_a_name_inside_a_link_is_replaced_until_its_word_is_in_not_names(config, scrubbed):
    # "Example" is Alex's last name and the workspace's, so links hold it.
    link = "[link](https://example.slack.com/archives/C00000001/p1790864040000100)"
    assert "[link](https://[Person 1].slack.com/archives/" in copies(config)[DAY.format(1)]
    text = people_file(config).read_text(encoding="utf-8")
    people_file(config).write_text(
        text.replace("not_names = []", 'not_names = ["example"]'), encoding="utf-8"
    )
    scrub(config)
    found = copies(config)
    assert link in found[DAY.format(1)]
    assert "https://example.slack.com/docs/T00000001/F00000002" in found[CANVAS_COPY]
    assert "# #example-channel, 2026-10-01" in found[DAY.format(1)]
    assert "**[Person 1]** · 14:14 UTC" in found[DAY.format(1)]  # the full name is still found


def test_an_initial_is_not_a_name_on_its_own(config, scrubbed):
    later = copies(config)[DAY.format(5)]
    assert "**[Person 7]** · 12:20 UTC" in later and "Q&A notes" in later


def test_an_outsider_who_shares_a_first_name_gets_that_members_placeholder(config, scrubbed):
    # A known limit, written down in the plan. The name is hidden either way.
    assert "[Person 2] from the other lab says hi." in copies(config)[DAY.format(5)]


def test_slacks_own_mentions_stay(config, scrubbed):
    assert "Monday. @here" in copies(config)[DAY.format(3)]


def test_numbers_stay_the_same_after_new_people_appear(config, export):
    export(people=False)
    scrub(config)
    before = placeholders(config)
    assert before == {
        "U00000001": "[Person 1]",
        "U00000002": "[Person 2]",
        "U00000003": "[Person 3]",
        "U00000009": "[Person 4]",
    }
    export(when=T0 + timedelta(days=1))
    report = scrub(config)
    assert placeholders(config) == before | {
        "U00000004": "[Person 5]",
        "U00000005": "[Person 6]",
        "U00000006": "[Person 7]",
        "U00000007": "[Person 8]",
    }
    assert "The people list has 8 people, 4 of them new." in report


def test_a_nickname_added_by_hand_is_found(config, scrubbed):
    people = read_people(people_file(config))
    people.people[1].nicknames.append("Sammy")  # [Person 2]
    people_file(config).write_text(render(people), encoding="utf-8")
    day = config.data_dir / "slack" / "export" / "example-channel" / "2026-10-03.md"
    day.write_bytes(day.read_bytes() + b"Sammy agrees.\n")
    scrub(config)
    assert "[Person 2] agrees." in copies(config)[DAY.format(3)]
    assert "Sammy" in people_file(config).read_text(encoding="utf-8")  # the list keeps it


def test_a_second_run_writes_the_same_files_byte_for_byte(config, scrubbed):
    before = copies(config), people_file(config).read_bytes(), flags(config)
    scrub(config)
    assert (copies(config), people_file(config).read_bytes(), flags(config)) == before


def test_a_google_doc_that_isnt_opted_in_is_skipped(config, export):
    export()
    current = config.data_dir / "documents" / "current"
    other = current / "google-doc_kickoff-notes_FAKEDOC000000000000000001.md"
    other.write_text("By Alex Example\n", encoding="utf-8")
    report = scrub(config)
    assert not any("google" in path for path in copies(config))
    assert (
        "1 clean copy(ies) skipped: canvases or docs not listed in config.toml or approved "
        "at review now, or from a source the scrub doesn't know." in report
    )
    assert "1 clean copy(ies) skipped:" in report.short  # #172, must-refuse 1


def test_the_manifest_lists_each_copy_and_says_its_not_approved(config, scrubbed):
    found = copies(config)
    manifest = json.loads(found["manifest.json"])
    assert manifest["approved_for_release"] is False
    assert "Not approved for release" in manifest["note"]
    assert [copy["path"] for copy in manifest["copies"]] == [
        *(DAY.format(day) for day in "1235"),
        CANVAS_COPY,
    ]
    later = manifest["copies"][3]
    assert (later["source"], later["id"], later["flags"]) == ("slack", "C00000001/2026-10-05", 3)
    assert later["sha256"] == hashlib.sha256(found[DAY.format(5)].encode("utf-8")).hexdigest()
    assert "last check" in later["checks"]
    assert manifest["held_back"] == []


def test_the_report_gives_counts_only(scrubbed):
    assert scrubbed.splitlines() == [
        "5 scrubbed copy(ies): 4 Slack day file(s) and 1 canvas(es), with 3 flag(s) for review.",
        "What was flagged is in private/flags.md in your data folder.",
        "The people list has 8 people, 8 of them new.",
        "These copies are not approved for release: names of people who aren't in the people "
        "list, and links that open the original, aren't checked yet. Read your copies before "
        "you push.",
    ]


MISSES = (
    "The scrub can miss names of people who aren't in the people list, and links that open "
    "the original."
)


def test_must_refuse_172_2_the_exports_scrub_text_keeps_the_flags_and_warnings(scrubbed):
    assert scrubbed.short.splitlines() == [
        "5 copies, 3 flags. These copies are not approved for release.",
        MISSES,
    ]


def test_the_exports_scrub_text_says_one_copy_one_flag(config, export, monkeypatch):
    export()
    flag = Flag(MAYBE_SECRET, "x", ())
    monkeypatch.setattr(scrub_run, "make_copy", lambda *a: ("Made up.", None, [flag], 0))
    report = scrub(replace(config, slack_channels=()))
    assert report.short.startswith("1 copy, 1 flag. ")


# The people list and the text steps on their own


def test_the_people_list_reads_back_as_it_was_written(tmp_path):
    people = People(
        [
            Person("[Person 1]", ["U00000001"], ['Al "the" Ex\\ample', "Zoë Example"]),
            Person("[Person 2]", [], [], ["Tab\tand\x7fDEL"]),
        ],
        ["Will"],
    )
    path = tmp_path / "people.toml"
    path.write_text(render(people), encoding="utf-8")
    assert read_people(path) == people


def test_a_name_is_matched_whole_and_never_inside_a_placeholder():
    people = People(
        [
            Person("[Person 1]", ["U00000001"], ["Alex Example"]),
            Person("[Person 2]", [], [], ["Person", "Name"]),  # nicknames that are in placeholders
        ]
    )
    text, _ = Scrubber(people).scrub("U00000001 met Person. Alexander isn't Alex's: alex_2.")
    assert text == "[Person 1] met [Person 2]. Alexander isn't [Person 1]'s: [Person 1]_2."


def test_a_name_is_found_however_its_written():
    people = People(
        [
            Person("[Person 1]", ["U00000001"], ["Kim O'Example", "riley.fake"]),
            Person("[Person 2]", ["U00000002"], ["Anne-Marie Sample", "José Ejemplo"]),
        ]
    )
    scrubber = Scrubber(people)
    written = "O’Example and Riley met Anne, then Marie, then Jose and jose ejemplo."
    text, flags = scrubber.scrub(written)
    assert text == (
        "[Person 1] and [Person 1] met [Person 2], then [Person 2], then [Person 2] and [Person 2]."
    )
    assert flags == [] and scrubber.leftovers(written) == ["a name"]


@pytest.mark.parametrize(
    "written, scrubbed, flagged",
    [
        ("Ask @alex.newperson.", "Ask @[name?].", ["alex.newperson"]),  # holds a known name
        ("Ask @_newperson.", "Ask @[name?].", ["_newperson"]),
        ("cc:@newperson", "cc:@[name?]", ["newperson"]),
        ("Thanks @Alex Example, today", "Thanks @[Person 1], today", []),
        ("Thanks @alex.", "Thanks @[Person 1].", []),
        # Only starts with a known name, so it isn't given to anyone.
        ("Ask @Alex Newperson.", "Ask @[name?].", ["Alex Newperson"]),
        ("Ask @Will Newperson.", "Ask @[name?].", ["Will Newperson"]),  # Will is in not_names
        ("Ask @Will.", "Ask @Will.", []),
        ("See @Alex Example's doc", "See @[Person 1]'s doc", []),  # in the possessive
        ("See @alex’s doc", "See @[Person 1]’s doc", []),
        ("See @Jordan's doc", "See @[name?]'s doc", ["Jordan"]),
        ("Ask @Alex Šample.", "Ask @[name?].", ["Alex Šample"]),  # a capital beyond A to Z
        ("Ask @alex please", "Ask @[Person 1] please", []),
        ("@here Meeting moved, @Channel", "@here Meeting moved, @Channel", []),
    ],
)
def test_a_mention_is_read_whole(written, scrubbed, flagged):
    people = People([Person("[Person 1]", [], ["Alex Example"])], ["Will"])
    text, flags = Scrubber(people).scrub(written)
    assert text == scrubbed and [flag.text for flag in flags] == flagged


@pytest.mark.parametrize(
    "email", ["contact@[192.0.2.1]", "new.person'alias@example.com", '"new person"@example.com']
)
def test_every_shape_of_email_is_replaced_and_checked(email):
    scrubber = Scrubber(People())
    assert scrubber.scrub(f"Write to {email}, please.") == ("Write to [email], please.", [])
    assert scrubber.leftovers(f"Write to {email}, please.") == ["an email"]


@pytest.mark.parametrize("at", ["@", "%40"])  # a link can spell the @ as %40
def test_an_email_in_a_link_takes_only_itself(at):
    scrubber = Scrubber(People())
    link = f"https://example.org/join?user=new.person{at}example.com&x=1"
    assert scrubber.scrub(link)[0] == "https://example.org/join?user=[email]&x=1"
    assert scrubber.leftovers(link) == ["an email"]


def test_a_mention_hidden_in_a_link_isnt_taken_for_an_email():
    scrubber = Scrubber(People())
    text, _ = scrubber.scrub("https://blog.example.com/@newperson/post")
    assert text == "https://blog.example.com/@[name?]/post" and scrubber.leftovers(text) == []


@pytest.mark.parametrize(
    "name, written",
    [
        ("Kim Weiß", "WEISS replied."),  # one letter folds to two
        ("Kim Weiss", "Weiß replied."),
        ("李", "李 replied."),  # one letter, in a script without capitals
    ],
)
def test_a_name_is_found_in_any_case_and_any_length(name, written):
    scrubber = Scrubber(People([Person("[Person 1]", [], [name])]))
    assert scrubber.scrub(written) == ("[Person 1] replied.", [])
    assert scrubber.leftovers(written) == ["a name"]


def test_an_initial_is_never_a_name_but_a_one_letter_nickname_is():
    scrubber = Scrubber(People([Person("[Person 1]", [], ["Jamie Q. Tester"], ["Z"])]))
    assert scrubber.scrub("Q and Z")[0] == "Q and [Person 1]"


def test_a_long_run_of_letters_is_read_quickly():
    # Like an image pasted into a canvas. Read once per letter, this takes about a minute.
    blob = "data:image/png;base64," + "A" * 100_000
    people = People([Person("[Person 1]", ["U00000001"], ["Alex Example"])])
    started = time.perf_counter()
    assert Scrubber(people).scrub(blob + " alex@example.com") == (blob + " [email]", [])
    assert time.perf_counter() - started < 5


def test_only_user_ids_are_replaced():
    text, flags = Scrubber(People()).scrub("USLACKBOT C00000001 F00000002 T00000000 U00000009")
    assert text == "USLACKBOT C00000001 F00000002 T00000000 [name?]"
    assert [flag.text for flag in flags] == ["U00000009"]


# Must refuse (plan on Issue #66)


def test_must_refuse_1_an_original_is_never_changed(config, export, tmp_path):
    export()
    # The people list is a hard link to a file elsewhere. Updating the list replaces the
    # link, so the file it points to stays as it was.
    elsewhere = tmp_path / "elsewhere.toml"
    elsewhere.write_text(
        'not_names = []\n\n[[person]]\nplaceholder = "[Person 1]"\nslack_ids = ["U00000001"]\n'
        "names = []\nnicknames = []\n",
        encoding="utf-8",
    )
    linked = elsewhere.read_bytes()
    people_file(config).parent.mkdir()
    os.link(elsewhere, people_file(config))
    before = originals(config)
    scrub(config)
    scrub(replace(config, slack_channels=()))
    assert originals(config) == before
    assert elsewhere.read_bytes() == linked
    assert "U00000009" in people_file(config).read_text(encoding="utf-8")


def test_must_refuse_2_a_run_deletes_nothing_it_didnt_make(config, scrubbed):
    data = config.data_dir
    beside = [
        data / "scrubbed-notes.md",
        data / "private-notes.md",
        data / "private" / "my-notes.md",
        data / "notes" / "scrubbed" / "keep.md",
    ]
    for path in beside:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("keep", encoding="utf-8")
    scrub(config)
    people_file(config).write_text("not_names = [", encoding="utf-8")
    with pytest.raises(ScrubError):
        scrub(config)
    assert [path.read_text(encoding="utf-8") for path in beside] == ["keep"] * len(beside)


@pytest.mark.parametrize("folder", ["scrubbed", "scrubbed-in-progress"])
@pytest.mark.parametrize(
    "name",
    ["notes.md", "slack/export/C00000001/notes.md", "notes/.writing-draft", "notes/empty/"],
)
def test_must_refuse_2_a_folder_the_scrub_replaces_with_someone_elses_file_is_left_alone(
    config, scrubbed, folder, name
):
    theirs = config.data_dir / folder / name
    if name.endswith("/"):
        theirs.mkdir(parents=True)
    else:
        theirs.parent.mkdir(parents=True, exist_ok=True)
        theirs.write_text("keep", encoding="utf-8")
    before = copies(config)
    with pytest.raises(ScrubError, match=f"{folder}/ in your data folder holds a file or folder"):
        scrub(config)
    assert theirs.is_dir() if name.endswith("/") else theirs.read_text(encoding="utf-8") == "keep"
    assert copies(config) == before


def test_what_finder_and_file_explorer_add_doesnt_stop_a_run(config, scrubbed):
    for name in (".DS_Store", "slack/export/C00000001/Thumbs.db", "documents/desktop.ini"):
        (config.data_dir / "scrubbed" / name).write_text("", encoding="utf-8")
    scrub(config)
    assert not (config.data_dir / "scrubbed" / ".DS_Store").exists()


def make_link(link: Path, target: Path, kind: str) -> None:
    link.parent.mkdir(parents=True, exist_ok=True)
    if kind == "junction":
        if sys.platform != "win32":
            pytest.skip("junctions are Windows only")
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
    else:
        try:
            link.symlink_to(target, target_is_directory=True)
        except OSError:
            pytest.skip("this computer doesn't let tests make symlinks")


@pytest.mark.parametrize(
    "where, kind",
    [
        ("scrubbed", "junction"),
        ("scrubbed", "symlink"),
        ("scrubbed/slack", "junction"),
        ("scrubbed-in-progress", "symlink"),
        ("private", "junction"),
        ("private/notes", "symlink"),
    ],
)
def test_must_refuse_3_a_link_where_the_scrub_writes_is_refused(
    config, export, tmp_path, where, kind
):
    export()
    target = tmp_path / "elsewhere"
    target.mkdir()
    (target / "keep.md").write_text("keep", encoding="utf-8")
    make_link(config.data_dir / where, target, kind)
    with pytest.raises(ScrubError, match="is a link, holds one"):
        scrub(config)
    assert [(p.name, p.read_bytes()) for p in target.iterdir()] == [("keep.md", b"keep")]
    if not where.startswith("private"):
        assert not (config.data_dir / "private").exists()


def test_must_refuse_4_a_data_folder_inside_a_repo_stops_the_scrub(
    tmp_path, no_real_config, monkeypatch, capsys
):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "repo" / ".git").mkdir(parents=True)
    data = tmp_path / "repo" / "data"
    (data / "slack").mkdir(parents=True)
    write_config(no_real_config, data)
    assert cli.main(["scrub"]) == 1
    assert "is inside the git repository" in capsys.readouterr().err
    assert [path.name for path in data.iterdir()] == ["slack"]


def test_must_refuse_5_a_source_taken_off_the_list_loses_its_copy(config, scrubbed):
    before = originals(config)
    scrub(replace(config, slack_channels=()))
    assert set(copies(config)) == {CANVAS_COPY, "manifest.json"}
    scrub(replace(config, slack_channels=(), slack_canvases=()))
    assert set(copies(config)) == {"manifest.json"}
    assert originals(config) == before


def test_must_refuse_6_a_copy_with_anything_left_is_held_back(config, export, monkeypatch):
    export()
    monkeypatch.setattr(Scrubber, "slack_ids", lambda self, text, flags: text)  # a broken step
    report = scrub(config)
    found = copies(config)
    assert DAY.format(5) not in found and CANVAS_COPY not in found and DAY.format(1) in found
    why = "the last check found a Slack ID"
    assert json.loads(found["manifest.json"])["held_back"] == [
        {"source": "slack", "id": "C00000001/2026-10-05", "why": why},
        {"source": "slack-canvas", "id": CANVAS, "why": why},
    ]
    held = "2 copy(ies) held back, with no file written: see scrubbed/manifest.json for why."
    assert held in report.splitlines() and held in report.short.splitlines()  # 172, item 1


def test_must_refuse_7_a_name_shared_or_unknown_isnt_given_to_anyone(config, scrubbed):
    later = copies(config)[DAY.format(5)]
    assert "Hi all, [name] here." in later  # Alex Example and Alex Fakename
    assert "Ping @[name?] about the venue." in later
    listed = flags(config)
    assert '- "Alex", shared by [Person 1] and [Person 5]: ' + DAY.format(5) + " (1)" in listed
    assert '- "@Jordan": ' + DAY.format(5) + " (1)" in listed
    assert '- "W00000099": ' + DAY.format(5) + " (1)" in listed


def test_must_refuse_8_no_private_file_or_value_is_in_a_scrubbed_copy(config, scrubbed):
    found = copies(config)
    assert not {"people.toml", "flags.md", "scrub.lock"} & {Path(p).name for p in found}
    people = read_people(people_file(config))
    values = {v for p in people.people for v in [*p.slack_ids, *p.names]}
    values |= {word for p in people.people for name in p.names for word in name.split()}
    values = {v for v in values if len(v) > 2}  # not the initial "Q."
    for path, text in found.items():
        assert not [v for v in values if has_word(v, text)], path
        assert "@" not in re.sub(r"@\[|@here", "", text), path  # no email or unknown mention
        assert "W00000099" not in text


def test_must_refuse_9_success_prints_counts_only(
    config, export, no_real_config, monkeypatch, capsys, tmp_path
):
    monkeypatch.chdir(tmp_path)
    export()
    write_config(no_real_config, config.data_dir)
    assert cli.main(["scrub"]) == 0
    printed = "".join(capsys.readouterr())
    assert "4 Slack day file(s)" in printed
    assert not [value for value in REAL if value in printed]


@pytest.mark.parametrize("failure", ["people list", "lock", "link", "crash", "early crash"])
def test_must_refuse_9_a_failure_prints_no_real_values(
    config, scrubbed, no_real_config, monkeypatch, capsys, tmp_path, failure
):
    monkeypatch.chdir(tmp_path)
    write_config(no_real_config, config.data_dir)
    secret = "Alex Example U00000001 riley@example.com Kickoff"
    if failure == "people list":
        people_file(config).write_text(f'not_names = ["{secret}"\n', encoding="utf-8")
    elif failure == "lock":
        (config.data_dir / "private" / "scrub.lock").touch()
    elif failure == "link":
        shutil.rmtree(config.data_dir / "scrubbed")
        (tmp_path / "elsewhere").mkdir()
        kind = "junction" if sys.platform == "win32" else "symlink"
        make_link(config.data_dir / "scrubbed", tmp_path / "elsewhere", kind)
    else:
        broken = "refuse_links" if failure == "early crash" else "make_copies"

        def crash(*args):
            raise ValueError(secret)

        monkeypatch.setattr(scrub_run, broken, crash)
    assert cli.main(["scrub"]) == 1
    printed = "".join(capsys.readouterr())
    assert printed.startswith("diffdata scrub: ")
    assert not [value for value in REAL if value in printed]
    assert "Traceback" not in printed
    if "crash" in failure:
        assert "unexpected ValueError" in printed


LIST = b"not_names = []\n\n"  # the start of every list diffdata writes
EMPTY = b"names = []\nnicknames = []\n"  # an entry's last two lines, with nothing in them
BROKEN_LISTS = {
    "can't be read as TOML (at": b'not_names = ["Alex Example"\n',
    "isn't UTF-8": b'not_names = ["Alex \xe9"]\n',
    "a setting diffdata doesn't know": b'Alex = "Example"\n',
    "emptied or cut short": b"",
    "may have been emptied": b"# The people the scrub knows: Alex Example\n",
    "same placeholder": LIST
    + b'[[person]]\nplaceholder = "[Person 1]"\nslack_ids = []\n'
    + EMPTY
    + b'\n[[person]]\nplaceholder = "[Person 1]"\nslack_ids = []\n'
    + EMPTY,
    "same Slack ID": LIST
    + b'[[person]]\nplaceholder = "[Person 1]"\nslack_ids = ["U00000001"]\n'
    + EMPTY
    + b'\n[[person]]\nplaceholder = "[Person 2]"\nslack_ids = ["U00000001"]\n'
    + EMPTY,
    "must be a list of words": LIST + b'[[person]]\nplaceholder = "[Person 1]"\nslack_ids = []\n'
    b'names = "Alex"\nnicknames = []\n',
    "none of them empty": b'not_names = [" "]\n',
    'a placeholder like "[Person 1]"': LIST + b'[[person]]\nplaceholder = "[Alex Example]"\n'
    b"slack_ids = []\n" + EMPTY,
    "a field diffdata doesn't know": LIST + b'[[person]]\nplaceholder = "[Person 1]"\nnick = []\n',
    "a Slack ID that isn't one": LIST + b'[[person]]\nplaceholder = "[Person 1]"\n'
    b'slack_ids = ["Alex"]\n' + EMPTY,
    "has no nicknames line": LIST + b'[[person]]\nplaceholder = "[Person 1]"\nslack_ids = []\n'
    b'names = ["Alex Example"]\n',  # a person added by hand needs all four
    "must start with [[person]]": LIST + b'person = "Alex"\n',
}


@pytest.mark.parametrize("problem", BROKEN_LISTS)
def test_must_refuse_10_a_broken_people_list_stops_the_scrub(config, scrubbed, problem):
    people_file(config).write_bytes(BROKEN_LISTS[problem])
    with pytest.raises(ScrubError) as stop:
        scrub(config)
    assert problem in str(stop.value) and "Alex" not in str(stop.value)
    assert people_file(config).read_bytes() == BROKEN_LISTS[problem]
    assert not (config.data_dir / "scrubbed").exists()


def test_must_refuse_10_a_missing_people_list_stops_the_scrub(config, scrubbed):
    people_file(config).unlink()
    with pytest.raises(ScrubError, match="is missing, but private/ is there"):
        scrub(config)
    assert not people_file(config).exists()
    assert not (config.data_dir / "scrubbed").exists()
    shutil.rmtree(config.data_dir / "private")  # starting a new list on purpose
    scrub(config)
    assert placeholders(config)["U00000001"] == "[Person 1]"


def test_must_refuse_10_an_update_cut_short_leaves_the_old_list_whole(config, export, monkeypatch):
    export(people=False)
    scrub(config)
    before = people_file(config).read_bytes()
    export(when=T0 + timedelta(days=1))  # new people, so the list is updated

    def cut_short(source, target):
        raise OSError("disk full")

    monkeypatch.setattr(scrub_run.os, "replace", cut_short)
    with pytest.raises(ScrubError):
        scrub(config)
    assert people_file(config).read_bytes() == before
    private = sorted(path.name for path in people_file(config).parent.iterdir())
    assert private == ["people-numbers.json", "people.toml"]


def test_must_refuse_11_a_failure_partway_leaves_no_scrubbed_folder(config, scrubbed, monkeypatch):
    before = originals(config)
    write_file, written = scrub_run.write_file, []

    def fail_on_the_fourth_copy(path, text):
        written.append(path)
        if len(written) == 4:  # the list hasn't changed, so the first writes are the copies
            raise OSError("disk full")
        write_file(path, text)

    monkeypatch.setattr(scrub_run, "write_file", fail_on_the_fourth_copy)
    with pytest.raises(ScrubError, match="No scrubbed copies are left"):
        scrub(config)
    assert all("scrubbed-in-progress" in path.parts for path in written)
    data = config.data_dir
    assert not (data / "scrubbed").exists() and not (data / "scrubbed-in-progress").exists()
    assert not (data / "private" / "flags.md").exists()
    assert originals(config) == before


def test_must_refuse_12_a_second_scrub_stops_while_the_lock_is_taken(config, scrubbed):
    before = copies(config)
    lock = config.data_dir / "private" / "scrub.lock"
    lock.touch()
    with pytest.raises(ScrubError, match="delete private/scrub.lock"):
        scrub(config)
    assert lock.exists() and copies(config) == before


# The opt-out filter (#105): mentions of people who opted out are still replaced.


def test_must_refuse_4_mentions_of_opted_out_people_are_replaced_in_the_scrubbed_copies(
    config, export
):
    # José (U00000006) is only ever named in plain text by others; Alex (U00000001) is
    # mentioned by ID. Both opted out, so their own messages are left out.
    opted = replace(config, slack_opted_out=("U00000006", "U00000001"))
    export()
    build(opted)
    scrub(opted)
    shown = "\n".join(copies(config).values())
    assert "Thanks riley" not in shown and "Kickoff notes" not in shown  # their own messages
    assert re.search(r"Q&A notes from \[Person \d+\] are in the doc", shown)
    assert re.search(r"Added my comments, @\[Person \d+\]", shown)
    for value in ("José", "Ejemplo", "Alex Example", "U00000006", "U00000001"):
        assert value not in shown


def test_must_refuse_1_the_scrub_wont_run_until_a_build_has_left_opted_out_people_out(
    config, export
):
    export()
    opted = replace(config, slack_opted_out=("U00000001",))
    with pytest.raises(ScrubError, match="Run uv run diffdata discover slack build first"):
        scrub(opted)
    assert not (config.data_dir / "scrubbed").exists()
    build(opted)
    scrub(opted)  # now it runs


def test_a_damaged_list_of_opted_out_people_stops_the_scrub_and_the_build(config, export):
    from diffdata.discover.slack_inbox import SlackExportError

    opted = replace(config, slack_opted_out=("U00000006",))
    export()
    build(opted)
    left = config.data_dir / "slack" / "left_out.json"
    left.write_text(left.read_text(encoding="utf-8")[:10], encoding="utf-8")
    with pytest.raises(ScrubError, match="left_out.json in the data folder can't be read"):
        scrub(opted)
    assert not (config.data_dir / "scrubbed").exists()
    with pytest.raises(SlackExportError, match="left_out.json"):
        build(opted)
    # Before anything changes, even when this build would leave no one out.
    store = config.data_dir / "slack" / "store" / CHANNEL / "messages.jsonl"
    before = store.read_bytes()
    with pytest.raises(SlackExportError, match="left_out.json"):
        build(config)
    assert store.read_bytes() == before


def test_must_refuse_1_a_build_cut_short_after_the_store_clean_up_holds_the_scrub_back(
    config, export, monkeypatch
):
    # The store is cleaned first and the day files are rewritten after, so a build that
    # stops in between leaves day files the store check alone wouldn't catch.
    from diffdata.discover import slack_export

    export()
    opted = replace(config, slack_opted_out=("U00000001",))

    def cut_short(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(slack_export, "write_view", cut_short)
    with pytest.raises(OSError):
        build(opted)
    monkeypatch.undo()
    with pytest.raises(ScrubError, match="or the last build didn't finish"):
        scrub(opted)
    assert not (config.data_dir / "scrubbed").exists()
    build(opted)
    scrub(opted)
    assert "Kickoff notes" not in "\n".join(copies(config).values())


def test_must_refuse_1_a_channel_whose_inbox_folder_is_gone_has_its_day_files_rewritten(
    config, export, tmp_path
):
    export()
    inbox = config.data_dir / "slack" / "inbox" / CHANNEL
    shutil.move(inbox, tmp_path / "moved-inbox")
    opted = replace(config, slack_opted_out=("U00000001",))
    build(opted)
    scrub(opted)
    shown = "\n".join(copies(config).values())
    assert "Kickoff notes" not in shown and "Meeting moved" not in shown
    assert "Same doc as yesterday" in shown


# Edge cases from the reviews of PR #79 (Issue #85)


@pytest.mark.parametrize(
    "row, scrubbed",
    [
        # A table row typed without spaces, with a known name in both domains.
        ("|alex@school.example.org|jdoe@school.example.org|", "|[email]|[email]|"),
        ("alex@school.example.org+jdoe@school.example.org", "[email]+[email]"),
        ("a@x.example.org|b@y.example.org|c@z.example.org", "[email]|[email]|[email]"),
        ("alex+tag@school.example.org", "[email]"),  # a + inside one address
        ("user%40sub.example@123mail.example.org", "[email]"),  # a literal %40 in the local part
        # Other symbols an address can hold: bold emails in a table, braces, a tilde.
        (
            "|*alex@school.example.org*|*jdoe@school.example.org*|",
            "|*[email]*|*[email]*|",
        ),
        (
            f"|*alex@school.example.org*|*{'a' * 64}@school.example.org*|",
            "|*[email]*|*[email]*|",
        ),
        ("alex@school.example.org}{jdoe@school.example.org", "[email]}{[email]"),
        ("alex@school.example.org~jdoe@school.example.org", "[email]~[email]"),
        ("alex@school.example.org-jdoe@school.example.org", "[email]-[email]"),
        ("alex@school.example.org.jdoe@school.example.org", "[email].[email]"),
        ("alex%40school.example.org-jdoe%40school.example.org", "[email]-[email]"),
        ("alex@school.example.org---jdoe%40school.example.org", "[email]---[email]"),
        (f"alex@school.example.org---{'a' * 64}@school.example.org", "[email]---[email]"),
        ("alex@school.example.org--%40school.example.org", "[email]--[email]"),
        # With more than one possible split, both addresses are still removed.
        ("alex@school.example.org-j.doe@school.example.org", "[email].[email]"),
        ("alex@school.example.org-jdoe+tag@school.example.org", "[email]+[email]"),
        ("alex@school.example-org-*jdoe@school.example.org", "[email]*[email]"),
        ("alex@first-school.example.org", "[email]"),
        ("'alex@school.example.org'", "'[email]'"),
    ],
)
def test_emails_joined_by_symbols_are_each_replaced(row, scrubbed):
    scrubber = Scrubber(People([Person("[Person 1]", [], ["Kim School"])]))
    assert scrubber.scrub(row) == (scrubbed, [])


def test_many_joins_with_no_email_are_read_quickly():
    started = time.perf_counter()
    assert Scrubber(People()).scrub("a+" * 50_000)[0] == "a+" * 50_000
    assert Scrubber(People()).scrub("x+%40" * 20_000)[0] == "x+%40" * 20_000
    assert time.perf_counter() - started < 5


@pytest.mark.parametrize(
    "written, scrubbed",
    [
        ("我和Alex明天开会", "我和[Person 1]明天开会"),
        ("明日はAlexさんと会議", "明日は[Person 1]さんと会議"),
        ("Alex는 내일 와요", "[Person 1]는 내일 와요"),
        ("Alexander came", "Alexander came"),  # inside a longer Latin word, it isn't a name
    ],
)
def test_a_latin_name_is_found_in_text_without_spaces(written, scrubbed):
    scrubber = Scrubber(People([Person("[Person 1]", [], ["Alex Example"])]))
    assert scrubber.scrub(written) == (scrubbed, [])
    assert scrubber.leftovers(written) == (["a name"] if scrubbed != written else [])


def test_a_latin_name_ends_at_any_character_that_isnt_a_latin_letter():
    # So a Latin name's edge is never narrower than any letter's, as it was before.
    latin = re.compile(f"[{LATIN}]")
    assert all(chr(c).isalpha() for c in range(sys.maxunicode + 1) if latin.match(chr(c)))
    scrubber = Scrubber(People([Person("[Person 1]", [], ["Alex Example"])]))
    # U+A789 looks like a colon, and some tools put it where a colon isn't allowed.
    assert scrubber.scrub("Alex\ua789 notes") == ("[Person 1]\ua789 notes", [])
    assert scrubber.leftovers("Alex\ua789 notes") == ["a name"]


def test_a_name_in_a_script_without_spaces_is_found_only_on_its_own():
    # Matching 李 inside other Chinese words would hide parts of them. PR 4's spaCy step
    # reads names in free text.
    scrubber = Scrubber(People([Person("[Person 1]", [], ["李"])]))
    assert scrubber.scrub("李 replied.")[0] == "[Person 1] replied."
    assert scrubber.scrub("我和李明天开会")[0] == "我和李明天开会"


@pytest.mark.parametrize(
    "written",
    [
        "Al\u200bex",  # a zero-width space
        "Al\u00adex",  # a soft hyphen
        "Al\u200dex",  # a zero-width joiner
        "A\u200el\u200fex",  # direction marks
        "Al\ufe0fex",  # a variation selector
        "Al\U000e0100ex",  # a variation selector from the supplement
        "Al\u034fex",  # a combining grapheme joiner
        "Al\u3164ex",  # a Hangul filler
        "Ａｌｅｘ",  # wide letters
        "𝐀𝐥𝐞𝐱",  # styled letters, from a fancy-text tool
    ],
)
def test_a_name_with_hidden_or_wide_letters_is_replaced_whole(written):
    scrubber = Scrubber(People([Person("[Person 1]", [], ["Alex Example"])]))
    assert scrubber.scrub(f"Thanks {written}!") == ("Thanks [Person 1]!", [])
    assert scrubber.scrub(f"cc @{written} please") == ("cc @[Person 1] please", [])
    assert scrubber.leftovers(f"Thanks {written}!") == ["a name"]
    assert scrubber.leftovers(f"cc @{written} please") == ["a name"]


@pytest.mark.parametrize(
    "gap",
    [
        "\u200b ",  # a zero-width space before the space
        " \u200e",  # a direction mark after it
        "\u00ad ",  # a soft hyphen
        "\u200b \u200b",  # on both sides
        "\ufe0f\t\u2060",  # a tab, between a variation selector and a word joiner
        " \u200b ",  # a zero-width space between two spaces
        " \u00ad ",  # a soft hyphen between two spaces
        " \u3164 ",  # a Hangul filler, which is a letter, between two spaces
        "\u200e \u200b\t\u2060 \ufe0f",  # any mix, as long as there's a space or a tab
    ],
)
def test_a_two_word_nickname_with_hidden_characters_by_its_space_is_replaced_whole(gap):
    # A nickname is matched only whole, so nothing else would catch its words.
    scrubber = Scrubber(People([Person("[Person 1]", [], ["Alex Example"], ["Big Al"])]))
    written = f"Big{gap}Al"
    assert scrubber.scrub(f"Thanks {written}!") == ("Thanks [Person 1]!", [])
    assert scrubber.scrub(f"cc @{written} please") == ("cc @[Person 1] please", [])
    assert scrubber.leftovers(f"Thanks {written}!") == ["a name"]
    assert scrubber.leftovers(f"cc @{written} please") == ["a name"]


@pytest.mark.parametrize(
    "written, scrubbed",
    [
        ("cc @Alex \u3164 please", "cc @[Person 1] \u3164 please"),
        ("@\u3164 \u3164", "@[name?] \u3164"),  # a display name that looks blank
        ("@Alex\t\u3164", "@[Person 1]\t\u3164"),
    ],
)
def test_a_hangul_filler_after_a_mention_doesnt_stop_the_scrub(written, scrubbed):
    # A Hangul filler is a letter that shows as nothing, so the word after a mention's space
    # can be all hidden. It isn't a word in capitals, so the mention ends before it.
    scrubber = Scrubber(People([Person("[Person 1]", [], ["Alex Example"])]))
    assert scrubber.scrub(written)[0] == scrubbed


def test_a_long_run_of_hangul_fillers_after_a_mention_is_read_quickly():
    # A Hangul filler is a letter, so a handle takes in the whole run. Splitting the handle
    # again, trying every place in the run, took about 30 seconds for this one.
    scrubber = Scrubber(People([Person("[Person 1]", [], ["Alex Example"])]))
    fillers = "ㅤ" * 80_000
    started = time.perf_counter()
    assert scrubber.scrub(f"hi @Alex{fillers}\nok")[0] == "hi @[Person 1]\nok"
    assert scrubber.scrub(f"@A{fillers}.")[0] == "@[name?]."
    assert time.perf_counter() - started < 5


def test_hidden_and_wide_letters_outside_a_name_are_kept():
    scrubber = Scrubber(People([Person("[Person 1]", [], ["Alex Example"])]))
    # A zero-width space between two words still sets them apart, and wide text that
    # isn't a name stays as written.
    written = "Alex\u200bExample says Ｈｉ, and Alex™ too."
    assert (
        scrubber.scrub(written)[0] == "[Person 1]\u200b[Person 1] says Ｈｉ, and [Person 1]™ too."
    )


# Unicode's default ignorable characters that aren't format characters, from its
# DerivedCoreProperties.txt, which Python's Unicode data doesn't include.
IGNORABLE = [
    0x034F,
    0x115F,
    0x1160,
    0x17B4,
    0x17B5,
    *range(0x180B, 0x1810),
    0x2065,
    0x3164,
    *range(0xFE00, 0xFE10),
    0xFFA0,
    *range(0xFFF0, 0xFFF9),
    *range(0xE0000, 0xE1000),
]


def test_every_invisible_character_is_read_past():
    formats = [c for c in range(sys.maxunicode + 1) if unicodedata.category(chr(c)) == "Cf"]
    scrubber = Scrubber(People([Person("[Person 1]", [], ["Alex Example"])]))
    for character in map(chr, [*formats, *IGNORABLE]):
        assert scrubber.scrub(f"Al{character}ex")[0] == "[Person 1]", hex(ord(character))


def test_a_blank_slack_name_made_of_hangul_fillers_matches_nothing():
    # People use Hangul fillers for a name that looks empty. Read past, it has no letters.
    scrubber = Scrubber(People([Person("[Person 1]", [], ["\u3164", "Alex \u3164\u3164"])]))
    assert scrubber.scrub("Hi there, Alex.") == ("Hi there, [Person 1].", [])


def numbers_file(config) -> Path:
    return config.data_dir / "private" / "people-numbers.json"


def numbers(config) -> list[int]:
    return sorted(int(p.placeholder[8:-1]) for p in read_people(people_file(config)).people)


def test_a_people_list_that_lost_people_since_the_last_scrub_stops_the_scrub(config, scrubbed):
    text = people_file(config).read_text(encoding="utf-8")
    cut = text[: text.rindex("[[person]]")]  # the last person is gone, and not_names stays
    people_file(config).write_text(cut, encoding="utf-8")
    with pytest.raises(ScrubError, match="may have been cut short") as stop:
        scrub(config)
    assert not [value for value in REAL if value in str(stop.value)]
    assert people_file(config).read_text(encoding="utf-8") == cut
    assert not (config.data_dir / "scrubbed").exists()


@pytest.mark.parametrize(
    "line, missing",
    [
        ("[[person]]", "placeholder, slack_ids, names or nicknames"),
        ("placeholder", "slack_ids, names or nicknames"),
        ("slack_ids", "names or nicknames"),
        ("names", "nicknames"),
    ],
)
def test_a_list_cut_inside_its_last_entry_stops_the_scrub(config, scrubbed, line, missing):
    # Cut right after one of the last entry's lines, the list is still TOML and can keep every
    # number, but that person's nicknames are gone: they'd pass the scrub and the last check.
    people = read_people(people_file(config))
    people.people[-1].nicknames.append("Big Al")
    people_file(config).write_text(render(people), encoding="utf-8")
    text = people_file(config).read_text(encoding="utf-8")
    last = text.rindex("\n[[person]]\n") + 1
    start = last if line == "[[person]]" else text.index(f"\n{line} = ", last) + 1
    cut = text[: text.index("\n", start) + 1]
    people_file(config).write_text(cut, encoding="utf-8")
    with pytest.raises(ScrubError, match="may have been cut short") as stop:
        scrub(config)
    assert f"has no {missing} line" in str(stop.value)
    assert not [value for value in REAL if value in str(stop.value)]
    assert people_file(config).read_text(encoding="utf-8") == cut
    assert not (config.data_dir / "scrubbed").exists()


def test_a_person_deleted_from_the_middle_of_the_list_stops_the_scrub(config, scrubbed):
    text = people_file(config).read_text(encoding="utf-8")
    first = text.index("\n[[person]]")  # an entry, not the header's comment about them
    second = text.index("\n[[person]]", first + 1)
    edited = text[:first] + text[second:]  # a bad edit took the first person
    people_file(config).write_text(edited, encoding="utf-8")
    with pytest.raises(ScrubError, match=r"has lost \[Person 1\], given by") as stop:
        scrub(config)
    assert not [value for value in REAL if value in str(stop.value)]
    assert people_file(config).read_text(encoding="utf-8") == edited
    assert not (config.data_dir / "scrubbed").exists()


def test_two_entries_merged_on_purpose_keep_both_numbers(config, scrubbed):
    people = read_people(people_file(config))
    first, last = people.people[0], people.people[-1]
    # The last person's Slack ID turns out to be the first person's second account.
    last.nicknames.append("Big Al")
    first.slack_ids += last.slack_ids
    first.names += last.names
    first.nicknames += last.nicknames
    last.slack_ids, last.names, last.nicknames = [], [], []
    people_file(config).write_text(render(people), encoding="utf-8")
    scrub(config)
    after = read_people(people_file(config))
    assert last.placeholder in [p.placeholder for p in after.people]
    assert after.people[0].slack_ids == first.slack_ids
    assert after.people[0].nicknames == first.nicknames
    assert Scrubber(after).scrub("Big Al") == (first.placeholder, [])
    assert json.loads(numbers_file(config).read_text(encoding="utf-8")) == {
        "numbers": numbers(config)
    }


def test_a_scrub_cut_short_while_saving_the_list_doesnt_stop_the_next(
    config, scrubbed, monkeypatch
):
    # The last person is gone from the list and the record, so the scrub adds them back with
    # a new number. Saving the list then fails. The record is written after the list, so it
    # can't hold a number the list doesn't have, and the next scrub runs.
    text = people_file(config).read_text(encoding="utf-8")
    people_file(config).write_text(text[: text.rindex("[[person]]")], encoding="utf-8")
    numbers_file(config).write_text(json.dumps({"numbers": numbers(config)}), encoding="utf-8")
    write_file = scrub_run.write_file

    def fail_on_the_list(path: Path, text: str) -> None:
        if path.name == "people.toml":
            raise OSError("invented: the disk is full")
        write_file(path, text)

    monkeypatch.setattr(scrub_run, "write_file", fail_on_the_list)
    with pytest.raises(ScrubError):
        scrub(config)
    monkeypatch.undo()
    scrub(config)
    assert json.loads(numbers_file(config).read_text(encoding="utf-8")) == {
        "numbers": numbers(config)
    }


def test_a_list_from_before_the_record_gets_one_on_the_next_scrub(config, scrubbed):
    numbers_file(config).unlink()
    scrub(config)
    assert json.loads(numbers_file(config).read_text(encoding="utf-8")) == {
        "numbers": numbers(config)
    }


def test_a_later_opt_out_keeps_existing_people_numbers(config, scrubbed):
    before = placeholders(config)
    recorded = numbers_file(config).read_bytes()
    user_id = "U00000001"
    opted = replace(config, slack_opted_out=(user_id,))

    build(opted)
    scrub(opted)

    assert placeholders(config) == before
    assert numbers_file(config).read_bytes() == recorded
    shown = "\n".join(copies(config).values())
    assert "Kickoff notes" not in shown
    assert f"Added my comments, @{before[user_id]}" in shown


@pytest.mark.parametrize(
    "record", ["not json", '{"highest": 3}', '{"numbers": [1, "2"]}', '{"numbers": [true]}']
)
def test_a_record_that_cant_be_read_stops_the_scrub(config, scrubbed, record):
    numbers_file(config).write_text(record, encoding="utf-8")
    with pytest.raises(ScrubError, match="people-numbers.json can't be read"):
        scrub(config)
    assert not (config.data_dir / "scrubbed").exists()


def test_text_with_no_latin_letters_is_read_quickly_with_a_long_people_list():
    # Every place in Chinese text passes the edge check for names that start with a Latin
    # letter, so without a look at the next letter each of them was tried at every
    # character. For this list and text that took about 5 seconds, against 0.02 on main.
    people = [
        Person(f"[Person {i + 1}]", [], [f"Fake{i:03d} Example", f"Nick{i:03d}"])
        for i in range(300)
    ]
    scrubber = Scrubber(People(people))
    text = "".join(chr(0x4E00 + (i * 7919) % 20000) for i in range(24_000))
    started = time.perf_counter()
    assert scrubber.scrub(text)[0] == text
    assert scrubber.leftovers(text) == []
    assert time.perf_counter() - started < 2


# Secrets, meeting links and phone numbers (#117), end to end. The finders' own tests are in
# test_scrub_secrets.py. Fake values are built from parts, as there.


def plant(config, day: int = 3) -> dict[str, str]:
    """Made-up secrets, a meeting link and a phone number in one day file's original."""
    rng = random.Random(117)
    alnum = string.ascii_letters + string.digits
    values = {
        "github": "gh" + "p_" + "".join(rng.choice(alnum) for _ in range(36)),
        "random": "".join(rng.choice(alnum) for _ in range(40)),
        "meeting": "https://zoom.us/j/12345678901?pwd="
        + "".join(rng.choice(alnum) for _ in range(20)),
        "phone": "+44 20 7946 0958",
        "anthropic": "sk-"
        + "ant-"
        + "api03-"
        + "".join(rng.choice(alnum) for _ in range(93))
        + "AA",
        "link password": "".join(rng.choice(alnum) for _ in range(16)),
    }
    # Invisible characters inside the key, also through its second half, so every raw piece
    # of that half is under 20 characters (must-refuse 17).
    rest = values["anthropic"][54:]
    split = (
        values["anthropic"][:54]
        + "\u200b"
        + "\u00ad".join(rest[i : i + 15] for i in range(0, len(rest), 15))
    )
    day_file = config.data_dir / "slack" / "export" / "example-channel" / f"2026-10-0{day}.md"
    lines = (
        f"My token is {values['github']} and the other is {values['random']}.\n"
        f"Join {values['meeting']} or call {values['phone']}.\n"
        f"And split: {split}\n"
        f"DB at postgres://admin:{values['link password']}@db.internal.test/app\n"
    )
    day_file.write_bytes(day_file.read_bytes() + lines.encode("utf-8"))
    return values


def test_secrets_links_and_phones_are_replaced_and_quoted_nowhere(config, export):
    export()
    values = plant(config)
    report = scrub(config)
    later = copies(config)[DAY.format(3)]
    assert "My token is [secret] and the other is [secret?]." in later
    assert "Join [meeting link] or call [phone]." in later
    assert "And split: [secret]\n" in later
    assert "DB at postgres://admin:[secret]@db.internal.test/app" in later
    every = [*copies(config).values(), report, flags(config)]
    fragments = {v[i : i + 12] for v in values.values() for i in range(0, len(v) - 12, 6)}
    fragments = {f for f in fragments if not f.startswith(("https://zoo", "+44 20"))}
    fragments.add("7946 0958")  # the phone number, which the filter above leaves out
    for text in every:
        assert not [f for f in fragments if f in text]
    listed = flags(config)
    assert "## Text that looks random, maybe a key or password, hidden as [secret?]" in listed
    assert f"- [secret?]: {DAY.format(3)} (1)" in listed


def test_the_manifest_lists_the_new_checks_and_says_whats_not_checked(config, scrubbed):
    manifest = json.loads(copies(config)["manifest.json"])
    assert manifest["approved_for_release"] is False
    assert manifest["copies"][0]["checks"][:3] == ["secrets", "meeting links", "phone numbers"]
    assert "gitleaks v8.30.1" in manifest["note"]
    assert "Not checked yet: names of people who aren't in the people list" in manifest["note"]
    assert "aren't checked yet" not in manifest["note"].split("Not checked yet")[0]


@pytest.mark.parametrize(
    "step, kind",
    [
        ("secrets", "a secret"),
        ("meeting_links", "a meeting link"),
        ("phone_numbers", "a phone number"),
    ],
)
def test_a_copy_where_one_survives_is_held_back_by_kind(config, export, monkeypatch, step, kind):
    export()
    plant(config)
    monkeypatch.setattr(Scrubber, step, lambda self, text, flags: text)  # a broken step
    scrub(config)
    found = copies(config)
    assert DAY.format(3) not in found and DAY.format(1) in found
    held = json.loads(found["manifest.json"])["held_back"]
    assert held == [
        {"source": "slack", "id": "C00000001/2026-10-03", "why": f"the last check found {kind}"}
    ]


def test_must_refuse_17_a_replacement_that_leaves_half_a_split_key_is_held_back(
    config, export, monkeypatch
):
    export()
    plant(config)
    real = Scrubber.secrets

    def stops_at_the_invisible_character(self, text, flags):
        cut = text.find("\u200b")
        return real(self, text[:cut], flags) + text[cut:] if cut != -1 else real(self, text, flags)

    monkeypatch.setattr(Scrubber, "secrets", stops_at_the_invisible_character)
    scrub(config)
    found = copies(config)
    assert DAY.format(3) not in found
    assert not (config.data_dir / "scrubbed" / DAY.format(3)).exists()
    why = json.loads(found["manifest.json"])["held_back"][0]["why"]
    assert why == "the last check found a secret"


@pytest.mark.parametrize("problem", ["missing", "changed", "won't parse", "won't compile"])
def test_a_broken_or_changed_rule_file_stops_the_scrub_before_anything(
    config, scrubbed, monkeypatch, tmp_path, problem
):
    rules_file = tmp_path / "gitleaks.toml"
    if problem == "changed":
        rules_file.write_bytes(secrets.RULES_FILE.read_bytes() + b"\n# changed\n")
    elif problem == "won't parse":
        rules_file.write_bytes(b"[[rules]\nid = ")
    elif problem == "won't compile":
        rules_file.write_bytes(b"[[rules]]\nid = 'broken-rule'\nregex = '''(unclosed'''\n")
    if problem in ("won't parse", "won't compile"):
        digest = hashlib.sha256(rules_file.read_bytes()).hexdigest()
        monkeypatch.setattr(secrets, "RULES_SHA256", digest)
    monkeypatch.setattr(secrets, "RULES_FILE", rules_file)
    secrets.compiled.cache_clear()
    before_copies, before_originals = copies(config), originals(config)
    before_private = sorted((config.data_dir / "private").iterdir())
    try:
        with pytest.raises(ScrubError) as stopped:
            scrub(config)
    finally:
        secrets.compiled.cache_clear()
    message = str(stopped.value)
    assert "nothing was scrubbed" in message
    assert {"missing": "is missing", "changed": "isn't the pinned", "won't parse": "can't be read",
            "won't compile": "won't compile in Python"}[problem] in message  # fmt: skip
    assert copies(config) == before_copies and originals(config) == before_originals
    assert sorted((config.data_dir / "private").iterdir()) == before_private


# Decision 2 on #130: a channel listed by ID gets its copies, as one listed by name does.
def test_a_channel_listed_by_id_gets_the_same_copies_as_by_name(config, export):
    export()

    def channel_copies(listed: Config) -> list:
        return [s for s in scrub_run.sources(listed)[0] if s.kind == "slack"]

    by_name = channel_copies(config)
    by_id = channel_copies(replace(config, slack_channels=(), slack_channel_ids=(CHANNEL,)))
    neither = channel_copies(replace(config, slack_channels=(), slack_channel_ids=("C0000009",)))
    assert by_name and by_id == by_name
    assert neither == []
