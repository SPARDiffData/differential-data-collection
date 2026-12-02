"""`diffdata export` (#128, revision 2): one command after day 7. Claude Code, the review,
Google, the scrub, the push and clean-history are all stubbed: CI never runs real Claude or
Slack. Synthetic data only."""

import json
import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from conftest import team_store

from diffdata import cli
from diffdata.common import export
from diffdata.common.config import Config
from diffdata.common.history import clean as real_clean
from diffdata.consent.review import run_review as real_run_review
from diffdata.discover import slack_inbox
from diffdata.discover.slack_inbox import begin, open_run
from diffdata.store import push as store_push

CLAUDE = "/fake/bin/claude"
A, B, C = (f"FAKE-doc-id-000000000000{n}" for n in (1, 2, 3))
real_claude_command = export.claude_command


def a_config(tmp_path: Path, **changes) -> Config:
    settings = {
        "data_dir": tmp_path / "data",
        "slack_channels": ("example-channel",),
        "slack_notices": (("example-channel", "none"),),
        "slack_workspace_url": "https://example.slack.com",
    }
    return Config(**(settings | changes))


def write_run(
    data: Path, test: bool, why: str = "built", at: datetime | None = None, saved: bool = True
) -> None:
    """A closed export run, as /slack-export's build leaves it in slack/runs/, with one result
    the hook saved in the inbox unless `saved` is False."""
    at = at or datetime.now(UTC)
    run_id = f"{at:%Y%m%dT%H%M%S}{'-test' if test else ''}Z"
    run = {
        "run_id": run_id,
        "started_at": slack_inbox.utc_iso(at),
        "closed_at": slack_inbox.utc_iso(at + timedelta(seconds=1)),
        "closed_why": why,
        "test": test,
        "channels": {},
    }
    folder = slack_inbox.slack_dir(data) / "runs"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{run_id}.json").write_text(json.dumps(run), encoding="utf-8")
    if saved:
        inbox = slack_inbox.inbox_dir(data) / "C0FAKE001" / run_id
        inbox.mkdir(parents=True, exist_ok=True)
        (inbox / "slack_read_channel-fake.json").write_text("{}")


def write_push(data: Path, at: datetime, complete: bool = True) -> None:
    folder = data / store_push.LOCAL_PUSHES
    folder.mkdir(parents=True, exist_ok=True)
    record = {"pushed_at": slack_inbox.utc_iso(at), "complete": complete}
    (folder / f"{at:%Y-%m-%dT%H-%M-%SZ}-fake.json").write_text(json.dumps(record))


class World:
    """Everything `diffdata export` calls, faked. Tests change the fields."""

    def __init__(self, config: Config, answers: list[str]):
        self.config = config
        self.data = config.data_dir
        self.answers = list(answers)
        self.asked: list[str] = []
        self.said: list[str] = []
        self.calls: list[str] = []  # each step, in order
        self.claude_argv: list[list[str]] = []
        self.builds_test = True  # whether a test run's build finishes
        self.builds_export = True
        self.hook_saves = True  # whether the save hook saved anything in Claude's run
        self.approved: set[str] = set()  # canvases approved at review
        self.approve_at_review: list[set[str]] = []  # approved by each review, in turn
        self.read: set[str] = set()  # canvases with saved reads
        self.docs: list[str] = []
        self.fetched: set[str] = set()  # docs whose newest fetch holds them
        self.picks: list[set[str]] = []  # picked at each sign-in, in turn; else all shown
        self.shown: list[list[str]] = []  # the IDs each sign-in's picker got
        self.asked_for: list[set[str]] = []  # the docs each fetch was told to fetch
        self.limit_to_picked = False  # whether an unpicked doc's fetch says "not found"
        self.scrubbed_fresh: list[bool] = []  # whether each scrub got a fresh opt-out list
        self.complete = True
        self.pushed_with: list[str | None] = []
        self.last_message: str | None = None  # from the Stop hook's mark (#163)
        self.home = config.data_dir.parent / "home-diffdata"  # stands in for ~/.diffdata/

    def ask(self, question: str) -> str:
        self.asked.append(question)
        if not self.answers:
            raise EOFError
        return self.answers.pop(0)

    def say(self, text: str) -> None:
        self.said.append(str(text))

    def claude(self, argv: list[str]) -> str | None:
        self.claude_argv.append(argv)
        test = argv[-1].endswith("test")
        self.calls.append("claude test" if test else "claude")
        if (self.builds_test if test else self.builds_export) and argv[-1].startswith("/"):
            write_run(self.data, test, saved=self.hook_saves)
            if not test:
                self.read |= self.approved
        return self.last_message

    def review(self, config, *rest, **options) -> int:
        assert not rest, "the review gets no answer and no streams from export"
        assert options == {"under_export": True}, "only the flag that drops the hand-run steps"
        self.calls.append("review")
        if self.approve_at_review:
            self.approved |= self.approve_at_review.pop(0)
        return 0

    def scrub(self, config, fresh) -> str:
        self.calls.append("scrub")
        self.scrubbed_fresh.append(fresh)
        folder = self.data / "scrubbed"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "manifest.json").write_text(f'{{"scrub": {len(self.calls)}}}')
        return "Scrubbed 2 copies."

    def push(self, config, answered=None):
        self.calls.append("push")
        self.pushed_with.append(answered)
        report = store_push.Report("2 scrubbed copy(ies) added to the store.")
        report.complete = self.complete
        return report

    def clean(self, ask, say, data=None) -> int:
        self.calls.append("clean-history")
        return 0


@pytest.fixture
def world(tmp_path, monkeypatch):
    def make(answers=(), **changes) -> World:
        w = World(a_config(tmp_path, **changes), list(answers))
        w.data.mkdir(parents=True, exist_ok=True)
        monkeypatch.setattr(export, "by_a_person", lambda: True)
        monkeypatch.setattr(export, "load_config", lambda: w.config)
        monkeypatch.setattr(export.check, "state_items", lambda: [])
        monkeypatch.setattr(export, "claude_command", lambda: [CLAUDE])
        monkeypatch.setattr(export.review, "run_review", w.review)
        monkeypatch.setattr(export.approvals, "approved_canvases", lambda c: sorted(w.approved))
        monkeypatch.setattr(export.references, "canvases_read", lambda d: set(w.read))
        monkeypatch.setattr(
            export.google_fetch,
            "to_fetch",
            lambda c: export.google_fetch.Wanted([(d, "E") for d in w.docs], True, frozenset()),
        )
        monkeypatch.setattr(
            export.google_fetch, "newest_is_read", lambda data, doc: doc in w.fetched
        )

        def sign_in(docs):
            w.calls.append("google sign-in")
            w.shown.append(list(docs))
            picked = w.picks.pop(0) if w.picks else set(docs)
            return export.google_signin.SignedIn(frozenset(docs), frozenset(picked), 0, w.home)

        def collect(config, only, outcomes, picked, problems):
            w.calls.append("google fetch")
            w.asked_for.append(set(only))
            for doc in only:
                if w.limit_to_picked and not picked(doc):
                    outcomes[doc] = export.google_fetch.NOT_FOUND
                    w.fetched.discard(doc)
                    continue
                outcomes[doc] = export.google_fetch.NEW
                w.fetched.add(doc)
                write_doc_copy(w.data, doc)  # where the real fetch's build leaves one
            return "Fetched."

        w.home.mkdir(parents=True, exist_ok=True)
        (w.home / export.google_signin.CLIENT_FILE).write_text("{}")
        monkeypatch.setattr(export.google_signin, "signin_home", lambda: w.home)

        monkeypatch.setattr(export.google_signin, "sign_in", sign_in)
        monkeypatch.setattr(export.google_fetch, "collect", collect)
        monkeypatch.setattr(export.scrub_run, "saved_left_out", lambda c: ({}, {}, "stamp"))
        monkeypatch.setattr(export.slack_inbox, "applied_stamp", lambda d: "stamp")
        monkeypatch.setattr(export.scrub_run, "scrub", w.scrub)
        monkeypatch.setattr(export.store_push, "push", w.push)
        monkeypatch.setattr(export.history, "clean", w.clean)
        return w

    return make


def write_doc_copy(data: Path, doc: str) -> None:
    folder = data / "documents" / "current"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"google-doc_Fake title_{doc}.md").write_text("Made-up text.\n")


def results(w: World) -> str:
    """What the last lines of the Google step said."""
    return "\n".join(w.said[next(i for i, s in enumerate(w.said) if "On this export:" in s) :])


def run(w: World) -> int:
    return export.run(ask=w.ask, say=w.say, claude=w.claude)


# The whole run


def test_one_command_runs_every_step_in_order(world):
    w = world(["y", "push"])
    assert run(w) == 0
    assert w.calls == [
        "claude test",
        "claude",
        "review",
        "scrub",
        "push",
        "clean-history",
    ]
    assert [argv[-1] for argv in w.claude_argv] == ["/slack-export test", "/slack-export"]
    # Before each start: how to come back, and which account to sign in with.
    assert sum("type /exit" in s and "same Claude account" in s for s in w.said) == 2
    assert sum("it closes and you come back here" in s for s in w.said) == 2


