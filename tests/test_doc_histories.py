"""Google Docs edit histories in the scrub, the push and the export (#175): each rule for
holding one back, at the scrub and at the push. Everything here is made up; fake secrets are
built from parts."""

import json
import string
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from conftest import team_store

from diffdata import cli
from diffdata.collect import google_doc
from diffdata.collect.google_doc import build as build_docs
from diffdata.collect.google_doc import complete_history, save_fetch
from diffdata.common import export
from diffdata.common.config import Config, load_config, team_opted_out_path
from diffdata.common.documents import document_dir, exact
from diffdata.discover import team_optouts
from diffdata.discover.slack_export import build as build_slack
from diffdata.discover.team_optouts import ListError, refetch, save_list
from diffdata.scrub import docs
from diffdata.scrub import run as scrub_run
from diffdata.scrub.people import People, Person
from diffdata.scrub.run import Source, history_text, make_copy, scrub
from diffdata.scrub.text import Scrubber
from diffdata.store import push as push_module
from diffdata.store.backend import FakeStore, StoreError
from diffdata.store.push import PushError, manifest_digest, push

DOC, DOC_2 = "FAKEDOCHISTORYAAAAAAAAAA1", "FAKEDOCHISTORYBBBBBBBBBB2"
CURRENT = f"documents/current/google-doc_{DOC}.md"
COMMENTS = f"documents/comments/google-doc_{DOC}.md"
HISTORY = f"documents/history/google-doc_{DOC}.md"
PREFIX = "fake-team/not-approved/fake-producer/fake-project"
CHANNEL, PARENT = "C00000001", "1790864040.000100"
OPTED_OUT, LATE = "UFAKE00009", "U00000009"
NOTICED = f"{CHANNEL}/1790900000.000000"
T0 = datetime(2026, 10, 10, 12, 0, tzinfo=UTC)  # a Slack export, after the notice's 7 days
EDITED = datetime(2026, 10, 5, 9, 0, tzinfo=UTC)  # the first edit of a doc
FETCHED = "2026-10-12T09:00:00Z"
MODIFIED = "2026-10-06T09:00:00.000Z"
# A GitHub-shaped token and a random-looking run, built from parts.
TOKEN = "gh" + "p_" + (string.ascii_letters + string.digits)[7:43]
RANDOM = "q7Zx" + "V2mK" + "9tRb" + "L4wN" + "8sYd" + "J3hG"
EDITORS = ("111222333444", "555666777888")
OLD_TITLE = "Moonbeam draft"
# What no copy, record, report or store name may show.
PRIVATE = (*EDITORS, OLD_TITLE, "Nameless Editor", "perm-fake-7", "gaia:", "perm:", "Alex", '"ty"')


def write(path: Path, text: str) -> None:
    """With \\n line endings on every system, as the shared format writes its files."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode("utf-8"))


def entry(op: dict, at: datetime, rev: int) -> list:
    return [op, int(at.timestamp() * 1000), EDITORS[rev % 2], rev, f"s{rev}", rev]


def log_of(texts, first=EDITED, extra=()) -> list[list]:
    """Changelog entries that replace the whole text with each of `texts`, an hour apart, so
    each is one version. `extra`: ops at the end of the last entry."""
    entries, length = [], 0
    for rev, text in enumerate(texts, start=1):
        ops = [{"ty": "ds", "si": 1, "ei": length}] if length else []
        ops.append({"ty": "is", "ibi": 1, "s": text})
        ops += extra if rev == len(texts) else ()
        entries.append(entry({"ty": "mlti", "mts": ops}, first + timedelta(hours=rev - 1), rev))
        length = len(text.encode("utf-16-le")) // 2
    return entries


def files_of(
    texts=("Draft by Alex Example\n", "Final\n"), title="Fake notes", comments=(), **edit
) -> dict:
    """One whole fetch. `edit` changes a file: its content, or None to leave it out."""
    entries = edit.pop("entries", None) or log_of(texts)
    snapshot = edit.pop("snapshot", [])
    modified = edit.pop("modified", MODIFIED)
    revision = {
        "id": str(edit.pop("last", len(entries))),
        "modifiedTime": edit.pop("listed", modified),
        "lastModifyingUser": {"displayName": "Nameless Editor", "permissionId": "perm-fake-7"},
    }
    files = {
        "metadata.json": json.dumps({"id": DOC, "name": title, "modifiedTime": modified}),
        "comments.json": json.dumps(list(comments)),
        "revisions.json": json.dumps({"revisions": [revision]}),
        "changelog.json": ")]}'\n"
        + json.dumps({"chunkedSnapshot": snapshot, "changelog": entries}),
    }
    files |= {name.replace("_", "."): body for name, body in edit.items()}
    return {name: body for name, body in files.items() if body is not None}


def add_doc(data: Path, *args, doc_id=DOC, when=FETCHED, build=True, **kwargs) -> None:
    fetch_id = when.replace("-", "").replace(":", "")
    save_fetch(data, doc_id, fetch_id, when, "google-login", files_of(*args, **kwargs))
    if build:
        build_docs(data)


def comment(text: str) -> dict:
    who = {"displayName": "Casey Commenter", "permissionId": "perm-fake-7"}
    when = "2026-10-06T08:00:00.000Z"
    return {"id": "c1", "createdTime": when, "author": who, "content": text}


@pytest.fixture
def config(tmp_path) -> Config:
    """A team folder with an empty opt-out list, and Alex Example in the people list."""
    (tmp_path / "data").mkdir()
    found = Config(
        data_dir=tmp_path / "data",
        slack_channels=(),
        slack_workspace_url="https://example.slack.com",
        google_docs=(DOC, DOC_2),
        **team_store(tmp_path),
        store_backend="gcs",
        store_producer="fake-producer",
        store_project="fake-project",
        store_send_not_approved="yes",
    )
    save_list(found.data_dir, found.store_bucket, found.store_folder, [])
    people = '[[person]]\nplaceholder = "[Person 1]"\nslack_ids = ["UFAKE00001"]\n'
    people += 'names = ["Alex Example"]\nnicknames = []\n'
    write(found.data_dir / "private" / "people.toml", "not_names = []\n\n" + people)
    return found


def copies(config) -> dict[str, str]:
    folder = config.data_dir / "scrubbed"
    return {
        p.relative_to(folder).as_posix(): p.read_bytes().decode("utf-8")
        for p in folder.rglob("*")
        if p.is_file()
    }


def manifest(config) -> dict:
    return json.loads(copies(config)["manifest.json"])


def why(config, doc_id=DOC) -> str | None:
    """Why this doc's history is held back, or None if it has a copy."""
    held = [h["why"] for h in manifest(config)["held_back"] if h["source"] == docs.HISTORY
            and h["id"] == doc_id]  # fmt: skip
    path = f"documents/history/google-doc_{doc_id}.md"
    assert (path in copies(config)) is not bool(held) and len(held) < 2
    return held[0] if held else None