def test_the_review_starts_by_itself_with_no_question_first(world):
    w = world(["y", "push"])
    run(w)
    review_at = w.calls.index("review")
    # Two questions only: the export, then the push. None before the review.
    assert len(w.asked) == 2 and "Export now?" in w.asked[0]
    assert w.calls[review_at - 1] == "claude"


def test_a_failed_test_run_stops_before_the_export(world):
    w = world([""])
    w.builds_test = False
    assert run(w) == 1
    assert w.calls == ["claude test"]
    assert w.asked == [export.history.OFFER_ASK]  # only the clean-history offer (#161)
    assert any("The test run didn't finish" in s for s in w.said)


def test_no_to_export_now_stops_with_nothing_more_read(world):
    w = world(["n"])
    assert run(w) == 0
    assert w.calls == ["claude test"]


def test_a_failed_export_stops_before_the_review(world):
    w = world(["y", ""])
    w.builds_export = False
    assert run(w) == 1
    assert w.calls == ["claude test", "claude"]


def test_an_earlier_test_runs_build_doesnt_count_as_this_ones(world):
    w = world(["y"])
    w.answers = [""]
    write_run(w.data, test=True, at=datetime.now(UTC) - timedelta(hours=1))
    w.builds_test = False
    assert run(w) == 1
    assert w.calls == ["claude test"]


# Rounds


def test_approved_canvases_get_another_export_then_another_review(world):
    w = world(["y", "", "push"])
    w.approve_at_review = [{"F0FAKE001"}]
    assert run(w) == 0
    assert w.calls == [
        "claude test",
        "claude",
        "review",
        "claude",
        "review",
        "scrub",
        "push",
        "clean-history",
    ]


def test_google_docs_are_signed_in_and_fetched_once_after_the_review(world):
    w = world(["y", "", "push"])
    w.docs = ["FAKE-doc-id-0000000000001"]
    assert run(w) == 0
    assert w.calls[2:6] == ["review", "google sign-in", "google fetch", "scrub"]
    assert w.calls.count("google fetch") == 1


def test_docs_fetched_before_skip_the_sign_in(world):
    w = world(["y", "", "push"])
    w.docs = ["FAKE-doc-id-0000000000001"]
    w.fetched = set(w.docs)
    run(w)
    assert "google sign-in" not in w.calls and "google fetch" in w.calls


def test_stop_in_the_rounds_ends_the_rounds_and_goes_on_to_the_scrub(world):
    # #165: stop means no more rounds, not the end of the export.
    w = world(["y", "stop", "push"])
    w.approve_at_review = [{"F0FAKE001"}]
    assert run(w) == 0
    assert w.calls == ["claude test", "claude", "review", "scrub", "push", "clean-history"]
    assert any("No more rounds. Next: the scrub" in s for s in w.said)


def test_must_refuse_165_2_stop_collects_nothing_more_and_push_still_needs_its_word(world):
    # Nothing is collected after stop: no Claude, no sign-in, no fetch, no more review.
    w = world(["y", "stop", ""])
    w.approve_at_review = [{"F0FAKE001"}]
    w.docs = ["FAKE-doc-id-0000000000001"]
    assert run(w) == 0
    assert w.calls == ["claude test", "claude", "review", "scrub"]
    assert "push" not in w.calls and any("Nothing was sent" in s for s in w.said)
    assert "Never fetched, so not scrubbed or pushed: 1." in results(w)


def test_must_refuse_165_2_a_push_after_stop_is_for_the_manifest_read(world):
    w = world(["y", "stop", "push"])
    w.approve_at_review = [{"F0FAKE001"}]
    run(w)
    assert w.pushed_with == [store_push.manifest_digest(w.data)] and w.pushed_with[0]


# #165: no Google client, or a sign-in or fetch that fails: the export goes on without them


def test_without_a_google_client_the_docs_are_skipped_and_the_export_goes_on(world):
    w = world(["y", "push"])
    w.docs = ["FAKE-doc-id-0000000000001"]
    (w.home / export.google_signin.CLIENT_FILE).unlink()
    assert run(w) == 0
    assert w.calls == ["claude test", "claude", "review", "scrub", "push", "clean-history"]
    text = "\n".join(w.said)
    assert "because your team file has no Google client. Ask the project team" in text
    assert "Never fetched, so not scrubbed or pushed: 1." in results(w)
    assert "google-client.json" not in text  # the producer's step is to ask, not to find files


def test_without_a_google_client_the_canvases_still_get_their_round(world):
    w = world(["y", "", "push"])
    w.docs = ["FAKE-doc-id-0000000000001"]
    w.approve_at_review = [{"F0FAKE001"}]
    (w.home / export.google_signin.CLIENT_FILE).unlink()
    assert run(w) == 0
    assert w.calls[2:6] == ["review", "claude", "review", "scrub"]
    assert "google sign-in" not in w.calls and "google fetch" not in w.calls
    assert "collect 1 approved canvas(es)" in w.asked[1]


def test_must_refuse_165_1_a_doc_not_fetched_is_never_scrubbed_or_counted(world):
    # Without the client check, the fetch runs, leaves a clean copy, and the scrub takes it.
    w = world(["y", "push"])
    doc = "FAKE-doc-id-0000000000001"
    w.docs = [doc]
    w.config = a_config(w.data.parent, google_docs=(doc,))
    (w.home / export.google_signin.CLIENT_FILE).unlink()
    assert run(w) == 0
    assert "google fetch" not in w.calls and not w.fetched
    found, _ = export.scrub_run.sources(w.config)
    assert not [s for s in found if s.kind.startswith("google-doc")]
    assert not any("Fetched" in s for s in w.said)
    assert "Never fetched, so not scrubbed or pushed: 1." in results(w)


def test_a_failed_google_sign_in_is_said_and_the_export_goes_on(world, monkeypatch):
    w = world(["y", "", "push"])
    w.docs = ["FAKE-doc-id-0000000000001"]

    def sign_in(docs):
        w.calls.append("google sign-in")
        raise export.google_signin.SignInError("No answer from the sign-in page: it timed out.")

    monkeypatch.setattr(export.google_signin, "sign_in", sign_in)
    assert run(w) == 0
    assert w.calls[2:6] == ["review", "google sign-in", "scrub", "push"]
    assert "google fetch" not in w.calls and "push" in w.calls
    text = "\n".join(w.said)
    assert "it timed out" in text and "goes on without the docs" in text
    assert "Never fetched, so not scrubbed or pushed: 1." in results(w)


def test_a_fetch_that_fails_twice_is_said_and_the_export_goes_on(world, monkeypatch):
    w = world(["y", "", "push"])
    w.docs = ["FAKE-doc-id-0000000000001"]

    def collect(config, only, outcomes, picked, problems):
        w.calls.append("google fetch")
        raise export.google_signin.SignInError("Google didn't accept the sign-in.")

    monkeypatch.setattr(export.google_fetch, "collect", collect)
    assert run(w) == 0
    assert w.calls.count("google fetch") == 2  # once more after a new sign-in, then on
    assert "scrub" in w.calls and "push" in w.calls
    assert "Never fetched, so not scrubbed or pushed: 1." in results(w)


def test_a_network_error_in_the_google_step_shows_only_its_type(world, monkeypatch):
    w = world(["y", "", "push"])
    w.docs = ["FAKE-doc-id-0000000000001"]

    def sign_in(docs):
        raise OSError("/made/up/path/FAKE-doc-id-0000000000001")

    monkeypatch.setattr(export.google_signin, "sign_in", sign_in)
    assert run(w) == 0
    text = "\n".join(w.said)
    assert "The Google step stopped on OSError" in text and "/made/up/path" not in text
    assert "scrub" in w.calls


def test_a_folder_that_cant_hold_a_sign_in_skips_the_docs_and_goes_on(world, monkeypatch):
    def refused():
        raise export.google_signin.SignInError("That folder is synced, so it can't be kept there.")

    w = world(["y", "push"])
    w.docs = ["FAKE-doc-id-0000000000001"]
    monkeypatch.setattr(export.google_signin, "signin_home", refused)
    assert run(w) == 0
    assert "google sign-in" not in w.calls and "scrub" in w.calls
    assert any("synced" in s for s in w.said)


def test_fetched_docs_dont_show_as_not_fetched(world):
    w = world(["y", "", "push"])
    w.docs = ["FAKE-doc-id-0000000000001"]
    assert run(w) == 0
    assert "read: 1" in results(w) and "Not read on this export" not in results(w)


def test_a_canvas_the_last_run_couldnt_read_gets_no_new_round(world, monkeypatch):
    # #179: a new round would fail on it the same way. The next export tries it again.
    w = world(["y", "", "push"])
    w.approve_at_review = [{"F0FAKE001", "F0FAKE002"}]
    unreadable = {"F0FAKE001"}
    monkeypatch.setattr(export.slack_inbox, "unreadable_after_last_build", lambda d: unreadable)
    assert run(w) == 0
    assert w.calls.count("claude") == 2  # the export, then one round for F0FAKE002 only
    assert "collect 1 approved canvas(es)" in w.asked[1]