def sent(config) -> tuple[FakeStore, push_module.Report]:
    store = FakeStore()
    report = push(config, lambda bucket, key: store)
    no_private_values(*store.objects, *(b.decode("utf-8") for b in store.objects.values()))
    no_private_values(report, report.short)
    return store, report


def histories(store: FakeStore) -> list[str]:
    return [name for name in store.objects if "/google-doc-history/" in name]


def no_private_values(*texts: str) -> None:
    for value in PRIVATE:
        assert not any(value in text for text in texts), value


def only_the_history_waits(config) -> push_module.Report:
    """Push, and check that only the history isn't sent, that the report says so, and that
    the push still counts as complete."""
    store, report = sent(config)
    assert not histories(store)
    assert any(f"/google-doc/2026-10-05/{DOC}." in name for name in store.objects)
    line = "Edit histories: 1 held back and not sent."
    assert line in report.splitlines() and line in report.short.splitlines()
    assert report.complete is True
    records = [json.loads(b) for name, b in store.objects.items() if "/pushes/" in name]
    assert [r["complete"] for r in records] == [True]
    assert all(c["source"] != docs.HISTORY for r in records for c in r["copies"])
    return report


# The copy


def test_a_complete_history_is_one_scrubbed_copy_with_every_version_and_its_time(config):
    texts = ("Alex Example wrote\n", "Deleted words é🙂\n", "Final\n")
    add_doc(config.data_dir, title=OLD_TITLE, build=False, when="2026-10-11T09:00:00Z")
    add_doc(config.data_dir, texts, comments=[comment("Looks fine.")])
    report = scrub(config, True)
    assert why(config) is None
    assert copies(config)[HISTORY] == (
        '---\ntitle: "Fake notes"\nsource: google-doc-history\n'
        f"id: {DOC}\nlast_changed: 2026-10-05T11:00:00Z\n"
        "versions: 2026-10-05T09:00:00Z 2026-10-05T10:00:00Z 2026-10-05T11:00:00Z\n---\n\n"
        "[Person 1] wrote\n\n\n[email][phone][meeting link]\n\n"
        "Deleted words é🙂\n\n\n[email][phone][meeting link]\n\nFinal\n"
    )
    no_private_values(*copies(config).values(), report, report.short)
    found = manifest(config)
    assert found["approved_for_release"] is False
    assert "nobody has to read them before upload" in found["note"]
    assert "include deleted text" in found["note"]


def test_a_history_goes_in_its_own_folder_as_not_approved(config):
    add_doc(config.data_dir)
    scrub(config, True)
    store, report = sent(config)
    (name,) = histories(store)
    digest = next(c["sha256"] for c in manifest(config)["copies"] if c["source"] == docs.HISTORY)
    assert name == f"{PREFIX}/google-doc-history/2026-10-05/{DOC}.{digest[:16]}.md"
    assert store.objects[name].decode("utf-8") == copies(config)[HISTORY]
    assert "Edit histories: 1 added." in report.short.splitlines()
    assert "1 copy added, 0 already there." in report.short
    again = push(config, lambda bucket, key: store)
    assert "Edit histories: 1 already there." in again.short.splitlines()
    # The raw log and everything else in the data folder stay where they are.
    assert len([n for n in store.objects if "/pushes/" not in n]) == 2
    assert not any("changelog" in n or "fetch.json" in n for n in store.objects)


def test_the_other_copies_and_flags_are_the_same_with_the_history_made_or_held(config):
    # "Robin" is shared, so it's flagged in the current text and in the old version.
    people = config.data_dir / "private" / "people.toml"
    more = "".join(
        f'\n[[person]]\nplaceholder = "[Person {n}]"\nslack_ids = []\n'
        f'names = ["Robin {last}"]\nnicknames = []\n'
        for n, last in ((2, "Fakeone"), (3, "Faketwo"))
    )
    write(people, people.read_text("utf-8") + more)
    texts = ("Robin and Robin again\n", "Robin stays\n")
    add_doc(config.data_dir, texts, comments=[comment("Robin?")])
    flags = config.data_dir / "private" / "flags.md"
    seen = []
    for fresh in (False, True):
        report = scrub(config, fresh)
        found = copies(config)
        assert (found.pop(HISTORY, None) is not None) is fresh
        listed = json.loads(found.pop("manifest.json"))["copies"]
        others = [c for c in listed if c["source"] != docs.HISTORY]
        seen.append((found, others, flags.read_bytes(), people.read_bytes(), report.short))
    assert seen[0] == seen[1]
    assert "2 copies, 2 flags" in report.short and "history" not in flags.read_text("utf-8")
    assert "held back" not in report.short  # the histories' count isn't a problem to act on
    assert report.histories in report.splitlines()


def test_counts_are_shown_and_never_who_or_why(config):
    assert scrub(config, True).histories == ""  # no Google Docs: nothing
    add_doc(config.data_dir)
    ready = (
        "Edit histories: 1 ready to upload. They're scrubbed automatically, so you don't need "
        "to read them."
    )
    assert scrub(config, True).histories == ready
    add_doc(config.data_dir, changelog_json=None, export_txt="Text\n", doc_id=DOC_2)
    assert scrub(config, True).histories == f"{ready} 1 held back."
    store, report = sent(config)
    assert len(histories(store)) == 1
    assert "Edit histories: 1 added, 1 held back and not sent." in report.short
    assert "the scrub held back were not sent" not in report  # about the copies to read only
    assert scrub(config).histories == "Edit histories: 2 held back."


# Rules 1 and 2: opt-outs, late joiners, and what can't be checked


def slack_text(*messages: tuple[str, str, str]) -> list:
    """A channel read's response, with made-up messages (name, ID, text) after the notice,
    and the usual ones."""
    fixture = Path(__file__).parent / "fixtures" / "slack" / "read_channel.txt"
    head, _, rest = fixture.read_text(encoding="utf-8").partition("\n\n")
    extra = "".join(
        f"=== Message from {name} <fake@example.com> ({user}) at 2026-10-02 12:00:00 CDT ===\n"
        f"Message TS: 179096000{n}.000390\n{text}\n\n"
        for n, (name, user, text) in enumerate(messages)
    )
    inner = {
        "messages": f"{head}\n\n{extra}{rest}",
        "pagination_info": "There are no more messages available.\n",
    }
    return [{"type": "text", "text": json.dumps(inner)}]


JOIN = ("Jordan Join", LATE, f"<@{LATE}|Jordan Join> has joined the channel")


@pytest.fixture
def slack(config, slack_run, slack_response):
    """A saved and built Slack export of #example-channel, with its notice."""
    listed = replace(
        config, slack_channels=("example-channel",), slack_notices=(("example-channel", NOTICED),)
    )

    def run(*messages, when=T0, whole=True, settings=listed) -> Config:
        reads = [("slack_read_channel", {"channel_id": CHANNEL}, slack_text(*messages))]
        if whole:
            where = {"channel_id": CHANNEL, "message_ts": PARENT}
            reads.append(("slack_read_thread", where, slack_response("read_thread.txt")))
        slack_run(settings, when, reads)
        build_slack(settings)
        return settings

    return run