def test_no_round_when_every_waiting_canvas_couldnt_be_read(world, monkeypatch):
    w = world(["y", "push"])
    w.approve_at_review = [{"F0FAKE001", "F0FAKE002"}]
    unreadable = {"F0FAKE001", "F0FAKE002"}
    monkeypatch.setattr(export.slack_inbox, "unreadable_after_last_build", lambda d: unreadable)
    assert run(w) == 0
    assert w.calls == ["claude test", "claude", "review", "scrub", "push", "clean-history"]


def test_the_rounds_stop_after_three(world):
    w = world(["y", "", "", "", "push"])
    w.approve_at_review = [{"F0FAKE001"}, {"F0FAKE002"}, {"F0FAKE003"}, {"F0FAKE004"}]
    assert run(w) == 0
    assert w.calls.count("review") == 4
    assert w.calls.count("claude") == 4  # the export, then three rounds
    assert any("That's 3 rounds" in s for s in w.said)


def test_the_last_canvas_round_turning_up_docs_doesnt_skip_the_google_step(world, monkeypatch):
    w = world(["y", "", "", "", "", "push"])
    w.approve_at_review = [{"F0FAKE001"}, {"F0FAKE002"}, {"F0FAKE003"}, {"F0FAKE004"}]
    original = w.review

    def review_that_lists_a_doc_last(config, *rest, **options):
        code = original(config, *rest, **options)
        if w.calls.count("review") == 4:
            w.docs = [A]
        return code

    monkeypatch.setattr(export.review, "run_review", review_that_lists_a_doc_last)
    assert run(w) == 0
    assert w.calls[-6:] == [
        "review",
        "google sign-in",
        "google fetch",
        "scrub",
        "push",
        "clean-history",
    ]
    assert w.shown == [[A]] and any("That's 3 rounds" in s for s in w.said)
    assert "read: 1" in results(w)


def test_a_canvas_that_stays_unread_isnt_tried_again(world):
    w = world(["y", "", "push"])
    w.approve_at_review = [{"F0FAKE001"}]
    w.builds_export = True
    original = w.claude

    def claude_that_cant_read_it(argv):
        original(argv)
        w.read.discard("F0FAKE001")

    w.claude = claude_that_cant_read_it
    assert run(w) == 0
    assert w.calls.count("claude") == 2


# Scrub


def test_a_changed_opt_out_list_rebuilds_before_the_scrub(world, monkeypatch):
    w = world(["y", "push"])
    monkeypatch.setattr(export.slack_inbox, "applied_stamp", lambda d: "older")
    monkeypatch.setattr(export.slack_export, "build", lambda c: w.calls.append("build") or "Built.")
    run(w)
    assert w.calls[w.calls.index("scrub") - 1] == "build"


# Resume


def test_run_again_after_an_export_starts_at_the_review(world):
    w = world(["push"])
    write_run(w.data, test=False, at=datetime.now(UTC) - timedelta(hours=1))
    assert run(w) == 0
    assert w.calls == ["review", "scrub", "push", "clean-history"]
    assert w.claude_argv == []


def test_run_again_after_a_complete_push_starts_a_new_export(world):
    w = world(["y", "push"])
    write_run(w.data, test=False, at=datetime.now(UTC) - timedelta(hours=2))
    write_push(w.data, datetime.now(UTC) - timedelta(hours=1))
    run(w)
    assert w.calls[:2] == ["claude test", "claude"]


def test_a_push_that_stopped_partway_doesnt_end_the_export(world):
    w = world(["push"])
    write_run(w.data, test=False, at=datetime.now(UTC) - timedelta(hours=2))
    write_push(w.data, datetime.now(UTC) - timedelta(hours=1), complete=False)
    run(w)
    assert w.calls[0] == "review"


def test_only_a_test_run_since_the_push_starts_from_the_test(world):
    w = world(["y", "push"])
    write_run(w.data, test=True, at=datetime.now(UTC) - timedelta(hours=1))
    run(w)
    assert w.calls[0] == "claude test"


# Must-refuse 1: only a person, in their own terminal, and never under Claude Code


def test_refuses_outside_a_terminal_before_anything(world, monkeypatch):
    w = world(["y", "push"])
    monkeypatch.setattr(export, "by_a_person", lambda: False)
    monkeypatch.setattr(export, "load_config", lambda: pytest.fail("config.toml was read"))
    assert run(w) == 1
    assert w.calls == [] and w.asked == []
    assert "your own terminal" in w.said[0]


def test_refuses_with_claudecode_set_even_in_a_terminal(monkeypatch):
    monkeypatch.setattr(export.review, "in_terminal", lambda *streams: True)
    monkeypatch.setenv("CLAUDECODE", "1")
    assert export.by_a_person() is False
    monkeypatch.delenv("CLAUDECODE")
    assert export.by_a_person() is True


def test_refuses_when_input_or_output_isnt_a_terminal(monkeypatch):
    monkeypatch.delenv("CLAUDECODE", raising=False)
    monkeypatch.setattr(export.review, "in_terminal", lambda *streams: False)
    assert export.by_a_person() is False


def test_the_cli_runs_the_same_refusal(monkeypatch, capsys):
    monkeypatch.setattr(export.review, "in_terminal", lambda *streams: False)
    assert cli.main(["export"]) == 1
    assert "your own terminal" in capsys.readouterr().out


# Must-refuse 2: the review's own code, and no way to answer it for the person


def test_export_takes_no_options(capsys):
    for flag in ("--yes", "-y", "--push"):
        with pytest.raises(SystemExit):
            cli.main(["export", flag])


def test_the_review_is_the_reviews_own_code_with_its_own_terminal_check(world, monkeypatch):
    w = world(["y", "n", "push"])  # n: don't try the review again
    seen = []
    monkeypatch.setattr(
        export.review,
        "run_review",
        lambda c, *r, **o: seen.append((r, o)) or real_run_review(c, **o),
    )
    monkeypatch.setattr(export.review, "in_terminal", lambda *streams: False)
    assert run(w) == 1  # review refuses outside a terminal, and export stops on it
    assert seen == [((), {"under_export": True})]
    assert "scrub" not in w.calls


# Must-refuse 3: a push typed for this scrub only


def test_no_push_without_the_typed_word(world):
    for answer in ("", "y", "yes", "Push it"):
        w = world(["y", answer])
        assert run(w) == 0
        assert "push" not in w.calls and "clean-history" not in w.calls
        assert any("Nothing was sent" in s for s in w.said)


def test_push_is_for_the_manifest_the_producer_read(world):
    w = world(["y", "push"])
    run(w)
    manifest = w.data / "scrubbed" / "manifest.json"
    assert w.pushed_with == [store_push.manifest_digest(w.data)]
    assert w.pushed_with[0] is not None and manifest.exists()


def test_a_push_typed_on_an_earlier_run_doesnt_count(world):
    w = world(["y", "push"])
    run(w)
    w.answers, w.calls = [""], []  # run again: the export is done, so it goes to the review
    assert run(w) == 0
    assert "push" not in w.calls


# Must-refuse 4: Claude gets the slash command and nothing else


def test_claude_gets_only_the_slash_command(world):
    w = world(["y", "", "push"])
    w.approve_at_review = [{"F0FAKE001"}]
    run(w)
    for argv in w.claude_argv:
        assert argv[:-1] == [CLAUDE]
        assert argv[-1] in ("/slack-export test", "/slack-export")


def test_claude_starts_in_the_repo_folder_with_no_flags(monkeypatch):
    started = []

    class Child:
        pid = 0

        def __init__(self, argv, **kw):
            started.append((argv, kw))

        def wait(self, timeout=None):
            return 0

    monkeypatch.setattr(export.subprocess, "Popen", Child)
    export.start_claude([CLAUDE, "/slack-export"])
    argv, kw = started[0]
    assert argv == [CLAUDE, "/slack-export"]
    env = kw.pop("env")
    assert kw == {"cwd": export.REPO}
    assert not any(a.startswith("-") for a in argv)
    # #159: only the child's environment says it's under the export; the rest is passed on.
    # #161: with where the Stop hook leaves its mark, in a folder made for this Claude.
    done = Path(env.pop("DIFFDATA_EXPORT_DONE"))
    assert env == {**export.os.environ, "DIFFDATA_EXPORT": "1"}
    assert done.name == export.DONE_NAME and done.parent.name.startswith(export.DONE_PREFIX)
    assert not done.parent.exists()  # removed once Claude has ended
    assert "DIFFDATA_EXPORT" not in export.os.environ
    assert "DIFFDATA_EXPORT_DONE" not in export.os.environ


def test_after_claude_closes_the_export_says_where_it_is_and_what_comes_next(world):
    w = world(["y", "push"])
    run(w)
    back = [s for s in w.said if s.startswith("\nBack in diffdata export.")]
    assert back == [
        "\nBack in diffdata export. The test run is done. Next: it asks whether to export now.",
        "\nBack in diffdata export. The Slack export is done. Next: the review, which opens "
        "here by itself.",
    ]


def test_no_permission_flag_anywhere_in_the_code():
    text = Path(export.__file__).read_text(encoding="utf-8")
    for flag in ("--dangerously", "--permission", "--allowed", "--allowedTools", "bypass"):
        assert flag not in text