def opted_out_in_config(config, slack):
    opted = replace(config, slack_opted_out=(OPTED_OUT,))
    build_slack(opted)
    return opted


def opted_out_on_the_teams_list(config, slack):
    # Only in the saved list: `config` was read before it was added.
    save_list(config.data_dir, config.store_bucket, config.store_folder, [OPTED_OUT])
    build_slack(replace(config, slack_opted_out=(OPTED_OUT,)))
    return replace(config, slack_opted_out=(OPTED_OUT,))


def a_late_joiner(config, slack):
    return slack(JOIN)


def a_late_joiner_in_a_channel_no_longer_listed(config, slack):
    return replace(slack(JOIN), slack_channels=())


def no_complete_read(config, slack):
    return slack(whole=False)


def an_incomplete_read_after_a_complete_one(config, slack):
    slack()
    return slack(whole=False, when=T0 + timedelta(days=3))


def a_listed_channel_never_read(config, slack):
    notices = (("example-channel", NOTICED), ("other-channel", "C0FAKE002/1790000000.000000"))
    channels = ("example-channel", "other-channel")
    changed = replace(slack(), slack_channels=channels, slack_notices=notices)
    build_slack(changed)
    return changed


def a_notice_newer_than_the_last_complete_read(config, slack):
    newer = f"{CHANNEL}/{int(T0.timestamp()) + 60}.000000"
    changed = replace(slack(), slack_notices=(("example-channel", newer),))
    build_slack(changed)
    return changed


def an_edit_after_the_joins_are_known(config, slack):
    changed = slack()
    first = T0 - timedelta(minutes=59)  # the joins are known up to an hour before T0
    late = log_of(("Final\n",), first=first)
    late_modified = "2026-10-10T11:02:00.000Z"
    add_doc(config.data_dir, when="2026-10-13T09:00:00Z", entries=late, modified=late_modified)
    return changed


NOT_CHECKED = [
    opted_out_in_config,
    opted_out_on_the_teams_list,
    a_late_joiner,
    a_late_joiner_in_a_channel_no_longer_listed,
    no_complete_read,
    an_incomplete_read_after_a_complete_one,
    a_listed_channel_never_read,
    a_notice_newer_than_the_last_complete_read,
    an_edit_after_the_joins_are_known,
]


@pytest.mark.parametrize("world", NOT_CHECKED, ids=lambda world: world.__name__)
def test_must_refuse_every_history_when_someone_opted_out_joined_late_or_we_cant_check(
    config, slack, monkeypatch, world
):
    add_doc(config.data_dir)
    changed = world(config, slack)
    scrub(changed, True)
    # One reason for all of them, which can't show that someone opted out or joined late.
    assert why(changed) == scrub_run.NOT_ALLOWED
    assert not any(w in scrub_run.NOT_ALLOWED for w in ("opt", "join", "person", "someone"))
    assert CURRENT in copies(changed)

    # The push works it out for itself: here the scrub's check is turned off, so there's a copy
    # on the manifest, and it still isn't sent.
    with monkeypatch.context() as m:
        m.setattr(scrub_run, "joins_known_to", lambda *a: datetime.max.replace(tzinfo=UTC))
        scrub(changed, True)
    assert why(changed) is None
    date = "2026-10-10" if world is an_edit_after_the_joins_are_known else "2026-10-05"
    store, report = sent(changed)
    assert not histories(store) and report.complete is True
    assert any(f"/google-doc/{date}/{DOC}." in name for name in store.objects)
    assert "Edit histories: 1 held back and not sent." in report.short


def test_the_saved_team_list_counts_even_if_config_was_read_before_it(config):
    assert scrub_run.joins_known_to(config, True, {}, {}) is not None
    save_list(config.data_dir, config.store_bucket, config.store_folder, [OPTED_OUT])
    assert config.slack_opted_out == ()
    assert scrub_run.joins_known_to(config, True, {}, {}) is None


def test_with_every_check_passed_a_channel_with_a_notice_still_sends_histories(config, slack):
    add_doc(config.data_dir)
    listed = slack()
    scrub(listed, True)
    assert why(listed) is None
    assert len(histories(sent(listed)[0])) == 1


def test_a_later_complete_read_lets_a_held_history_go(config, slack):
    add_doc(config.data_dir)
    slack(whole=False)
    listed = slack(when=T0 + timedelta(days=1))
    scrub(listed, True)
    assert why(listed) is None


@pytest.mark.parametrize("minutes", [60, 59])
def test_a_doc_edited_just_before_or_after_the_joins_are_known(config, slack, minutes):
    at = T0 - timedelta(minutes=minutes)
    modified = at.strftime("%Y-%m-%dT%H:%M:%S.000Z")
    add_doc(config.data_dir, entries=log_of(("Final\n",), first=at), modified=modified)
    scrub(slack(), True)
    assert (why(config) is None) is (minutes == 60)


def test_a_channel_set_to_none_has_no_joins_to_check(config, slack):
    none = replace(
        config, slack_channels=("example-channel",), slack_notices=(("example-channel", "none"),)
    )
    add_doc(config.data_dir)
    scrub(none, True)  # never read
    assert why(none) is None
    slack(JOIN, whole=False, settings=none)
    scrub(none, True)
    assert why(none) is None
    assert len(histories(sent(none)[0])) == 1


def test_must_refuse_every_history_unless_the_list_was_just_fetched(config):
    add_doc(config.data_dir)
    add_doc(config.data_dir, doc_id=DOC_2)
    scrub(config)  # the default
    assert why(config) == why(config, DOC_2) == scrub_run.NOT_ALLOWED


def cant_fetch(lists):
    lists.error = StoreError("Made-up failure.")


def no_list(lists):
    lists.lists = {}


def another_teams_list(lists):
    lists.lists = {"fake-team/_config/opted-out.json": lists.body("other-team", [])}


def unexpected(lists):
    lists.error = RuntimeError("Made-up bug.")


FAILURES = [cant_fetch, no_list, another_teams_list, unexpected]


@pytest.mark.parametrize("fail", FAILURES)
def test_must_refuse_histories_at_the_push_when_the_list_cant_be_fetched(config, team_lists, fail):
    add_doc(config.data_dir)
    scrub(config, refetch(config))
    assert why(config) is None
    asked = len(team_lists.asked)
    fail(team_lists)
    assert refetch(config) is False
    only_the_history_waits(config)
    assert len(team_lists.asked) == asked + 2


@pytest.mark.parametrize("early", [timedelta(0), timedelta(microseconds=1)])
def test_a_list_written_before_the_window_closed_isnt_fresh(config, slack, team_lists, early):
    add_doc(config.data_dir)
    listed = slack()
    scrub(listed, refetch(listed))
    team_lists.written = team_optouts.window_closes(NOTICED) - early
    assert refetch(listed) is (not early)
    store, report = sent(listed)
    assert len(histories(store)) == (0 if early else 1)
    assert ("held back and not sent" in report.short) is bool(early)


def test_a_window_still_open_isnt_fresh(config, team_lists):
    now = int(datetime.now(UTC).timestamp())
    asked = list(team_lists.asked)
    inside = replace(config, slack_notices=(("example-channel", f"{CHANNEL}/{now}.000000"),))
    assert refetch(inside) is False and team_lists.asked == asked


def test_with_no_team_folder_no_list_is_fetched_and_every_history_is_held(config, team_lists):
    add_doc(config.data_dir)
    alone = replace(config, store_bucket="", store_folder="")
    asked = list(team_lists.asked)
    assert refetch(alone) is False and team_lists.asked == asked
    scrub(alone, refetch(alone))
    assert why(alone) == scrub_run.NOT_ALLOWED


def test_must_refuse_the_whole_push_when_the_list_has_someone_new(config, team_lists):
    add_doc(config.data_dir)
    scrub(config, True)
    team_lists.lists = {
        "fake-team/_config/opted-out.json": team_lists.body("fake-team", [OPTED_OUT])
    }
    store, opened = FakeStore(), []
    answered = manifest_digest(config.data_dir)  # as the export does, after a typed push
    with pytest.raises(PushError, match="Nothing was sent") as e:
        push(config, lambda bucket, key: opened.append(1) or store, answered)
    assert not opened and not store.objects and OPTED_OUT not in str(e.value)


def test_must_refuse_to_trust_the_manifest_about_a_history(config, team_lists):
    # A history written into the manifest by hand, when none is allowed: never sent.
    add_doc(config.data_dir)
    scrub(config, True)
    text, listed = copies(config)[HISTORY], manifest(config)["copies"]
    scrub(config)
    found = manifest(config) | {"copies": listed, "held_back": [], "note": "histories: allowed"}
    write(config.data_dir / "scrubbed" / HISTORY, text)
    write(config.data_dir / "scrubbed" / "manifest.json", json.dumps(found))
    cant_fetch(team_lists)
    only_the_history_waits(config)


def test_a_changed_history_copy_stops_the_whole_push(config):
    # The check the doc's other copies have (#147): it must be what a scrub makes now.
    add_doc(config.data_dir)
    scrub(config, True)
    text = copies(config)[HISTORY].replace("Draft", "Edited")
    found = manifest(config)
    entry_ = next(c for c in found["copies"] if c["source"] == docs.HISTORY)
    entry_["sha256"] = push_module.hashlib.sha256(text.encode("utf-8")).hexdigest()
    write(config.data_dir / "scrubbed" / HISTORY, text)
    write(config.data_dir / "scrubbed" / "manifest.json", json.dumps(found))
    with pytest.raises(PushError, match="isn't what a scrub makes"):
        sent(config)


# Rule 3: complete and current


def op(**fields) -> list[list]:
    """A log whose last entry also has this op."""
    return log_of(("One\n", "Two\n"), extra=(fields,))


def shifted(entries, by: int) -> list[list]:
    return [e[:3] + [e[3] + by] + e[4:] for e in entries]


INCOMPLETE = {
    "no changelog": {"changelog_json": None, "export_txt": "Final\n"},
    "only Drive revisions": {"changelog_json": None, "revision-2_txt": "Final\n"},
    "a log that can't be read": {"changelog_json": "not JSON", "export_txt": "Final\n"},
    "a first revision missing": {"entries": shifted(log_of(("One\n", "Two\n")), 1), "last": 3},
    "a log behind the newest revision": {"last": 3},
    "no newest revision listed": {"revisions_json": None},
    "a newest revision over a second older": {"listed": "2026-10-06T08:59:58.999Z"},
    "a newest revision over a second newer": {"listed": "2026-10-06T09:00:01.001Z"},
    "no modified time": {"metadata_json": json.dumps({"id": DOC, "name": "Fake notes"})},
    "text made before the log": {
        "snapshot": [{"ty": "is", "ibi": 1, "s": "Earlier"}],
        # Two edits, so the version with the earlier text has a time of its own.
        "entries": [
            entry({"ty": "is", "ibi": 1, "s": "One\n"}, EDITED, 1),
            entry({"ty": "is", "ibi": 1, "s": "Two\n"}, EDITED + timedelta(minutes=1), 2)[:2]
            + [EDITORS[1], 2, "s1", 2],
        ],
        "last": 2,
    },
    "a replay warning": {"entries": op(ty="is", ibi=99, s="x")},
    "an op that restores an older version": {"entries": op(ty="rvrt", snapshot=[])},
    "an op with no type": {"entries": op(si=1)},
    "a doc with nothing in it": {"entries": [entry({"ty": "as"}, EDITED, 1)]},
    "versions at the same time": {
        "entries": [
            entry({"ty": "is", "ibi": 1, "s": "a" * 200}, EDITED, 1),
            entry({"ty": "ds", "si": 1, "ei": 150}, EDITED, 2),
        ]
    },
}


@pytest.mark.parametrize("name", INCOMPLETE)
def test_must_refuse_a_history_that_isnt_complete_and_current(config, name):
    add_doc(config.data_dir, **INCOMPLETE[name])
    assert complete_history(config.data_dir, DOC) is None
    scrub(config, True)
    if name not in ("a doc with nothing in it", "a log that can't be read"):  # no clean copy
        assert why(config) == scrub_run.NOT_COMPLETE
        assert CURRENT in copies(config)
        only_the_history_waits_or_dates(config)


def only_the_history_waits_or_dates(config) -> None:
    """Like only_the_history_waits(), for a doc whose current copy can have another date."""
    store, report = sent(config)
    assert not histories(store) and "Edit histories: 1 held back and not sent." in report
    assert any("/google-doc/" in name for name in store.objects)


LATER = "2026-10-13T09:00:00Z"
CHANGED = "2026-10-12T10:00:00.000Z"
NO_HISTORY = {"changelog_json": None, "revisions_json": None}
LATER_FETCHES = {
    "changed, with only an export": NO_HISTORY | {"modified": CHANGED, "export_txt": "New\n"},
    "changed, with the same export": NO_HISTORY | {"modified": CHANGED, "export_txt": "Final\n"},
    "changed, with nothing else": NO_HISTORY | {"modified": CHANGED},
    "set back": NO_HISTORY | {"modified": "2026-10-01T09:00:00.000Z"},
    "unchanged, with another export": NO_HISTORY | {"export_txt": "Laid out differently\n"},
    "a Drive revision after the log": {
        "changelog_json": None,
        "modified": CHANGED,
        "revision-2_txt": "Newer\n",
    },
    "a Drive revision made while it was fetched": {
        "changelog_json": None,
        "listed": CHANGED,
        "revision-2_txt": "Newer\n",
    },
    "a newer log that isn't whole": {"last": 9},
    "no modified time": NO_HISTORY | {"metadata_json": "{}"},
}