def test_claude_is_found_on_path_or_in_the_desktop_app(tmp_path, monkeypatch):
    monkeypatch.setattr(export.check, "claude_path", lambda: None)
    version = tmp_path / "2.1.331"
    binary = version / "fakehash" / "claude.app" / "Contents" / "MacOS" / "claude"
    binary.parent.mkdir(parents=True)
    binary.write_text("")
    monkeypatch.setattr(export.check, "desktop_scan", lambda: ({(2, 1, 331): version}, False))
    assert export.claude_command() == [str(binary)]
    monkeypatch.setattr(export.check, "claude_path", lambda: "/usr/local/bin/claude")
    monkeypatch.setattr(export.check, "desktop_scan", lambda: pytest.fail("looked in the app"))
    assert export.claude_command() == ["/usr/local/bin/claude"]


def test_a_blocked_desktop_app_folder_says_how_to_go_on_not_missing(world, monkeypatch):
    # #160: macOS refused the Claude app's folder: it's not "Claude Code wasn't found".
    w = world(["y", "push"])
    monkeypatch.setattr(export, "claude_command", real_claude_command)
    monkeypatch.setattr(export.check, "claude_path", lambda: None)
    monkeypatch.setattr(export.check, "desktop_scan", lambda: ({}, True))
    assert run(w) == 1
    said = "\n".join(w.said)
    assert "macOS blocked Terminal" in said and "Privacy & Security" in said
    assert "`claude` command" in said and "wasn't found" not in said
    assert w.calls == []


def test_no_claude_stops_with_the_line_to_type(world, monkeypatch):
    w = world(["y", "push"])
    monkeypatch.setattr(export, "claude_command", lambda: None)
    assert run(w) == 1
    assert w.calls == []
    assert any("/slack-export test" in s for s in w.said)


# Must-refuse 5: nothing starts before day 7 or without the opt-out list


def test_refuses_before_day_7_without_starting_claude(world):
    posted = int((datetime.now(UTC) - timedelta(days=3)).timestamp())
    w = world(["y", "push"], slack_notices=(("example-channel", f"C0FAKE001/{posted}.000000"),))
    assert run(w) == 1
    assert w.calls == []
    assert any("opt-out window is still open" in s for s in w.said)


def test_refuses_without_the_teams_opt_out_list(world, team_lists, tmp_path):
    team_lists.lists = {}  # the store has no list for the team
    w = world(["y", "push"], **team_store(tmp_path))
    assert run(w) == 1
    assert w.calls == []
    assert any("opt-out list isn't in the store yet" in s for s in w.said)


def test_setup_not_done_stops_before_claude(world, monkeypatch):
    w = world(["y", "push"])
    gap = export.check.Item("config.toml", False, "Run uv run diffdata setup.")
    monkeypatch.setattr(export.check, "state_items", lambda: [gap])
    assert run(w) == 1
    assert w.calls == []


# Must-refuse 6: clean-history after Claude has ended, and only after a full push


def test_clean_history_runs_last_after_every_claude_has_ended(world):
    w = world(["y", "", "push"])
    w.approve_at_review = [{"F0FAKE001"}]
    run(w)
    assert w.calls[-1] == "clean-history"
    assert w.calls.index("clean-history") > max(i for i, c in enumerate(w.calls) if "claude" in c)


def test_no_clean_history_after_a_push_that_didnt_send_everything(world):
    w = world(["y", "push"])
    w.complete = False
    run(w)
    assert "clean-history" not in w.calls
    assert any("clean-history" in s for s in w.said)  # how to run it later


# Must-refuse 8: nothing private printed


def test_an_unexpected_error_shows_only_its_type(world, monkeypatch):
    w = world(["y", "push"])

    def boom(config, fresh):
        raise ValueError("F0FAKE001 secret canvas title")

    monkeypatch.setattr(export.scrub_run, "scrub", boom)
    assert run(w) == 1
    assert not any("F0FAKE001" in s for s in w.said)
    assert any("unexpected ValueError" in s for s in w.said)


def test_closed_input_says_how_to_carry_on(world):
    w = world(["y"])  # then the push question finds no more answers: closed input
    assert run(w) == 130
    assert "review answers so far are kept" in w.said[-1]


def test_ctrl_c_stops_and_says_how_to_carry_on(world, monkeypatch):
    w = world(["y", "push"])

    def interrupted(config, fresh):
        raise KeyboardInterrupt

    monkeypatch.setattr(export.scrub_run, "scrub", interrupted)
    assert run(w) == 130
    assert "push" not in w.calls
    assert "review answers so far are kept" in w.said[-1]


# From Codex's review


def test_config_is_read_again_after_the_list_fetch_before_the_scrub_and_before_the_push(
    world, monkeypatch
):
    # Each read gives a new snapshot, so a stale one shows up as an old number.
    w = world(["y", "push"])
    loads = []

    def load_config():
        loads.append(a_config(w.data.parent, slack_opted_out=(f"U0FAKE{len(loads):03}",)))
        return loads[-1]

    seen = {}
    monkeypatch.setattr(export, "load_config", load_config)
    monkeypatch.setattr(
        export.team_optouts, "fetch_list", lambda c, closes: seen.setdefault("fetch", c) and ""
    )
    monkeypatch.setattr(
        export.scrub_run, "saved_left_out", lambda c: seen.setdefault("scrub", c) and ({}, {}, "")
    )
    monkeypatch.setattr(export.slack_inbox, "applied_stamp", lambda d: "")
    monkeypatch.setattr(
        export.store_push, "push", lambda c, answered=None: seen.setdefault("push", c) and ""
    )
    run(w)
    assert seen["fetch"] is loads[0]
    order = [loads.index(seen[step]) for step in ("fetch", "scrub", "push")]
    assert order == sorted(order) and len(set(order)) == 3
    assert seen["push"] is loads[-1]


def test_a_build_with_nothing_saved_isnt_a_test_that_worked(world):
    w = world([""])
    w.hook_saves = False
    assert run(w) == 1
    assert w.calls == ["claude test"] and w.asked == [export.history.OFFER_ASK]


def test_the_checks_run_again_before_each_claude(world, monkeypatch):
    # A channel with a fresh notice added while "Export now?" waited stops the export.
    w = world(["y", "push"])
    posted = int((datetime.now(UTC) - timedelta(days=1)).timestamp())
    fresh = a_config(w.data.parent, slack_notices=(("example-channel", f"C0FAKE001/{posted}.0"),))
    original = w.claude

    def claude_then_a_new_notice(argv):
        original(argv)
        w.config = fresh

    w.claude = claude_then_a_new_notice
    assert run(w) == 1
    assert w.calls == ["claude test"]
    assert any("opt-out window is still open" in s for s in w.said)


def test_two_channels_listed_by_id_are_both_checked_for_day_7(world):
    posted = int((datetime.now(UTC) - timedelta(days=3)).timestamp())
    w = world(
        ["y", "push"],
        slack_channels=(),
        slack_channel_ids=("C0FAKE001", "C0FAKE002"),
        slack_notices=(("C0FAKE001", f"C0FAKE001/{posted}.000000"), ("C0FAKE002", "none")),
    )
    assert run(w) == 1
    assert w.calls == []
    assert not any("C0FAKE001" in s for s in w.said)


def test_typed_ahead_input_is_dropped_before_the_review_and_clean_history(world, monkeypatch):
    w = world(["y", "push"])
    monkeypatch.setattr(export, "drop_typed_ahead", lambda: w.calls.append("drop"))
    run(w)
    assert w.calls[w.calls.index("review") - 1] == "drop"
    assert w.calls[w.calls.index("clean-history") - 1] == "drop"


def test_a_push_whose_record_wasnt_sent_doesnt_end_the_export(world):
    w = world(["push"])
    write_run(w.data, test=False, at=datetime.now(UTC) - timedelta(hours=2))
    folder = w.data / store_push.LOCAL_PUSHES
    folder.mkdir(parents=True)
    at = slack_inbox.utc_iso(datetime.now(UTC) - timedelta(hours=1))
    record = {"pushed_at": at, "complete": True, "record_sent": False}
    (folder / "fake.json").write_text(json.dumps(record))
    run(w)
    assert w.calls[0] == "review"


def test_a_run_from_before_the_test_flag_doesnt_count_as_an_export(world):
    w = world(["y", "push"])
    folder = slack_inbox.slack_dir(w.data) / "runs"
    folder.mkdir(parents=True)
    old = {"started_at": "2026-01-01T10:00:00Z", "closed_at": "2026-01-01T10:05:00Z"}
    (folder / "old.json").write_text(json.dumps(old | {"closed_why": "built"}))
    run(w)
    assert w.calls[0] == "claude test"


def test_claude_exe_right_in_the_version_folder_is_found(tmp_path, monkeypatch):
    monkeypatch.setattr(export.check, "claude_path", lambda: None)
    version = tmp_path / "2.1.331"
    version.mkdir()
    (version / "claude.exe").write_text("")
    monkeypatch.setattr(export.check, "desktop_scan", lambda: ({(2, 1, 331): version}, False))
    assert export.claude_command() == [str(version / "claude.exe")]


def test_a_lost_google_sign_in_signs_in_again_once(world, monkeypatch):
    w = world(["y", "", "push"])
    w.docs = ["FAKE-doc-id-0000000000001"]
    w.fetched = set(w.docs)  # fetched before, so no sign-in first
    tries = []

    def collect(config, only, outcomes, picked, problems):
        tries.append(1)
        w.calls.append("google fetch")
        if len(tries) == 1:
            raise export.google_signin.SignInError("Not signed in to Google yet.")
        return "Fetched."

    monkeypatch.setattr(export.google_fetch, "collect", collect)
    assert run(w) == 0
    assert w.calls[3:6] == ["google fetch", "google sign-in", "google fetch"]
    assert len(tries) == 2


# The run's test flag, which tells a test run from an export


def test_begin_marks_a_test_run(tmp_path):
    config = a_config(tmp_path)
    when = datetime(2026, 10, 1, 14, 0, tzinfo=UTC)
    begin(config, ["example-channel=C00000001"], now=when, test=True)
    assert open_run(config.data_dir).test is True
    begin(config, ["example-channel=C00000001"], now=when + timedelta(minutes=1))
    assert open_run(config.data_dir).test is False


def test_the_slack_export_command_marks_its_test_run():
    body = (Path(export.REPO) / ".claude" / "commands" / "slack-export.md").read_text()
    assert "add `--test` to `begin` in step 2" in body


# #161: after a stop, nothing uploaded, Claude's message to the project team, clean-history


def test_after_a_stop_it_says_nothing_was_uploaded_and_to_send_claudes_message(world):
    w = world(["y", ""])
    w.builds_export = False
    assert run(w) == 1
    stop = next(s for s in w.said if "didn't finish" in s)
    assert "The export didn't finish" in stop and "Nothing was uploaded" in stop
    assert "send it to the project team" in stop
    assert "push" not in w.calls and "scrub" not in w.calls
    assert w.said[-1].startswith("diffdata export: stopped.")


def test_after_a_stop_clean_history_runs_on_its_own_typed_yes(world):
    w = world(["yes"])
    w.builds_test = False
    assert run(w) == 1
    assert w.calls == ["claude test", "clean-history"]
    assert any(export.history.OFFER in s for s in w.said)


@pytest.mark.parametrize("answer", ["", "y", "no"])
def test_after_a_stop_anything_but_yes_skips_clean_history(world, answer):
    w = world([answer, ""])
    w.builds_test = False
    assert run(w) == 1
    assert "clean-history" not in w.calls


def test_must_refuse_5_clean_history_after_a_stop_keeps_its_own_refusals(world, monkeypatch):
    # The real clean(), which refuses unless a person in a terminal runs it, and asks for its
    # own typed yes before deleting anything.
    w = world(["yes"])
    w.builds_test = False
    monkeypatch.setattr(export.history, "clean", real_clean)
    monkeypatch.setattr(export.history, "by_a_person", lambda: False)
    deleted = []
    monkeypatch.setattr(export.history, "delete", lambda *a: deleted.append(a))
    assert run(w) == 1
    assert any(export.history.NOT_A_TERMINAL in s for s in w.said)
    assert deleted == []


def test_must_refuse_5_clean_history_after_a_stop_asks_for_its_own_typed_yes(
    world, monkeypatch, tmp_path
):
    w = world(["yes", "y", "no"])
    w.builds_test = False
    monkeypatch.setattr(export.history, "clean", real_clean)
    monkeypatch.setattr(export.history, "by_a_person", lambda: True)
    folder = tmp_path / "projects" / "fake-session-folder"
    found = export.history.Found(
        projects=tmp_path / "projects", repo=tmp_path, roots=(), keep=[], matched={folder: ()}
    )
    monkeypatch.setattr(export.history, "find", lambda *a: found)
    monkeypatch.setattr(export.history, "sessions_in", lambda checked: 1)
    deleted = []
    monkeypatch.setattr(export.history, "delete", lambda *a: deleted.append(a))
    assert run(w) == 1
    assert export.history.ASK in w.asked  # clean's own question
    assert deleted == []  # "y" asked again, "no" kept them


# #161: the Stop hook leaves a mark, and the export closes the Claude Code it started


def stop_payload(message: str, event: str = "Stop") -> bytes:
    return json.dumps(
        {"hook_event_name": event, "last_assistant_message": message, "stop_hook_active": False}
    ).encode("utf-8")


@pytest.fixture
def export_folder():
    folder = Path(export.tempfile.mkdtemp(prefix=export.DONE_PREFIX))
    yield folder
    shutil.rmtree(folder)


def under_export(folder: Path, **changes) -> dict:
    return {"DIFFDATA_EXPORT": "1", "DIFFDATA_EXPORT_DONE": str(folder / export.DONE_NAME)} | (
        changes
    )


@pytest.mark.parametrize("line", sorted(export.CLOSING_LINES))
def test_the_stop_hook_marks_claude_finished_on_a_closing_line(export_folder, line):
    message = f"Built 3 channels.\n\n`{line}`\n"
    assert export.claude_finished(stop_payload(message), under_export(export_folder)) == 0
    # #163: with the message in it, for the export to show after closing Claude.
    assert export.read_mark(export_folder / export.DONE_NAME) == message
    assert [p.name for p in export_folder.iterdir()] == [export.DONE_NAME]


def test_the_closing_lines_are_the_ones_slack_export_writes():
    body = (Path(export.REPO) / ".claude" / "commands" / "slack-export.md").read_text("utf-8")
    for line in export.CLOSING_LINES:
        assert f"`{line}`" in body


@pytest.mark.parametrize(
    "message",
    [
        "Which channel did you mean? Type /exit to go back to diffdata export.",
        "Type /exit to go back to diffdata export.\nShall I carry on?",  # a question after it
        "Type /exit to go back to diffdata export. Or tell me what to do next?",
        "Should I read the next page?",
        "",
        # A question, then the closing line: #162 leaves no mark.
        "Built 3 channels. Shall I read the canvases too?\n\nType /exit to go back to diffdata "
        "export.",
        "Done.\nType /exit to go back to diffdata export.",  # not its own paragraph
        "Type /exit to go back to diffdata export.\nType /exit to go back to diffdata export.",
    ],
)
def test_must_refuse_4_the_stop_hook_does_nothing_while_claude_waits_for_the_person(
    export_folder, message
):
    assert export.claude_finished(stop_payload(message), under_export(export_folder)) == 0
    assert not (export_folder / export.DONE_NAME).exists()


@pytest.mark.parametrize(
    "payload",
    [
        # A permission prompt notice, which isn't a Stop.
        json.dumps(
            {
                "hook_event_name": "Notification",
                "notification_type": "permission_prompt",
                "message": "Claude needs your permission",
            }
        ).encode(),
        json.dumps({"hook_event_name": "Stop"}).encode(),  # no last message (an old Claude Code)
        b"not json",
        b"[]",
    ],
)
def test_must_refuse_4_the_stop_hook_ignores_anything_but_a_finished_stop(export_folder, payload):
    assert export.claude_finished(payload, under_export(export_folder)) == 0
    assert not (export_folder / export.DONE_NAME).exists()


def test_must_refuse_4_the_stop_hook_does_nothing_without_diffdata_export(export_folder):
    payload = stop_payload(export.CLOSING_LINE)
    for env in (
        {"DIFFDATA_EXPORT_DONE": str(export_folder / export.DONE_NAME)},
        under_export(export_folder, DIFFDATA_EXPORT="0"),
        under_export(export_folder, DIFFDATA_EXPORT=""),
    ):
        assert export.claude_finished(payload, env) == 0
        assert not (export_folder / export.DONE_NAME).exists()


def test_must_refuse_4_the_stop_hook_writes_only_in_a_folder_the_export_made(
    export_folder, tmp_path
):
    payload = stop_payload(export.CLOSING_LINE)
    other = Path(export.tempfile.mkdtemp(prefix="someone-else-"))
    try:
        for done in (
            tmp_path / export.DONE_NAME,  # not in the temporary folder
            other / export.DONE_NAME,  # not a folder the export made
            export_folder / "other-name",
            export_folder / "inner" / export.DONE_NAME,
            Path(export.DONE_NAME),  # not absolute
        ):
            env = under_export(export_folder, DIFFDATA_EXPORT_DONE=str(done))
            assert export.claude_finished(payload, env) == 0
            assert not done.exists()
        gone = Path(export.tempfile.gettempdir()) / f"{export.DONE_PREFIX}gone" / export.DONE_NAME
        assert (
            export.claude_finished(
                payload, under_export(export_folder, DIFFDATA_EXPORT_DONE=str(gone))
            )
            == 0
        )
        assert not gone.parent.exists()
    finally:
        shutil.rmtree(other)


def test_the_cli_step_runs_the_stop_hook(monkeypatch, export_folder):
    seen = []
    monkeypatch.setattr(export, "claude_finished", lambda payload: seen.append(payload) or 0)

    class Stdin:
        buffer = __import__("io").BytesIO(b"{}")

    monkeypatch.setattr(cli.sys, "stdin", Stdin)
    assert cli.main(["discover", "slack", "finished"]) == 0
    assert seen == [b"{}"]