@pytest.mark.parametrize("name", LATER_FETCHES)
def test_must_refuse_a_log_older_than_what_a_later_fetch_found(config, name):
    add_doc(config.data_dir)
    assert complete_history(config.data_dir, DOC) is not None
    add_doc(config.data_dir, when=LATER, **LATER_FETCHES[name])
    scrub(config, True)
    assert why(config) == scrub_run.NOT_COMPLETE


@pytest.mark.parametrize("listed", ["2026-10-06T08:59:59.000Z", "2026-10-06T09:00:01.000Z"])
def test_drives_times_can_be_up_to_a_second_apart(config, listed):
    # Both times of the one edit, as Drive gives them, at the limit either way.
    add_doc(config.data_dir, listed=listed, export_txt="Final\n")
    scrub(config, True)
    assert why(config) is None
    assert len(histories(sent(config)[0])) == 1
    # A later fetch must still find exactly the same modified time.
    add_doc(config.data_dir, when=LATER, **NO_HISTORY | {"modified": "2026-10-06T09:00:00.001Z"})
    scrub(config, True)
    assert why(config) == scrub_run.NOT_COMPLETE


NO_COMMENTS = {"comments_json": None}


def test_must_refuse_a_history_when_google_refuses_only_the_comments(config):
    add_doc(config.data_dir, **NO_COMMENTS)
    scrub(config, True)
    assert why(config) == scrub_run.NOT_COMPLETE and CURRENT in copies(config)
    only_the_history_waits_or_dates(config)
    # Once a later fetch saves them, though there are none, the history can go.
    add_doc(config.data_dir, when=LATER, **NO_HISTORY)
    scrub(config, True)
    assert why(config) is None


def test_must_refuse_a_history_when_a_later_fetch_couldnt_get_the_comments(config):
    add_doc(config.data_dir)
    scrub(config, True)
    assert why(config) is None
    add_doc(config.data_dir, when=LATER, **NO_HISTORY | NO_COMMENTS)
    only_the_history_waits(config)
    scrub(config, True)
    assert why(config) == scrub_run.NOT_COMPLETE


def test_must_refuse_a_history_while_a_newer_fetch_is_unfinished(config):
    add_doc(config.data_dir)
    raw = document_dir(config.data_dir, google_doc.SOURCE, DOC) / "raw"
    write(raw / "20261001T090000Z" / "metadata.json", "{}")  # an older one doesn't matter
    scrub(config, True)
    assert why(config) is None
    write(raw / LATER.replace("-", "").replace(":", "") / "metadata.json", "{}")  # cut short
    only_the_history_waits(config)
    scrub(config, True)
    assert why(config) == scrub_run.NOT_COMPLETE
    add_doc(config.data_dir, when="2026-10-14T09:00:00Z", **NO_HISTORY)  # the next one finishes
    scrub(config, True)
    assert why(config) is None


@pytest.mark.parametrize("order", [1, -1])
def test_with_two_channels_the_earliest_point_counts(config, monkeypatch, order):
    seconds = int(T0.timestamp())
    held = {"CFAKE1": (seconds, 0), "CFAKE2": (seconds + 600, 0)}
    began = str(seconds + 7200)
    monkeypatch.setattr(
        scrub_run.slack_state,
        "start_points",
        lambda folder: (dict.fromkeys(held, began), {(c, "run"): None for c in held}),
    )
    monkeypatch.setattr(scrub_run.slack_state, "start_time", lambda point: T0 + timedelta(hours=2))
    late = {channel: set() for channel in held}
    ordered = dict(list(held.items())[::order])
    assert scrub_run.joins_known_to(config, True, late, ordered) == T0


def test_a_later_fetch_of_an_unchanged_doc_keeps_its_history(config):
    add_doc(config.data_dir)
    same_moment = "2026-10-06T10:00:00+01:00"
    add_doc(config.data_dir, when=LATER, **NO_HISTORY | {"modified": same_moment})
    scrub(config, True)
    assert why(config) is None


def test_must_refuse_a_doc_the_newest_fetch_couldnt_read(config):
    add_doc(config.data_dir)
    scrub(config, True)
    assert why(config) is None
    refused = {"access.json": json.dumps({"reason": "no access"})}
    save_fetch(config.data_dir, DOC, "20261013T090000Z", LATER, "google-login", refused)
    only_the_history_waits(config)  # saved after the scrub: the push checks again
    scrub(config, True)
    assert why(config) == scrub_run.NOT_COMPLETE
    # Read again, unchanged: the history can go.
    add_doc(config.data_dir, when="2026-10-14T09:00:00Z", **NO_HISTORY)
    scrub(config, True)
    assert why(config) is None


def test_must_refuse_a_doc_with_a_fetch_that_cant_be_read(config):
    add_doc(config.data_dir)
    raw = document_dir(config.data_dir, "google-doc", DOC) / "raw"
    write(raw / "20261013T090000Z" / "fetch.json", "not JSON")
    scrub(config, True)
    assert why(config) == scrub_run.NOT_COMPLETE


def test_must_refuse_a_history_whose_last_version_isnt_the_current_text(config):
    add_doc(config.data_dir)
    (path,) = (config.data_dir / "documents" / "current").glob("google-doc_*.md")
    write(path, path.read_bytes().decode("utf-8").replace("Final", "Other"))
    scrub(config, True)
    assert why(config) == scrub_run.NOT_COMPLETE


def test_only_the_newest_whole_log_is_used_and_ops_that_change_no_text_are_fine(config):
    add_doc(config.data_dir, ("Old log\n",), when="2026-10-11T09:00:00Z", build=False)
    extra = tuple({"ty": ty} for ty in sorted(google_doc.NO_TEXT_OPS | {"as"}))
    suggested = ({"ty": "iss", "ibi": 1, "s": "Maybe ", "sugid": "s1"},)
    add_doc(config.data_dir, entries=log_of(("One\n", "Two\n"), extra=extra + suggested))
    scrub(config, True)
    assert why(config) is None
    text = copies(config)[HISTORY]
    assert "One" in text and "Two" in text
    assert "Old log" not in text and "Maybe" not in text  # suggestions aren't sent


def test_the_last_edit_counts_even_when_it_changed_no_text(config):
    entries = log_of(("One\n",))
    last = EDITED + timedelta(days=2)
    entries.append(entry({"ty": "as"}, last, 2))
    add_doc(config.data_dir, entries=entries)
    kept = [("2026-10-05T09:00:00Z", "One\n")]
    assert complete_history(config.data_dir, DOC) == (kept, last)


# Rule 4: secrets

SECRETS = {"definite": f"key {TOKEN} end", "possible": f"see {RANDOM} here"}