def test_the_stop_hook_is_only_in_slack_exports_frontmatter_and_never_blocks():
    # #162: scoped to sessions that ran /slack-export, not every session in the repo.
    settings = json.loads((Path(export.REPO) / ".claude" / "settings.json").read_text("utf-8"))
    assert "hooks" not in settings
    body = (Path(export.REPO) / ".claude" / "commands" / "slack-export.md").read_text("utf-8")
    frontmatter = body.split("\n---\n", 1)[0]
    stop = frontmatter[frontmatter.index("\n  Stop:\n") :]
    assert '"diffdata", "discover", "slack", "finished"]' in stop
    assert "onFailure" not in stop and "--dangerously" not in stop and "permission" not in stop


# A real child process stands in for Claude Code: it reads DIFFDATA_EXPORT_DONE as the hook
# would, leaves the mark, and waits. Runs on macOS, Linux and Windows.
FAKE_CLAUDE = (
    "import os, sys, time\n"
    "from diffdata.common import export\n"
    'payload = (\'{"hook_event_name": "Stop", "last_assistant_message": "%s"}\' '
    "% sys.argv[1]).encode()\n"
    "export.claude_finished(payload)\n"
    "time.sleep(60)\n"
)


@pytest.fixture
def quick(monkeypatch):
    monkeypatch.setattr(export, "GRACE_SECONDS", 0)
    monkeypatch.setattr(export, "POLL_SECONDS", 0.05)
    monkeypatch.setattr(export, "terminal_state", lambda: None)


def test_the_export_closes_its_claude_once_the_hook_marks_it_finished(quick):
    started = export.time.monotonic()
    export.start_claude([export.sys.executable, "-c", FAKE_CLAUDE, export.CLOSING_LINE])
    assert export.time.monotonic() - started < 30  # closed, not the child's 60 seconds


def test_the_export_waits_while_claude_hasnt_finished(quick, monkeypatch):
    # A question as the last message leaves no mark: the child ends on its own here (as when
    # the producer types /exit), and the export only waited.
    closed = []
    monkeypatch.setattr(export, "close", lambda child: closed.append(child))
    script = FAKE_CLAUDE.replace("time.sleep(60)", "time.sleep(1)")
    export.start_claude([export.sys.executable, "-c", script, "Shall I go on?"])
    assert closed == []