@pytest.mark.parametrize("kind", SECRETS)
@pytest.mark.parametrize("where", ["an old version", "the current text", "the title", "comments"])
def test_must_refuse_a_history_with_a_secret_anywhere_in_its_doc(config, monkeypatch, kind, where):
    secret = SECRETS[kind]
    texts = {
        "an old version": (f"{secret}\n", "Final\n"),
        "the current text": ("One\n", f"{secret}\n"),
    }.get(where, ("One\n", "Final\n"))
    title = secret if where == "the title" else "Fake notes"
    said = [comment(secret)] if where == "comments" else []
    add_doc(config.data_dir, texts, title=title, comments=said)
    report = scrub(config, True)
    assert why(config) == scrub_run.HAS_SECRET
    assert CURRENT in copies(config) and (COMMENTS in copies(config)) is bool(said)
    for value in (TOKEN, RANDOM):
        assert not any(value in text for text in (*copies(config).values(), report))

    # At the push: a history copy made with the check off still isn't sent.
    with monkeypatch.context() as m:
        m.setattr(
            Scrubber, "secrets_found", property(lambda s: 0, lambda s, n: None), raising=False
        )
        scrub(config, True)
    assert why(config) is None
    store, report = sent(config)
    assert not histories(store) and "Edit histories: 1 held back and not sent." in report


# Rule 5: checks


def a_comment_file_that_cant_be_read(config, patch):
    write(document_dir(config.data_dir, "google-doc", DOC) / "events.jsonl", "not JSON\n")


def no_comment_file(config, patch):
    (document_dir(config.data_dir, "google-doc", DOC) / "events.jsonl").unlink()


def comments_that_fail_the_last_check(config, patch):
    patch.setattr(Scrubber, "leftovers", lambda self, text: ["a name"] * ("# Comments" in text))


def current_text_that_fails_the_last_check(config, patch):
    real = Scrubber.leftovers
    patch.setattr(
        Scrubber,
        "leftovers",
        lambda self, text: (
            ["a name"] if "Final" in text and docs.VERSION_MARK not in text else real(self, text)
        ),
    )


def two_clean_copies(config, patch):
    (path,) = (config.data_dir / "documents" / "current").glob("google-doc_*.md")
    write(path.with_name(f"google-doc_old-title_{DOC}.md"), path.read_bytes().decode("utf-8"))


@pytest.mark.parametrize(
    "broken",
    [
        a_comment_file_that_cant_be_read,
        no_comment_file,
        comments_that_fail_the_last_check,
        current_text_that_fails_the_last_check,
        two_clean_copies,
    ],
)
def test_must_refuse_a_history_whose_current_text_or_comments_are_held_back(
    config, monkeypatch, broken
):
    add_doc(config.data_dir, comments=[comment("Looks fine.")])
    scrub(config, True)
    assert why(config) is None
    broken(config, monkeypatch)
    # The doc's other copies fail too, so the whole push stops, as today.
    with pytest.raises(PushError, match="Nothing was sent"):
        sent(config)
    scrub(config, True)
    assert why(config) == scrub_run.NOT_PASSED


def test_must_refuse_a_history_that_fails_the_last_check(config, monkeypatch):
    add_doc(config.data_dir)
    scrub(config, True)
    real = Scrubber.leftovers
    monkeypatch.setattr(
        Scrubber,
        "leftovers",
        lambda self, text: ["a name"] if docs.VERSION_MARK in text else real(self, text),
    )
    only_the_history_waits(config)
    report = scrub(config, True)
    assert why(config) == "the last check found a name"
    assert CURRENT in copies(config) and report.histories == "Edit histories: 1 held back."


# Rule 6: size


@pytest.mark.parametrize("count", [100, 101])
def test_must_refuse_more_than_100_versions(config, monkeypatch, count):
    last = EDITED + timedelta(hours=count)
    modified = last.strftime("%Y-%m-%dT%H:%M:%S.000Z")
    texts = [f"Text number {n}\n" for n in range(count)]
    add_doc(config.data_dir, texts, modified=modified)
    scrub(config, True)
    if count == 101:
        assert why(config) == scrub_run.TOO_BIG
        return
    assert why(config) is None
    copy = copies(config)[HISTORY]
    assert copy.count(docs.VERSION_END) == 99 and "number 0\n" in copy and "number 99\n" in copy
    monkeypatch.setattr(docs, "MAX_VERSIONS", 99)
    store, report = sent(config)
    assert not histories(store) and "Edit histories: 1 held back and not sent." in report