def test_close_ends_only_the_child_it_is_given(quick):
    child = export.subprocess.Popen([export.sys.executable, "-c", "import time; time.sleep(60)"])
    other = export.subprocess.Popen([export.sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        export.close(child)
        assert child.poll() is not None
        assert other.poll() is None
    finally:
        other.kill()
        other.wait()


def test_ctrl_c_while_claude_runs_closes_it_too(quick, monkeypatch):
    closed = []
    real_close = export.close
    monkeypatch.setattr(export, "close", lambda child: closed.append(child) or real_close(child))

    def interrupted(child, done):
        raise KeyboardInterrupt

    monkeypatch.setattr(export, "wait_or_close", interrupted)
    with pytest.raises(KeyboardInterrupt):
        export.start_claude([export.sys.executable, "-c", "import time; time.sleep(60)"])
    assert closed and closed[0].poll() is not None


# Fix round on #162: on macOS and Linux, what Claude Code started is closed too.
PARENT_WITH_CHILD = (
    "import subprocess, sys, time\n"
    "kid = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
    "open(sys.argv[1], 'w').write(str(kid.pid))\n"
    "time.sleep(60)\n"
)


@pytest.mark.skipif(export.sys.platform == "win32", reason="taskkill /T covers it on Windows")
def test_close_ends_the_processes_claude_started_too(quick, tmp_path):
    if shutil.which("pgrep") is None:
        pytest.skip("no pgrep here")
    note = tmp_path / "kid.txt"
    child = export.subprocess.Popen([export.sys.executable, "-c", PARENT_WITH_CHILD, str(note)])
    try:
        for _ in range(200):
            if note.exists() and note.read_text():
                break
            export.time.sleep(0.05)
        kid = int(note.read_text())
        export.close(child)
        assert child.poll() is not None
        for _ in range(100):
            if not export.alive(kid):
                break
            export.time.sleep(0.05)
        assert not export.alive(kid)
    finally:
        child.kill()


@pytest.mark.skipif(export.sys.platform == "win32", reason="POSIX only")
def test_a_process_that_survives_the_kill_says_what_to_do(quick, monkeypatch, capsys):
    monkeypatch.setattr(export, "CLOSE_SECONDS", 0.2)
    monkeypatch.setattr(export, "descendants", lambda pid: [999999])
    monkeypatch.setattr(export, "alive", lambda pid: True)
    child = export.subprocess.Popen([export.sys.executable, "-c", "import time; time.sleep(60)"])
    export.close(child)
    assert child.poll() is not None
    assert export.STILL_RUNNING in capsys.readouterr().out


# #163: Claude's last message, shown after the export closes Claude (its screen is cleared)

CLOSING = f"Stopped: 0 channels read.\n\n{export.CLOSING_LINE}"


def test_after_closing_claude_its_last_message_shows_then_the_next_step(world):
    w = world(["y", "push"])
    w.last_message = CLOSING
    run(w)
    # The closing line is left out: Claude has closed by then.
    first = w.said.index(f"\n{export.LAST_MESSAGE}\n  Stopped: 0 channels read.")
    assert w.said[first + 1].startswith("\nBack in diffdata export. The test run is done.")


def test_after_a_stop_claudes_last_message_shows_above_the_stop(world):
    w = world([""])
    w.builds_test = False
    w.last_message = CLOSING
    assert run(w) == 1
    shown = next(i for i, s in enumerate(w.said) if export.LAST_MESSAGE in s)
    stop = w.said[shown + 1]
    assert "didn't finish" in stop and "Claude's last message above says why" in stop


def test_with_no_mark_nothing_more_is_shown(world):
    w = world(["y", "push"])
    run(w)
    assert not any(export.LAST_MESSAGE in s for s in w.said)


def test_claudes_last_message_is_shown_with_control_characters_as_question_marks():
    assert export.shown_message("\n\nok\x1b[2J\tdone\n\nnext\x07\n\n") == [
        "  ok?[2J done",
        "",
        "  next?",
    ]


def test_the_export_reads_claudes_last_message_from_the_mark(quick):
    argv = [export.sys.executable, "-c", FAKE_CLAUDE, export.CLOSING_LINE]
    assert export.start_claude(argv) == export.CLOSING_LINE
    assert export.shown_message(f"Built.\n\n`{export.CLOSING_LINE}`") == ["  Built."]


def test_must_refuse_163_1_no_mark_no_message_when_the_closing_line_didnt_match(
    quick, export_folder
):
    # A question as Claude's last message: the hook leaves no mark, so nothing is printed.
    script = FAKE_CLAUDE.replace("time.sleep(60)", "time.sleep(1)")
    assert export.start_claude([export.sys.executable, "-c", script, "Shall I go on?"]) is None
    payload = stop_payload("Which channel did you mean? Shall I go on?")
    export.claude_finished(payload, under_export(export_folder))
    assert export.read_mark(export_folder / export.DONE_NAME) is None
    assert list(export_folder.iterdir()) == []


def test_must_refuse_163_1_only_the_mark_is_read(quick, tmp_path):
    # Anything else in the folder, or anywhere else, is never read: only the mark file.
    script = (
        "import os, time\n"
        "folder = os.path.dirname(os.environ['DIFFDATA_EXPORT_DONE'])\n"
        "open(os.path.join(folder, 'transcript'), 'w').write('private text')\n"
        "time.sleep(0.5)\n"
    )
    assert export.start_claude([export.sys.executable, "-c", script]) is None
    # With the mark there too, only the mark's text comes back.
    marked = script.replace(
        "time.sleep(0.5)", "open(os.environ['DIFFDATA_EXPORT_DONE'], 'w').write('Done.')"
    )
    assert export.start_claude([export.sys.executable, "-c", marked]) == "Done."


def test_the_stop_hook_caps_the_message_it_writes(export_folder):
    message = "x" * (export.MESSAGE_LIMIT + 50) + f"\n\n{export.CLOSING_LINE}"
    export.claude_finished(stop_payload(message), under_export(export_folder))
    written = export.read_mark(export_folder / export.DONE_NAME)
    assert written is not None and len(written) == export.MESSAGE_LIMIT
    assert written.endswith(export.CLOSING_LINE)  # the end is kept


@pytest.mark.skipif(export.sys.platform == "win32", reason="POSIX only")
def test_close_sends_sigkill_only_to_processes_still_running(quick, monkeypatch):
    # #163, leftover (b): an ended process's number may be another process's by now.
    monkeypatch.setattr(export, "CLOSE_SECONDS", 0.2)
    monkeypatch.setattr(export, "descendants", lambda pid: [111111, 222222])
    monkeypatch.setattr(export, "alive", lambda pid: pid == 222222)
    sent = []
    monkeypatch.setattr(export, "signal_pid", lambda pid, sig: sent.append((pid, sig)))
    child = export.subprocess.Popen([export.sys.executable, "-c", "import time; time.sleep(60)"])
    export.close(child)
    assert child.poll() is not None
    killed = [pid for pid, sig in sent if sig == export.signal.SIGKILL]
    assert killed == [222222]


def test_the_stop_hook_writes_a_message_with_a_lone_surrogate_and_returns_0(export_folder):
    payload = b'{"hook_event_name": "Stop", "last_assistant_message": "Built \\ud800 3.\\n\\n'
    payload += export.CLOSING_LINE.encode() + b'"}'
    assert export.claude_finished(payload, under_export(export_folder)) == 0
    written = export.read_mark(export_folder / export.DONE_NAME)
    assert written is not None and written.startswith("Built ? 3.")


# #172: less text, with every warning


def test_each_main_step_has_a_heading_with_no_number(world):
    w = ready(world, ["", "", "push"], docs=(A,), picks=[{A}])
    w.approve_at_review = [{"F0FAKE001"}]
    run(w)
    assert [s.strip("\n") for s in w.said if s.startswith("\n== ")] == [
        "== Checks ==",
        "== Review ==",
        "== Slack export ==",
        "== Review ==",
        "== Google Docs ==",
        "== Scrub ==",
        "== Push ==",
        "== Claude's session history ==",
    ]


def test_must_refuse_172_2_the_scrub_and_push_text_come_around_the_unchanged_question(
    world, monkeypatch
):
    w = world(["y", "push"])
    push = "Have you read the copies? Type push to upload them, or Enter to stop: "

    def ask(question):
        w.said.append(question)
        return World.ask(w, question)

    def scrub(config, fresh):
        report = export.scrub_run.Report(w.scrub(config, fresh))
        report.short = "2 copies, 1 flag. Made-up warning."
        return report

    def pushed(config, answered=None):
        report = store_push.Report("The full text.")
        report.short = "2 copies added, 0 already there. Made-up label."
        return report

    monkeypatch.setattr(export.scrub_run, "scrub", scrub)
    monkeypatch.setattr(export.store_push, "push", pushed)
    assert export.run(ask=ask, say=w.say, claude=w.claude) == 0
    assert w.said[w.said.index("\n== Scrub ==") :] == [
        "\n== Scrub ==",
        "2 copies, 1 flag. Made-up warning.",
        f"Read the copies:  {w.data / 'scrubbed'}\n"
        f"Check this too:   {w.data / 'private' / 'flags.md'}",
        push,
        "\n== Push ==",
        "2 copies added, 0 already there. Made-up label.",
        export.history.LATER,
    ]


def test_must_refuse_172_1_a_report_with_no_short_text_shows_in_full(world):
    w = world(["y", "push"])
    run(w)
    assert "Scrubbed 2 copies." in w.said
    assert "2 scrubbed copy(ies) added to the store." in w.said


@pytest.mark.parametrize("step", ["scrub", "push"])
def test_must_refuse_172_1_a_scrub_or_push_that_stops_says_why_in_full(world, monkeypatch, step):
    w = world(["y", "push"])
    why = "2 copy(ies) were added before it stopped, and the last one may or may not have been."
    error = {"scrub": export.scrub_run.ScrubError, "push": store_push.PushError}[step]

    def boom(*args, **options):
        raise error(why)

    module = {"scrub": export.scrub_run, "push": export.store_push}[step]
    monkeypatch.setattr(module, step, boom)
    assert run(w) == 1
    assert w.said[-1] == f"diffdata export: {why}" and "clean-history" not in w.calls


def test_must_refuse_172_4_typed_ahead_input_is_dropped_right_before_each_question(
    world, monkeypatch
):
    w = ready(world, ["", "", "n", "push"], docs=(A, B), picks=[{A}])
    w.approve_at_review = [{"F0FAKE001"}]
    events = []
    monkeypatch.setattr(export, "drop_typed_ahead", lambda: events.append("drop"))

    def say(text):
        events.append("say")
        w.say(text)

    def ask(question):
        events.append("ask")
        return World.ask(w, question)

    export.run(ask=ask, say=say, claude=w.claude)
    asked = [i for i, event in enumerate(events) if event == "ask"]
    assert len(asked) == 4 and all(events[i - 1] == "drop" for i in asked)
    assert events[-1] == "drop"  # and before clean-history, after its heading
    assert w.asked == [
        "Next: collect 1 approved canvas(es), then review again. Press Enter to go on, or "
        "type stop: ",
        "Next: fetch 2 Google Doc(s), with Google's sign-in if it's needed. Press Enter to go "
        "on, or type stop: ",
        "1 approved or listed doc(s) weren't picked. Sign in again to pick them? [y/N] ",
        "Have you read the copies? Type push to upload them, or Enter to stop: ",
    ]


@pytest.mark.parametrize("finished", [True, False])
def test_must_refuse_172_6_claudes_last_message_is_never_cut(world, finished):
    w = world(["y", ""] if finished else [""])
    w.builds_test = finished
    lines = [f"{n} made-up warning(s)." for n in range(60)]
    w.last_message = "\n".join([*lines, "", export.CLOSING_LINE])
    run(w)
    whole = "\n".join(["", export.LAST_MESSAGE, *(f"  {line}" for line in lines)])
    assert whole in w.said


def test_must_refuse_172_5_and_6_only_a_successful_run_under_the_export_is_short():
    body = (Path(export.REPO) / ".claude" / "commands" / "slack-export.md").read_text("utf-8")
    build = body[body.index("9. **Build.**") : body.index("10. **Waiting for review.**")]
    for words in (
        "Under the export, after a **successful run** only",
        "no command, read or search failed",
        "doesn't say `No results were saved during this run`",
        "After a stop or an error, or if you aren't sure, give the full report.",
        "**Every warning and anything the user must do**",
        "copy every other line of the build's output word for word",
        "If you aren't sure whether a line is routine, include it.",
        "as counts only",
    ):
        assert words in build
    assert "quoting the error if there was one, with any shape it shows exactly as it is" in body
    assert "**Report counts only.** Never repeat message or canvas text" in body


# #167: one Google step, after the canvases. `ready` starts at the review, with no canvases.


def ready(world, answers, docs=(A, B), picks=(), **changes) -> World:
    w = world(answers, **changes)
    write_run(w.data, test=False, at=datetime.now(UTC) - timedelta(hours=1))
    w.docs, w.picks, w.limit_to_picked = list(docs), list(picks), True
    return w


def retries(w: World) -> list[str]:
    return [q for q in w.asked if "weren't picked" in q]


def test_one_sign_in_shows_every_doc_also_those_read_before(world):
    w = ready(world, ["", ""])
    w.fetched = {A}
    run(w)
    assert w.shown == [[A, B]] and w.asked_for == [{A, B}]
    assert "2 Google Doc(s)" in w.asked[0] and retries(w) == []


def test_canvases_come_before_the_only_sign_in(world):
    w = ready(world, ["", "", ""])
    w.approve_at_review = [{"F0FAKE001"}]
    run(w)
    assert w.calls == ["review", "claude", "review", "google sign-in", "google fetch", "scrub"]


def test_must_refuse_167_1_a_doc_withdrawn_at_the_question_isnt_shown_or_fetched(world):
    w = ready(world, ["", ""])
    ask = w.ask

    def withdraw_while_asked(question):
        if "Google Doc(s)" in question:
            w.docs.remove(A)
        return ask(question)

    w.ask = withdraw_while_asked
    run(w)
    assert w.shown == [[B]] and w.asked_for == [{B}]
    assert "listed or approved: 1" in results(w)


def test_must_refuse_167_1_with_every_doc_withdrawn_at_the_question_no_sign_in_opens(world):
    w = ready(world, ["", ""])
    ask = w.ask

    def withdraw_while_asked(question):
        w.docs.clear()
        return ask(question)

    w.ask = withdraw_while_asked
    run(w)
    assert w.calls == ["review", "scrub"] and export.NONE_LEFT in w.said


def test_must_refuse_167_1_config_toml_is_read_again_before_the_sign_in(world, monkeypatch):
    # A doc taken out of google_docs while the question waits is a withdrawal too.
    w = ready(world, ["", ""], google_docs=(A, B))
    monkeypatch.setattr(
        export.google_fetch,
        "to_fetch",
        lambda c: export.google_fetch.Wanted([(d, "E") for d in c.google_docs], True, frozenset()),
    )
    ask = w.ask

    def edit_while_asked(question):
        w.config = a_config(w.data.parent, google_docs=(B,))
        return ask(question)

    w.ask = edit_while_asked
    run(w)
    assert w.shown == [[B]] and w.asked_for == [{B}]


def test_must_refuse_167_1_a_doc_withdrawn_before_the_retry_isnt_shown_or_fetched(world):
    w = ready(world, ["", "y", ""], docs=(A, B, C), picks=[{A}])
    ask = w.ask

    def withdraw_while_asked(question):
        if "weren't picked" in question:
            w.docs.remove(B)
        return ask(question)

    w.ask = withdraw_while_asked
    run(w)
    assert w.shown == [[A, B, C], [A, C]] and w.asked_for[1] == {C}


def test_a_retry_with_every_missed_doc_withdrawn_opens_no_sign_in(world):
    w = ready(world, ["", "y", ""], picks=[{A}])
    ask = w.ask

    def withdraw_while_asked(question):
        if "weren't picked" in question:
            w.docs.remove(B)
        return ask(question)

    w.ask = withdraw_while_asked
    run(w)
    assert w.calls.count("google sign-in") == 1 and export.NONE_LEFT in w.said


@pytest.mark.parametrize("answer", ["", "n", "no", "maybe"])
def test_anything_but_y_carries_on_without_the_unpicked_docs(world, answer):
    w = ready(world, ["", answer, ""], picks=[{A}])
    run(w)
    assert retries(w) == [
        "1 approved or listed doc(s) weren't picked. Sign in again to pick them? [y/N] "
    ]
    assert w.calls == ["review", "google sign-in", "google fetch", "scrub"]
    assert "read: 1" in results(w) and "not picked at sign-in: 1" in results(w)


def test_ctrl_d_at_the_retry_question_stops_the_export(world):
    w = ready(world, [""], picks=[{A}])  # no answer left, so the question gets EOFError
    assert run(w) == 130
    assert len(retries(w)) == 1 and w.asked[-1] == retries(w)[0]
    # As at the first Google question: nothing is scrubbed or pushed after it.
    assert w.calls == ["review", "google sign-in", "google fetch"]
    text = "\n".join(w.said)
    assert "The Google step stopped" not in text and export.GOOGLE_FAILED not in text
    assert w.said[-1] == f"\ndiffdata export: stopped. {export.AGAIN}"


def test_ctrl_d_at_the_first_google_question_stops_the_export(world):
    w = ready(world, [])
    assert run(w) == 130
    assert "Google Doc(s)" in w.asked[-1] and w.calls == ["review"]


@pytest.mark.parametrize("step", ["sign_in", "collect"])
@pytest.mark.parametrize("at_retry", [False, True], ids=["first", "retry"])
def test_an_unexpected_eoferror_thats_not_from_a_question_shows_only_its_type(
    world, monkeypatch, step, at_retry
):
    w = ready(world, ["", "y", "push"] if at_retry else ["", "push"], picks=[{A}, {B}])
    module = export.google_signin if step == "sign_in" else export.google_fetch
    real, calls = getattr(module, step), []

    def ends_early(*args, **options):
        calls.append(1)
        if len(calls) == (2 if at_retry else 1):
            raise EOFError(f"/made/up/path/{B}")
        return real(*args, **options)

    monkeypatch.setattr(module, step, ends_early)
    assert run(w) == 0
    text = "\n".join(w.said)
    assert text.count("The Google step stopped on EOFError.") == 1
    assert "/made/up/path" not in text and A not in text and B not in text
    assert len(retries(w)) == at_retry and w.answers == []
    assert w.calls[-3:] == ["scrub", "push", "clean-history"]  # with the typed push, as before


def test_yes_to_the_retry_fetches_only_what_was_missed_and_picked_this_time(world):
    # The second sign-in's picks are C only. A's and B's earlier results stand.
    w = ready(world, ["", "y", ""], docs=(A, B, C), picks=[{A}, {C}])
    run(w)
    assert w.shown == [[A, B, C]] * 2
    assert w.asked_for == [{A, B, C}, {C}]
    assert w.fetched == {A, C}  # A's newest fetch still holds it
    assert "read: 2" in results(w) and "not picked at sign-in: 1" in results(w)
    assert any("also the ones you picked before" in s for s in w.said)


def test_the_retry_is_offered_once_even_if_some_are_still_not_picked(world):
    w = ready(world, ["", "y", ""], picks=[{A}, set()])
    run(w)
    assert len(retries(w)) == 1 and w.calls.count("google sign-in") == 2
    assert len(w.asked_for) == 1  # nothing new was picked, so nothing is fetched
    assert "not picked at sign-in: 1" in results(w)


def test_typing_ahead_doesnt_answer_the_retry_question(world, monkeypatch):
    w = ready(world, ["", "", ""], picks=[{A}])
    dropped = []
    monkeypatch.setattr(export, "drop_typed_ahead", lambda: dropped.append(len(w.asked)))
    run(w)
    assert w.asked.index(retries(w)[0]) in dropped


def test_a_retry_that_fails_keeps_what_was_read(world, monkeypatch):
    w = ready(world, ["", "y", "push"], picks=[{A}])
    real = export.google_signin.sign_in

    def second_fails(docs):
        if w.shown:
            raise export.google_signin.SignInError("The sign-in didn't finish.")
        return real(docs)

    monkeypatch.setattr(export.google_signin, "sign_in", second_fails)
    assert run(w) == 0
    assert "read: 1" in results(w) and "not picked at sign-in: 1" in results(w)
    assert "push" in w.calls


def test_a_retry_whose_fetch_fails_isnt_called_picked_but_not_found(world, monkeypatch):
    # "Not found" came from before the pick, so it isn't put together with it.
    w = ready(world, ["", "y", ""], picks=[{A}, {A, B}])
    real = export.google_fetch.collect

    def second_fails(config, only, outcomes, picked, problems):
        if w.asked_for:
            raise export.google_signin.SignInError("Google didn't accept the sign-in.")
        return real(config, only, outcomes, picked, problems)

    monkeypatch.setattr(export.google_fetch, "collect", second_fails)
    run(w)
    assert "read: 1" in results(w) and "failed for another reason: 1" in results(w)
    assert "said not found" not in results(w)


def test_a_refused_sign_in_partway_asks_again_only_for_the_docs_not_read(world, monkeypatch):
    w = ready(world, ["", ""], picks=[{B}])
    w.fetched = {A, B}  # so it starts with the saved sign-in
    real = export.google_fetch.collect

    def refused_after_a(config, only, outcomes, picked, problems):
        if not w.asked_for:
            outcomes[A] = export.google_fetch.UNCHANGED
            w.asked_for.append(set(only))
            raise export.google_signin.SignInError("Google didn't accept the sign-in.")
        return real(config, only, outcomes, picked, problems)

    monkeypatch.setattr(export.google_fetch, "collect", refused_after_a)
    run(w)
    assert w.shown == [[A, B]] and w.asked_for == [{A, B}, {B}]
    assert "read: 2" in results(w) and A in w.fetched and retries(w) == []


def test_with_a_saved_sign_in_nobody_knows_what_was_picked_so_it_isnt_said(world, monkeypatch):
    w = ready(world, ["", ""])
    w.fetched = {A, B}

    def collect(config, only, outcomes, picked, problems):
        assert picked(A) is None and picked(B) is None
        outcomes.update({A: export.google_fetch.NEW, B: export.google_fetch.NOT_FOUND})
        return "Fetched."

    monkeypatch.setattr(export.google_fetch, "collect", collect)
    run(w)
    assert "google sign-in" not in w.calls and retries(w) == []
    assert "not found with the saved sign-in (it can't tell if they were picked): 1" in results(w)
    assert "not picked at sign-in" not in results(w)


@pytest.mark.parametrize("count, left", [(100, 0), (101, 1)])
def test_an_export_shows_and_fetches_100_docs_and_leaves_the_rest(world, count, left):
    docs = [f"FAKE-doc-id-{n:013}" for n in range(count)]
    w = ready(world, ["", "y", ""], docs=docs, picks=[set(docs[:99]), {docs[99]}])
    run(w)
    # The retry shows the same 100, though 99 of them have been read by now.
    assert w.shown == [docs[:100]] * 2 and w.asked_for == [set(docs[:100]), {docs[99]}]
    assert "read: 100" in results(w) and f"listed or approved: {count}." in results(w)
    assert ("left for a later export: 1" in results(w)) is bool(left)


def test_must_refuse_167_7_stop_at_the_google_question_opens_nothing(world):
    w = ready(world, ["stop", ""])
    run(w)
    assert w.calls == ["review", "scrub"]  # and no push without its word
    assert "not asked for on this export: 2" in results(w)
    assert "read: 0" in results(w)


def test_must_refuse_167_7_stop_at_the_canvases_skips_the_google_step_too(world):
    w = ready(world, ["stop", ""])
    w.approve_at_review = [{"F0FAKE001"}]
    run(w)
    assert w.calls == ["review", "scrub"] and len(w.asked) == 2
    assert "not asked for on this export: 2" in results(w)


def test_an_unexpected_error_in_the_google_step_shows_only_its_type_and_goes_on(world, monkeypatch):
    w = ready(world, ["", "push"])

    def boom(docs):
        raise KeyError(A)

    monkeypatch.setattr(export.google_signin, "sign_in", boom)
    assert run(w) == 0
    assert any("stopped on KeyError" in s for s in w.said) and "push" in w.calls
    assert not any(A in s for s in w.said)


def test_must_refuse_167_3_the_step_never_shows_which_docs(world):
    w = ready(world, ["", "y", ""], docs=(A, B, C), picks=[{A}, {B}])
    run(w)
    shown = "\n".join([*w.said, *w.asked])
    assert "FAKE-doc-id" not in shown and "google.com" not in shown
    signed = export.google_signin.SignedIn(frozenset([A]), frozenset([A]), 0, w.home)
    step = export.GoogleStep([A], signed, {A: "read"}, {A})
    assert A not in repr(step)