@pytest.mark.parametrize("over", [0, 1])
def test_must_refuse_more_than_5_mb_of_version_text(config, monkeypatch, over):
    # Counted as UTF-8 bytes, over every version: é is two.
    add_doc(config.data_dir)
    (path,) = (config.data_dir / "documents" / "current").glob("google-doc_*.md")
    big = "é" * ((5_000_000 - 6) // 2) + "x" * over
    versions = [("2026-10-05T09:00:00Z", big), ("2026-10-05T10:00:00Z", "Final\n")]
    monkeypatch.setattr(scrub_run, "complete_history", lambda data, doc: (versions, EDITED))
    people = People([Person("[Person 1]", [], ["Alex Example"], [])])
    source = Source(docs.HISTORY, DOC, path, HISTORY)
    forever = datetime.max.replace(tzinfo=UTC)
    text, held = history_text(
        source, config.data_dir, forever, people, Scrubber(people), set(), {DOC: []}
    )
    assert held == (scrub_run.TOO_BIG if over else None)
    if not over:
        assert big in text  # whole, never cut short


@pytest.mark.parametrize("limit", [27, 28])
def test_the_size_limit_holds_at_the_scrub_and_the_push(config, monkeypatch, limit):
    add_doc(config.data_dir)  # 22 and 6 bytes
    scrub(config, True)
    monkeypatch.setattr(docs, "MAX_HISTORY_BYTES", limit)
    if limit == 27:
        only_the_history_waits(config)
    else:
        assert len(histories(sent(config)[0])) == 1
    scrub(config, True)
    assert why(config) == (scrub_run.TOO_BIG if limit == 27 else None)


# Rule 7: only docs listed or approved now


def decide(config, decision: str) -> None:
    row = {"key": f"google:{DOC}", "decision": decision, "at": FETCHED, "answer": "x"}
    with (config.path.parent / "approvals.jsonl").open("a", encoding="utf-8") as f:
        f.write(json.dumps(row) + "\n")


@pytest.mark.parametrize("decision", [None, "skipped", "withdrawn", "approved"])
def test_must_refuse_a_history_of_a_doc_not_listed_or_approved_now(config, decision):
    unlisted = replace(config, google_docs=())
    add_doc(config.data_dir)
    if decision:
        decide(unlisted, decision)
    report = scrub(unlisted, True)
    assert (HISTORY in copies(unlisted)) is (decision == "approved")
    assert bool(report.histories) is (decision == "approved")
    if decision == "approved":
        decide(unlisted, "withdrawn")  # between the scrub and the push
        with pytest.raises(PushError, match="isn't listed in config.toml or approved"):
            sent(unlisted)


def test_a_doc_withdrawn_mid_push_stops_before_its_history(config):
    unlisted = replace(config, google_docs=())
    add_doc(config.data_dir)
    decide(unlisted, "approved")
    scrub(unlisted, True)

    class Withdraws(FakeStore):
        def add(self, name, data, content_type):
            added = super().add(name, data, content_type)
            if "/google-doc/" in name:
                decide(unlisted, "withdrawn")
            return added

    store = Withdraws()
    with pytest.raises(PushError, match="1 copy\\(ies\\) were added before it stopped"):
        push(unlisted, lambda bucket, key: store)
    assert len(store.sent) == 1 and not histories(store)


def test_a_history_is_checked_again_just_before_its_own_upload(config):
    # still_opted_in() on its own, as the push calls it before each add.
    unlisted = replace(config, google_docs=())
    entry_ = {"source": docs.HISTORY, "id": DOC}
    assert push_module.still_opted_in(unlisted, entry_) is False
    decide(unlisted, "approved")
    assert push_module.still_opted_in(unlisted, entry_) is True


# A doc's own text can't forge a version


def forged_cases() -> dict[str, tuple[str, ...]]:
    return {
        "the whole separator": (f"One{docs.VERSION_END}Forged\n", "Final\n"),
        "the mark on its own": (f"One {docs.VERSION_MARK}\n", "Final\n"),
        # With the real separator after it, this would move the boundary.
        "the mark at the end": (f"One\n\n{docs.VERSION_MARK}", "Final\n"),
        "in the last version": ("One\n", f"{docs.VERSION_MARK}\nFinal\n"),
        # Only the scrub turns this into the mark.
        "made by the scrub": ("a@fake-mail.example[phone][meeting link]\n", "Final\n"),
    }


@pytest.mark.parametrize("name", forged_cases())
def test_must_refuse_text_that_could_forge_or_move_a_version(config, name):
    add_doc(config.data_dir, forged_cases()[name])
    scrub(config, True)
    assert why(config) == scrub_run.NOT_APART
    assert CURRENT in copies(config)


def test_the_mark_is_refused_before_the_text_is_scrubbed_too():
    versions = [("2026-10-05T09:00:00Z", "One"), ("2026-10-05T10:00:00Z", docs.VERSION_MARK)]
    assert docs.history_copy(DOC, "Fake notes", versions) is None
    assert docs.history_copy(DOC, "Fake notes", versions[:1]) is not None


def test_text_that_looks_like_a_header_stays_inside_its_version(config):
    fake = "---\nsource: google-doc\nversions: 2020-01-01T00:00:00Z\n---\n"
    add_doc(config.data_dir, (fake, "\n\nFinal\n"), title='T"\n---\nid: other')
    scrub(config, True)
    assert why(config) is None
    header = docs.split(copies(config)[HISTORY])
    assert docs.names_itself(header, docs.HISTORY, DOC)
    assert dict(header.lines)["versions"] == "2026-10-05T09:00:00Z 2026-10-05T10:00:00Z"
    assert header.body[1:].split(docs.VERSION_END) == [fake, "\n\nFinal\n"]
    assert len(histories(sent(config)[0])) == 1


def test_names_that_match_the_headers_words_dont_stop_a_history(config):
    people = config.data_dir / "private" / "people.toml"
    text = people.read_text("utf-8").replace("nicknames = []", 'nicknames = ["versions", "T"]')
    write(people, text)
    add_doc(config.data_dir)
    scrub(config, True)
    assert why(config) is None
    assert len(histories(sent(config)[0])) == 1


def test_windows_line_endings_and_other_letters_are_kept(config):
    texts = ("一\r\n二 三\n", "Ω final\n")
    add_doc(config.data_dir, texts)
    scrub(config, True)
    header = docs.split(copies(config)[HISTORY])
    assert header.body[1:].split(docs.VERSION_END) == list(texts)


# Old manifests and the scrub's own folders


def test_a_manifest_from_before_histories_still_pushes_the_same(config):
    add_doc(config.data_dir)
    scrub(config)
    found = manifest(config)
    found["held_back"] = []
    write(config.data_dir / "scrubbed" / "manifest.json", json.dumps(found))
    store, report = sent(config)
    assert len([n for n in store.objects if "/pushes/" not in n]) == 1
    assert "Edit histories" not in report and "Edit histories" not in report.short
    assert "1 copy added, 0 already there." in report.short


def test_the_next_scrub_replaces_a_history_and_what_a_cut_short_run_left(config):
    add_doc(config.data_dir)
    scrub(config, True)
    write(config.data_dir / "scrubbed" / "documents" / "history" / ".writing-fake", "cut short")
    scrub(config)
    assert not any("/history/" in path for path in copies(config))


def test_without_joins_known_a_history_is_never_made(config):
    add_doc(config.data_dir)
    (source,) = [s for s in scrub_run.sources(config)[0] if s.kind == docs.HISTORY]
    people = People()
    made = make_copy(source, config.data_dir, people, Scrubber(people), set(), {DOC: []})
    assert made == (None, scrub_run.NOT_ALLOWED, [], 0)


# By hand, and in the export


@pytest.fixture
def typed(config, no_real_config) -> Path:
    """config.toml, where load_config() looks in a test, for commands run by hand."""
    home = no_real_config.parent
    home.mkdir(parents=True, exist_ok=True)
    key = config.path.with_name("store-key.json")
    (home / key.name).write_bytes(key.read_bytes())
    write(
        no_real_config,
        f"[local]\ndata_dir = {json.dumps(config.data_dir.as_posix())}\n\n"
        '[sources]\nslack_workspace_url = "https://example.slack.com"\n'
        f'slack_channels = []\ngoogle_docs = ["{DOC}"]\n\n'
        '[store]\nbackend = "gcs"\nbucket = "fake-bucket"\nfolder = "fake-team"\n'
        'producer = "fake-producer"\nproject = "fake-project"\nsend_not_approved = "yes"\n',
    )
    return no_real_config


def test_a_scrub_by_hand_makes_histories_only_with_the_newest_list(
    config, typed, team_lists, capsys
):
    add_doc(config.data_dir)
    assert cli.main(["scrub"]) == 0
    assert team_lists.asked == [("fake-bucket", "fake-team/_config/opted-out.json")]
    assert why(config) is None
    assert "Edit histories: 1 ready to upload." in capsys.readouterr().out
    cant_fetch(team_lists)
    assert cli.main(["scrub"]) == 0
    assert why(config) == scrub_run.NOT_ALLOWED and CURRENT in copies(config)
    out = capsys.readouterr().out
    assert "Edit histories: 1 held back." in out and "Made-up failure" not in out


def test_a_scrub_by_hand_never_makes_a_missing_data_folder(config, typed, team_lists, capsys):
    config.data_dir.rename(config.data_dir.with_name("moved"))
    assert cli.main(["scrub"]) == 1
    assert "The data folder doesn't exist yet" in capsys.readouterr().err
    assert not config.data_dir.exists() and not team_lists.asked


def test_a_scrub_by_hand_reads_config_again_after_the_list(config, typed, team_lists, capsys):
    add_doc(config.data_dir)
    team_lists.lists = {
        "fake-team/_config/opted-out.json": team_lists.body("fake-team", [OPTED_OUT])
    }
    (config.data_dir / "slack" / "store" / CHANNEL).mkdir(parents=True)
    write(config.data_dir / "slack" / "store" / CHANNEL / "messages.jsonl", "")
    write(typed, typed.read_text("utf-8").replace(
        "slack_channels = []", f'slack_channels = []\nslack_notices = {{ {CHANNEL} = "none" }}'
    ))  # fmt: skip
    assert cli.main(["scrub"]) == 1  # a build has to leave them out first
    said = capsys.readouterr()
    assert "has changed since the last build" in said.err and OPTED_OUT not in said.err


def test_a_push_by_hand_follows_the_same_rules(config, typed, team_lists, capsys, monkeypatch):
    add_doc(config.data_dir)
    assert cli.main(["scrub"]) == 0
    store = FakeStore()
    monkeypatch.setattr(push_module, "open_gcs", lambda bucket, key: store)
    cant_fetch(team_lists)
    assert cli.main(["push"]) == 0
    assert not histories(store) and store.objects
    assert "Edit histories: 1 held back and not sent." in capsys.readouterr().out
    team_lists.error = None
    assert cli.main(["push"]) == 0
    assert len(histories(store)) == 1


@pytest.fixture
def exporting(config, typed, monkeypatch):
    """The export's real scrub, push and list fetches, with everything before them done. Its
    questions are answered by `answer`, which can also change things first."""
    monkeypatch.setattr(export, "by_a_person", lambda: True)
    monkeypatch.setattr(export.check, "state_items", lambda: [])
    monkeypatch.setattr(export, "claude_command", lambda: ["/fake/claude"])
    monkeypatch.setattr(export, "exported_since_push", lambda data: True)
    monkeypatch.setattr(export, "drop_typed_ahead", lambda: None)
    monkeypatch.setattr(export.history, "clean", lambda ask, say, data=None: 0)
    store = FakeStore()
    monkeypatch.setattr(push_module, "open_gcs", lambda bucket, key: store)

    def run(rounds=lambda: None, answer=lambda: None) -> tuple[int, list[str], FakeStore]:
        said: list[str] = []
        monkeypatch.setattr(export, "rounds", lambda *args: rounds())

        def ask(question):
            said.append(question)
            answer()
            return "push"

        code = export.run(ask=ask, say=lambda text: said.append(str(text)), claude=None)
        no_private_values(*said)
        return code, said, store

    return run


ASKED = "Have you read the copies? Type push to upload them, or Enter to stop: "


def test_the_export_shows_the_count_before_the_question_and_sends_the_history(
    config, exporting, team_lists
):
    add_doc(config.data_dir)
    code, said, store = exporting()
    assert code == 0 and len(histories(store)) == 1
    at = said.index(ASKED)
    assert said[at - 1] == (
        "Edit histories: 1 ready to upload. They're scrubbed automatically, so you don't need "
        "to read them."
    )
    assert "Edit histories" not in "".join(said[: at - 1])
    assert len(team_lists.asked) == 3  # the checks, before the scrub, and after push


def test_the_export_with_no_google_docs_says_nothing_about_histories(exporting):
    code, said, _ = exporting()
    assert code == 0 and not any("Edit histories" in s for s in said)


@pytest.mark.parametrize("fail", FAILURES)
def test_the_export_holds_histories_when_the_fetch_before_the_scrub_fails(
    config, exporting, team_lists, fail
):
    add_doc(config.data_dir)

    def works_again():
        team_lists.error = team_lists.lists = None

    code, said, store = exporting(rounds=lambda: fail(team_lists), answer=works_again)
    assert code == 0 and said[said.index(ASKED) - 1] == "Edit histories: 1 held back."
    assert store.objects and not histories(store)
    assert any("Edit histories: 1 held back and not sent." in s for s in said)


@pytest.mark.parametrize("fail", FAILURES)
def test_the_export_sends_no_histories_when_the_fetch_after_push_fails(
    config, exporting, team_lists, fail
):
    add_doc(config.data_dir)
    code, said, store = exporting(answer=lambda: fail(team_lists))
    assert code == 0 and store.objects and not histories(store)
    assert any("Edit histories: 1 held back and not sent." in s for s in said)
    assert "\n== Claude's session history ==" in said  # still offered: the push went well


def someone_new(team_lists):
    body = team_lists.body("fake-team", [OPTED_OUT])
    team_lists.lists = {"fake-team/_config/opted-out.json": body}


def test_the_export_stops_and_sends_nothing_when_the_list_grows_after_push(
    config, exporting, team_lists
):
    add_doc(config.data_dir)
    code, said, store = exporting(answer=lambda: someone_new(team_lists))
    assert code == 1 and not store.objects
    assert "Nothing was sent" in said[-1] and not any(OPTED_OUT in s for s in said)


def test_the_export_rebuilds_and_holds_histories_when_the_list_grows_before_the_scrub(
    config, exporting, team_lists, monkeypatch
):
    add_doc(config.data_dir)
    built = []
    real = export.slack_export.build
    monkeypatch.setattr(
        export.slack_export, "build", lambda c: built.append(c.slack_opted_out) or real(c)
    )
    code, said, store = exporting(rounds=lambda: someone_new(team_lists))
    assert code == 0 and built == [(OPTED_OUT,)]  # read again after the fetch
    assert said[said.index(ASKED) - 1] == "Edit histories: 1 held back."
    assert store.objects and not histories(store)
    assert not any(OPTED_OUT in s for s in said)
    saved = json.loads(team_opted_out_path(config.data_dir).read_text("utf-8"))
    assert saved["slack_opted_out"] == [OPTED_OUT] == list(load_config().slack_opted_out)


def test_refetch_uses_the_same_checks_as_an_exports_start(config, monkeypatch):
    def refuses(config, closes, fetch=None):
        raise ListError("Made-up refusal.")

    monkeypatch.setattr(team_optouts, "fetch_list", refuses)
    assert refetch(config) is False


def test_the_exact_time_of_the_last_edit_is_used(config):
    add_doc(config.data_dir)
    versions, edited = complete_history(config.data_dir, DOC)
    assert edited == exact(MODIFIED) and len(versions) == 2  # later than the log's last edit
    earlier = "2026-10-05T09:59:59.500Z"  # than the log's last edit, so that's used
    add_doc(config.data_dir, doc_id=DOC_2, modified=earlier)
    assert complete_history(config.data_dir, DOC_2)[1] == exact("2026-10-05T10:00:00Z")
