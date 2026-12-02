"""The export's Google step (#167) with the real approvals, fetcher, build and scrub list, and
a fake Google and sign-in. What it reports must match what the scrub will use. Every value
is made up; no network."""

from dataclasses import replace
from datetime import timedelta

import pytest
from test_google_fetch import (
    DOC,
    OTHER,
    SHEET,
    TITLE,
    TOKEN,
    UNLISTED,
    WHEN,
    FakeGoogle,
    config_for,
    decide,
    fetches,
    log_types,
)

from diffdata.common import export
from diffdata.discover import references

GONE = "FAKE-DOC-00000000000004"
STOP = "Ctrl+C while the sign-in waits"  # in Step.picks: this sign-in is stopped (#179)


class Step:
    """One export's Google step. `docs` is what Google has; `picks` what each sign-in picks,
    and so what the fake sign-in can reach. Each fetch is an hour after the last."""

    def __init__(self, tmp_path, monkeypatch):
        self.config = config_for(tmp_path)
        self.google = FakeGoogle()
        self.docs: dict[str, dict] = {}
        self.picks: list[set[str]] = []
        self.shown: list[set[str]] = []
        self.said: list[str] = []
        self.asked: list[str] = []
        self.now = WHEN
        real = export.google_fetch.collect

        def sign_in(docs):
            self.shown.append(set(docs))
            picked = self.picks.pop(0)
            if picked == STOP:
                raise export.google_signin.SignInStopped
            self.google.docs = {d: v for d, v in self.docs.items() if d in picked}
            shown = frozenset(docs)
            return export.google_signin.SignedIn(shown, shown & picked, 0, tmp_path)

        def collect(config, **options):
            self.now += timedelta(hours=1)
            return real(config, self.google, TOKEN, lambda _: None, self.now, **options)

        monkeypatch.setattr(export, "load_config", lambda: self.config)
        monkeypatch.setattr(export, "google_client_missing", lambda: None)
        monkeypatch.setattr(export.google_signin, "sign_in", sign_in)
        monkeypatch.setattr(export.google_fetch, "collect", collect)

    def run(self, *answers: str) -> list[str]:
        self.said, self.asked = [], []
        left = list(answers)

        def ask(question: str) -> str:
            self.asked.append(question)
            return left.pop(0)

        step = export.collect_docs(ask, self.said.append)
        start = len(self.said)
        export.say_results(step, self.said.append)
        assert left == []
        for value in (DOC, OTHER, SHEET, UNLISTED, GONE, TITLE):
            assert value not in "\n".join(self.said)
        return self.said[start:]

    def copies(self) -> set[str]:
        """The docs the scrub will make a copy from."""
        found, _ = export.scrub_run.sources(self.config)
        return {source.id for source in found if source.kind == "google-doc"}


@pytest.fixture
def step(tmp_path, monkeypatch):
    return Step(tmp_path, monkeypatch)


def approve(tmp_path, *docs) -> None:
    decide(tmp_path, *[(f"google:{doc}", "approved") for doc in docs])


def test_must_refuse_167_6_mixed_results_are_counted_from_this_fetch(step, tmp_path):
    no_access, deck, broken = (f"FAKE-DOC-0000000000001{n}" for n in range(3))
    approve(tmp_path, DOC, OTHER, GONE, no_access, deck, broken, SHEET)
    log_types(tmp_path, **{SHEET: "google-sheet", deck: "google-file", OTHER: "google-doc"})
    doc = step.google.doc
    step.docs = {DOC: doc(), OTHER: doc(), no_access: doc(), broken: doc()}
    step.docs[deck] = doc(mimeType="application/vnd.google-apps.presentation")
    step.google.fail = {f"files/{no_access}?": [403], f"files/{broken}?": [500] * 4}
    step.picks = [{DOC, GONE, no_access, deck, broken}]  # OTHER wasn't picked
    results = step.run("", "n")
    assert step.shown == [{DOC, OTHER, GONE, no_access, deck, broken}]  # not the Sheet
    assert results == [
        "Google files listed or approved: 7. On this export:",
        "  read: 1",
        "  not picked at sign-in: 1",
        "  picked, but Google said not found: 1",
        "  no permission: 1",
        "  not a Google Doc: 2",
        "  failed for another reason: 1",
        "Not read on this export: 6. Using the copy from an earlier fetch: 0. Never fetched, "
        "so not scrubbed or pushed: 6.",
    ]
    assert step.copies() == {DOC}


def test_must_refuse_167_6_an_earlier_copy_is_said_apart_and_is_what_the_scrub_uses(step, tmp_path):
    approve(tmp_path, DOC, OTHER)
    step.docs = {DOC: step.google.doc()}
    step.picks = [{DOC}, set()]
    assert "  read: 1" in step.run("", "n")
    # Next export: DOC isn't picked. Its newest fetch says "not found", so the reference log
    # counts it as unreachable, but the scrub still uses the copy from the earlier fetch.
    results = step.run("", "n")
    assert "access.json" in fetches(tmp_path)[-1].files
    assert f"google:{DOC}" not in references.google_docs_fetched(tmp_path)[0]
    assert "  read: 0" in results and "  not picked at sign-in: 2" in results
    assert results[-1] == (
        "Not read on this export: 2. Using the copy from an earlier fetch: 1. Never fetched, "
        "so not scrubbed or pushed: 1."
    )
    assert step.copies() == {DOC}


def test_the_retry_leaves_the_doc_read_first_alone_when_its_sign_in_cant_reach_it(step, tmp_path):
    approve(tmp_path, DOC, OTHER)
    step.docs = {DOC: step.google.doc(), OTHER: step.google.doc()}
    step.picks = [{DOC}, {OTHER}]  # after the second, only OTHER can be reached
    results = step.run("", "y")
    assert results == ["Google files listed or approved: 2. On this export:", "  read: 2"]
    assert len(fetches(tmp_path)) == 1 and "access.json" not in fetches(tmp_path)[-1].files
    read, _ = references.google_docs_fetched(tmp_path)
    assert read == {f"google:{DOC}", f"google:{OTHER}"}
    assert step.copies() == {DOC, OTHER}
    # A later export with the saved sign-in: nothing new, so no sign-in and no question.
    step.google.docs = step.docs
    assert step.run("") == ["Google Docs: 2 of 2 read."] and len(step.shown) == 2


def test_must_refuse_167_2_a_picked_doc_that_isnt_approved_gets_no_request(step, tmp_path):
    approve(tmp_path, DOC)
    step.docs = {DOC: step.google.doc(), UNLISTED: step.google.doc()}
    step.picks = [{DOC, UNLISTED}]
    step.run("")
    assert step.google.urls() and not any(UNLISTED in url for url in step.google.urls())
    assert fetches(tmp_path, UNLISTED) == []


def test_a_doc_withdrawn_during_the_sign_in_is_never_asked_for(step, tmp_path, monkeypatch):
    approve(tmp_path, DOC, OTHER)
    step.docs = {DOC: step.google.doc(), OTHER: step.google.doc()}
    step.picks = [{DOC, OTHER}]
    sign_in = export.google_signin.sign_in

    def withdrawn_meanwhile(docs):
        decide(tmp_path, (f"google:{OTHER}", "withdrawn"))
        return sign_in(docs)

    monkeypatch.setattr(export.google_signin, "sign_in", withdrawn_meanwhile)
    results = step.run("")
    assert not any(OTHER in url for url in step.google.urls())
    # It's not the docs that were fetched any more, so every report and count shows (#172).
    assert results[0].startswith("1 doc(s) to fetch")
    assert results[1:] == ["Google files listed or approved: 1. On this export:", "  read: 1"]


def test_only_a_sheet_approved_opens_no_sign_in_and_says_why(step, tmp_path):
    approve(tmp_path, SHEET)
    log_types(tmp_path, **{SHEET: "google-sheet"})
    results = step.run()
    assert step.shown == [] and step.google.requests == []
    assert "  not a Google Doc: 1" in results and "  read: 0" in results


def test_a_doc_fetched_with_nothing_to_build_is_said_to_have_no_copy(step, tmp_path):
    approve(tmp_path, DOC)
    step.docs = {DOC: step.google.doc()}
    step.google.fail = {"/export": [403], "/revisions?": [403]}  # its text can't be had
    step.picks = [{DOC}]
    results = step.run("")
    assert "  read: 0" in results and "  failed for another reason: 1" in results
    assert "Never fetched, so not scrubbed or pushed: 0." in results[-2]
    assert results[-1].startswith("Fetched, but with no copy to scrub or push: 1")
    assert step.copies() == set()


def test_an_old_pick_doesnt_count_for_a_doc_fetched_again_after_a_new_sign_in(step, tmp_path):
    # The first sign-in picks both, and is refused after DOC is read. The second picks only
    # DOC, so OTHER's "not found" is because it wasn't picked, and the retry is offered.
    approve(tmp_path, DOC, OTHER)
    step.docs = {DOC: step.google.doc(), OTHER: step.google.doc()}
    step.google.fail = {f"files/{OTHER}?": [401]}
    step.picks = [{DOC, OTHER}, {DOC}]
    results = step.run("", "n")
    assert len(step.shown) == 2 and len(fetches(tmp_path)) == 1  # DOC isn't fetched again
    assert "  read: 1" in results and "  not picked at sign-in: 1" in results


def test_a_doc_picked_first_and_not_found_keeps_its_result_after_the_retry(step, tmp_path):
    approve(tmp_path, GONE, OTHER)
    step.docs = {OTHER: step.google.doc()}
    step.picks = [{GONE}, {OTHER}]  # GONE isn't picked again, or fetched again
    results = step.run("", "y")
    assert "  read: 1" in results and "  picked, but Google said not found: 1" in results
    assert "  not picked at sign-in" not in "\n".join(results)
    assert sum(GONE in url for url in step.google.urls()) == 1


def test_files_not_known_to_be_docs_are_counted_by_the_sign_in_retry_and_results(step, tmp_path):
    approve(tmp_path, DOC, OTHER, GONE, UNLISTED)
    log_types(tmp_path, **{DOC: "google-doc", GONE: "google-doc", OTHER: "google-file"})
    step.picks = [{DOC}]  # UNLISTED isn't in the log at all
    results = step.run("", "n")
    assert step.shown == [{DOC, OTHER, GONE, UNLISTED}]  # unknown types stay in the list
    note = export.google_fetch.unsure_note(2)
    assert "Google's list shows only Google Docs" in note
    assert step.said.count(note) == 2  # before the sign-in, and before the retry question
    assert results.count(f"    {note}") == 1
    assert results[results.index(f"    {note}") - 1] == "  not picked at sign-in: 3"


def test_files_known_to_be_docs_or_listed_get_no_hint(step, tmp_path):
    step.config = config_for(tmp_path, OTHER)  # listed, with no type in the log
    approve(tmp_path, DOC)
    log_types(tmp_path, **{DOC: "google-doc"})
    step.picks = [set()]
    step.run("", "n")
    assert "may not be" not in "\n".join(step.said)


@pytest.mark.parametrize("answer, shown", [("y", 2), ("n", 1)])
def test_a_later_pick_doesnt_relabel_a_result_from_before_it(
    step, tmp_path, monkeypatch, answer, shown
):
    # OTHER isn't picked, then is withdrawn before the question and approved again while it
    # waits, so the retry shows it but is for GONE only. Its "not found" came before its pick.
    approve(tmp_path, DOC, OTHER, GONE)
    step.docs = {DOC: step.google.doc()}
    step.picks = [{DOC}, {OTHER, GONE}]
    collect = export.google_fetch.collect
    once = []

    def withdraw_after_the_first(config, **options):
        report = collect(config, **options)
        if not once:
            once.append(1)
            decide(tmp_path, (f"google:{OTHER}", "withdrawn"))
        return report

    monkeypatch.setattr(export.google_fetch, "collect", withdraw_after_the_first)

    def ask(question):
        if "weren't picked" in question:
            assert question.startswith("1 approved")
            approve(tmp_path, OTHER)
            return answer
        return ""

    google_step = export.collect_docs(ask, step.said.append)
    assert len(step.shown) == shown
    assert google_step.results[OTHER] == export.google_fetch.NOT_PICKED


def test_after_a_fetch_that_got_no_current_text_the_next_export_signs_in_again(step, tmp_path):
    # Its newest fetch holds its metadata, so it isn't "unreachable", but it wasn't read.
    approve(tmp_path, DOC)
    step.docs = {DOC: step.google.doc()}
    step.google.fail = {"/export": [403], "/revisions?": [403]}
    step.picks = [{DOC}, {DOC}]
    assert "  read: 0" in step.run("")
    assert f"google:{DOC}" in references.google_docs_fetched(tmp_path)[0]
    one_line = ["Google Docs: 1 of 1 read."]
    assert step.run("") == one_line and len(step.shown) == 2
    assert step.run("") == one_line and len(step.shown) == 2  # now it was, so no more


def test_must_refuse_167_6_a_copy_whose_text_isnt_confirmed_is_said_apart(step, tmp_path):
    approve(tmp_path, DOC)
    link = {"text/plain": f"https://docs.google.com/document/d/{DOC}/export"}
    old = {"id": "1", "modifiedTime": "2026-10-01T09:00:00.000Z", "exportLinks": link}
    step.docs = {DOC: step.google.doc(revisions=[old])}
    step.google.fail = {"/export?": [403], "/revisions/load": [403, 403]}
    step.picks = [{DOC}]
    results = step.run("")
    assert step.copies() == {DOC}  # built from the older revision
    assert "  read: 0" in results and "  failed for another reason: 1" in results
    assert "Using the copy from an earlier fetch: 0. Never fetched" in results[-2]
    assert results[-1].startswith("Current text couldn't be confirmed: 1. Their copies may not")


def test_must_refuse_167_6_exports_that_cant_confirm_the_text_all_say_the_same(step, tmp_path):
    # DOC's export is refused. Its changelog is whole, but its newest revision's time isn't
    # exactly the doc's. OTHER is read once, then not picked, so its copy is an earlier one.
    approve(tmp_path, DOC, OTHER)
    log_types(tmp_path, **{DOC: "google-doc", OTHER: "google-doc"})
    off = {"id": "2", "modifiedTime": "2026-10-09T09:00:00.001Z"}
    step.docs = {DOC: step.google.doc(revisions=[off]), OTHER: step.google.doc()}
    step.google.fail = {f"files/{DOC}/export?": [403] * 4}
    step.picks = [{DOC, OTHER}, {DOC}, {DOC}, {DOC}]
    first = step.run("")
    later = [step.run("", "n") for _ in range(3)]
    assert len(step.shown) == 4  # it was never read, so each export opens a sign-in
    assert step.copies() == {DOC, OTHER}
    assert first[1:4] == [
        "  read: 1",
        "  failed for another reason: 1",
        "Not read on this export: 1. Using the copy from an earlier fetch: 0. Never fetched, "
        "so not scrubbed or pushed: 0.",
    ]
    assert later[0][1:5] == [
        "  read: 0",
        "  not picked at sign-in: 1",
        "  failed for another reason: 1",
        "Not read on this export: 2. Using the copy from an earlier fetch: 1. Never fetched, "
        "so not scrubbed or pushed: 0.",
    ]
    warning = (
        "Current text couldn't be confirmed: 1. Their copies may not have it. They may come "
        "from this fetch or an earlier one, so they aren't counted above as earlier copies. "
        "These docs don't count as read."
    )
    assert first[4:] == [warning] == later[0][5:]
    assert later == [later[0]] * 3


@pytest.mark.parametrize("when", ["at the question", "at the retry"])
def test_approvals_that_cant_be_read_arent_called_withdrawn(step, tmp_path, when):
    approve(tmp_path, DOC, OTHER)
    step.docs = {DOC: step.google.doc()}
    step.picks = [{DOC}]

    def ask(question):
        if ("weren't picked" in question) == (when == "at the retry"):
            (tmp_path / "approvals.jsonl").write_text("not JSON\n", encoding="utf-8")
        return "y" if "weren't picked" in question else ""

    google_step = export.collect_docs(ask, step.said.append)
    assert len(step.shown) == (1 if when == "at the retry" else 0)  # nothing to show, so none
    assert export.NONE_READABLE in step.said and export.NONE_LEFT not in step.said
    step.said.clear()
    export.say_results(google_step, step.said.append)
    assert step.said == [export.google_fetch.APPROVALS_UNREADABLE]


# #172: one line when every doc was read and nothing went wrong, else everything


def all_read(step, tmp_path, *docs) -> None:
    """Every doc approved, known to be a Google Doc, there, and picked."""
    approve(tmp_path, *docs)
    log_types(tmp_path, **dict.fromkeys(docs, "google-doc"))
    step.docs = {doc: step.google.doc() for doc in docs}
    step.picks = [set(docs)] * 2


def no_changelog(*docs) -> dict[str, list[int]]:
    return {f"{doc}/revisions/load": [403] for doc in docs}


@pytest.mark.parametrize(
    "without, more",
    [
        ((), ""),
        ((OTHER,), " 1 has no full edit history."),
        ((DOC, OTHER), " 2 have no full edit history."),
    ],
)
def test_when_every_doc_is_read_the_google_step_ends_with_one_line(step, tmp_path, without, more):
    all_read(step, tmp_path, DOC, OTHER, UNLISTED, GONE)
    step.google.fail = no_changelog(*without)
    results = step.run("")
    assert results == [f"Google Docs: 4 of 4 read.{more}"]
    assert step.said[0] == "\n== Google Docs =="
    assert step.said[1].startswith("Signed in.") and step.said[2:] == results


def test_a_doc_never_read_and_withdrawn_since_doesnt_stop_the_one_line(step, tmp_path):
    all_read(step, tmp_path, DOC, OTHER)
    step.picks = [{DOC}, {DOC}]
    assert "  not picked at sign-in: 1" in step.run("", "n")
    decide(tmp_path, (f"google:{OTHER}", "withdrawn"))
    assert step.run("") == ["Google Docs: 1 of 1 read."]


def replay_warning(step, tmp_path, monkeypatch):
    text = step.docs[DOC]["changelog"]
    assert '"ibi": 2' in text
    step.docs[DOC]["changelog"] = text.replace('"ibi": 2', '"ibi": 99')


def unfinished_fetch(step, tmp_path, monkeypatch):
    folder = export.google_fetch.document_dir(tmp_path, "google-doc", DOC)
    (folder / "raw" / "cut-short").mkdir(parents=True)


def unreadable_fetch(step, tmp_path, monkeypatch):
    folder = export.google_fetch.document_dir(tmp_path, "google-doc", DOC) / "raw" / "bad"
    folder.mkdir(parents=True)
    (folder / "fetch.json").write_text("not JSON", encoding="utf-8")


def failed_build(step, tmp_path, monkeypatch):
    def boom(*args):
        raise ValueError

    monkeypatch.setattr(export.google_fetch.google_doc, "write_document", boom)


def with_fail(**fail):
    def change(step, tmp_path, monkeypatch):
        step.google.fail = {k.replace("DOC", DOC): v for k, v in fail["fail"].items()}

    return change


def with_doc(**changes):
    def change(step, tmp_path, monkeypatch):
        step.docs[DOC] = step.google.doc(**changes)

    return change


def unpicked(step, tmp_path, monkeypatch):
    step.picks = [{OTHER}]


def not_found(step, tmp_path, monkeypatch):
    del step.docs[DOC]


def a_sheet_too(step, tmp_path, monkeypatch):
    approve(tmp_path, SHEET)
    log_types(tmp_path, **{DOC: "google-doc", OTHER: "google-doc", SHEET: "google-sheet"})


def over_the_limit(step, tmp_path, monkeypatch):
    monkeypatch.setattr(export.google_signin, "LIMIT", 1)
    step.picks = [{DOC}]


def an_extra_file(step, tmp_path, monkeypatch):
    real = export.google_signin.sign_in
    monkeypatch.setattr(export.google_signin, "sign_in", lambda docs: replace(real(docs), others=1))


def approvals_unread_once(call):
    def change(step, tmp_path, monkeypatch):
        real, calls = export.google_fetch.to_fetch, []

        def to_fetch(config):
            calls.append(1)
            found = real(config)
            return found._replace(approvals_read=False) if len(calls) == call else found

        monkeypatch.setattr(export.google_fetch, "to_fetch", to_fetch)

    return change


def unknown_build_count(step, tmp_path, monkeypatch):
    real = export.google_fetch.google_doc.build

    def build(data):
        counts = real(data)
        counts["a new kind of problem"] = 1
        return counts

    monkeypatch.setattr(export.google_fetch.google_doc, "build", build)


def unknown_report(step, tmp_path, monkeypatch):
    real = export.google_fetch.collect
    monkeypatch.setattr(export.google_fetch, "collect", lambda c, **o: str(real(c, **o)))


def empty_copy(step, tmp_path, monkeypatch):
    real = export.scrub_run.sources

    def sources(config):
        found, skipped = real(config)
        return [source for source in found if source.id != DOC], skipped

    monkeypatch.setattr(export.scrub_run, "sources", sources)


def empty_doc(step, tmp_path, monkeypatch):
    real = export.google_fetch.google_doc.read

    def read(folder, fetches):
        return None if folder.name == DOC else real(folder, fetches)

    monkeypatch.setattr(export.google_fetch.google_doc, "read", read)


NO_TEXT = {"/files/DOC/export?": [403], "/files/DOC/revisions?": [403]}
PROBLEMS = {
    "not picked": (unpicked, ["n"], "  not picked at sign-in: 1"),
    "not found": (not_found, [], "  picked, but Google said not found: 1"),
    "no permission": (with_fail(fail={"files/DOC?": [403]}), [], "  no permission: 1"),
    "a folder": (
        with_doc(mimeType="application/vnd.google-apps.folder"),
        [],
        "  not a Google Doc: 1",
    ),
    "a known Sheet": (a_sheet_too, [], "1 file(s) left out: not a Google Doc"),
    "failed": (with_fail(fail={"files/DOC?": [500] * 4}), [], "Google answered HTTP 500."),
    "no text": (with_fail(fail=NO_TEXT), [], "its text couldn't be fetched, so it doesn't count"),
    "unconfirmed": (
        lambda step, tmp_path, monkeypatch: (
            with_doc(revisions=[{"id": "2", "modifiedTime": "2026-10-09T09:00:00.001Z"}])(
                step, tmp_path, monkeypatch
            ),
            with_fail(fail={"files/DOC/export?": [403]})(step, tmp_path, monkeypatch),
        ),
        [],
        "Current text couldn't be confirmed: 1.",
    ),
    "a part missing": (
        with_fail(fail={"DOC/comments?": [403]}),
        [],
        "its comments couldn't be fetched, so the rest was saved without it.",
    ),
    "a part and the changelog missing": (
        with_fail(fail={"DOC/comments?": [403], "DOC/revisions/load": [403]}),
        [],
        "its comments couldn't be fetched, so the rest was saved without it.",
    ),
    "over the limit": (over_the_limit, [], "  left for a later export: 1"),
    "a replay warning": (replay_warning, [], "replay warning(s): check those docs' versions"),
    "a failed build": (failed_build, [], "2 failed to build."),
    "a skipped build": (unreadable_fetch, [], "1 skipped."),
    "an unfinished fetch": (unfinished_fetch, [], "1 unfinished."),
    "no copy to scrub": (empty_copy, [], "Fetched, but with no copy to scrub or push: 1"),
    "an empty doc": (empty_doc, [], "Fetched, but with no copy to scrub or push: 1"),
    "an extra file sent back": (an_extra_file, [], "Google also sent back 1 other file(s)"),
    "approvals unread when choosing": (approvals_unread_once(1), [], "  read: 2"),
    "approvals unread before signing in": (approvals_unread_once(2), [], "  read: 2"),
    "a new kind of count": (unknown_build_count, [], "  read: 2"),
    "an unknown report": (unknown_report, [], "  read: 2"),
}


@pytest.mark.parametrize("problem", PROBLEMS)
def test_must_refuse_172_1_every_problem_with_a_doc_still_shows_in_full(
    step, tmp_path, monkeypatch, problem
):
    change, answers, shown = PROBLEMS[problem]
    all_read(step, tmp_path, DOC, OTHER)
    change(step, tmp_path, monkeypatch)
    step.run("", *answers)
    text = "\n".join(step.said)
    assert shown in text
    assert "doc(s) to fetch (0 listed," in text and "Built " in text  # collect()'s own report
    assert "Google files listed or approved:" in text and "  read: " in text
    assert "Google Docs: " not in text


def test_must_refuse_172_1_a_doc_left_for_later_that_has_a_copy_still_shows(
    step, tmp_path, monkeypatch
):
    all_read(step, tmp_path, DOC, OTHER)
    step.run("")
    assert step.copies() == {DOC, OTHER}
    monkeypatch.setattr(export.google_signin, "LIMIT", 1)
    results = step.run("")
    assert "  left for a later export: 1" in results
    assert "Google Docs: " not in "\n".join(step.said)


def test_must_refuse_172_1_a_first_fetchs_warning_stays_after_a_clean_retry(step, tmp_path):
    all_read(step, tmp_path, DOC, OTHER)
    step.google.fail = {f"{DOC}/comments?": [403]}
    step.picks = [{DOC}, {OTHER}]
    results = step.run("", "y")
    text = "\n".join(step.said)
    assert "its comments couldn't be fetched" in text and text.count("doc(s) to fetch") == 2
    assert results == ["Google files listed or approved: 2. On this export:", "  read: 2"]


def test_must_refuse_172_1_a_warning_from_before_the_sign_in_ended_isnt_lost(step, tmp_path):
    # DOC is read without its comments, then Google refuses the sign-in. The second fetch is
    # only for OTHER, and is clean.
    all_read(step, tmp_path, DOC, OTHER)
    step.google.fail = {f"{DOC}/comments?": [403], f"files/{OTHER}?": [401]}
    results = step.run("")
    warning = "Approved item a: its comments couldn't be fetched"
    assert sum(warning in said for said in step.said) == 1 and len(step.shown) == 2
    assert results[-2:] == ["Google files listed or approved: 2. On this export:", "  read: 2"]


def test_must_refuse_172_1_a_build_problem_from_before_the_sign_in_ended_isnt_lost(
    step, tmp_path, monkeypatch
):
    all_read(step, tmp_path, DOC, OTHER)
    step.google.fail = {f"files/{OTHER}?": [401, 401]}  # both fetches stop, so neither reports
    failed_build(step, tmp_path, monkeypatch)
    step.run("")
    assert "1 failed to build." in "\n".join(step.said)
    assert "  failed for another reason: 1" in step.said


def test_must_refuse_172_1_a_fetch_that_stops_partway_still_says_what_it_found(
    step, tmp_path, monkeypatch
):
    all_read(step, tmp_path, DOC, OTHER)
    step.google.fail = {f"{DOC}/comments?": [403]}

    def boom(config):
        raise RuntimeError("made up")

    monkeypatch.setattr(export.google_fetch, "build_report", boom)
    step.run("")
    text = "\n".join(step.said)
    assert "its comments couldn't be fetched" in text and "stopped on RuntimeError" in text
    assert "Google Docs: " not in text and "  read: 2" in text


def test_must_refuse_172_1_a_failure_after_a_clean_fetch_shows_everything(
    step, tmp_path, monkeypatch
):
    all_read(step, tmp_path, DOC, OTHER)

    def boom(*args):
        raise RuntimeError("made up")

    monkeypatch.setattr(export, "offer_retry", boom)
    results = step.run("")
    assert any("stopped on RuntimeError" in said for said in step.said)
    assert results[0].startswith("2 doc(s) to fetch") and "  read: 2" in results


def test_must_refuse_172_1_approvals_that_cant_be_read_after_a_clean_fetch_show_everything(
    step, tmp_path
):
    all_read(step, tmp_path, DOC, OTHER)
    step.config = config_for(tmp_path, DOC, OTHER)  # both listed, so both are still counted
    google_step = export.collect_docs(lambda question: "", step.said.append)
    (tmp_path / "approvals.jsonl").write_text("not JSON\n", encoding="utf-8")
    step.said.clear()
    export.say_results(google_step, step.said.append)
    assert step.said[0].startswith("2 doc(s) to fetch")
    assert step.said[1:] == [
        export.google_fetch.APPROVALS_UNREADABLE,
        "Google files listed or approved: 2. On this export:",
        "  read: 2",
    ]


def test_must_refuse_172_1_if_counting_fails_the_held_report_still_shows(
    step, tmp_path, monkeypatch
):
    all_read(step, tmp_path, DOC)
    step.google.fail = no_changelog(DOC)
    google_step = export.collect_docs(lambda question: "", step.said.append)
    assert not any("no whole changelog" in said for said in step.said)

    def boom(config):
        raise RuntimeError("made up")

    monkeypatch.setattr(export.scrub_run, "sources", boom)
    with pytest.raises(RuntimeError):
        export.say_results(google_step, step.said.append)
    text = "\n".join(step.said)
    assert "Approved item a: no whole changelog" in text and "  read: 1" in text
    assert "Google Docs: " not in text
    assert DOC not in repr(google_step)


def test_with_no_fetch_the_results_have_their_heading_once(step, tmp_path):
    all_read(step, tmp_path, DOC)
    for google_step in (export.GoogleStep(), None):  # stopped at the canvases, or at Google
        step.said = []
        google_step = google_step or export.collect_docs(lambda q: "stop", step.said.append)
        export.say_results(google_step, step.said.append)
        assert step.said[0] == "\n== Google Docs ==" and step.said.count(step.said[0]) == 1
        assert "  not asked for on this export: 1" in step.said


# #179: Ctrl+C while the sign-in waits for Google offers a new sign-in, twice at most

NEW = "Open a new Google sign-in? [y/N] "


def test_must_refuse_179_yes_after_ctrl_c_opens_a_new_sign_in_and_reads_the_docs(step, tmp_path):
    approve(tmp_path, DOC, OTHER)
    step.docs = {DOC: step.google.doc(), OTHER: step.google.doc()}
    step.picks = [STOP, {DOC, OTHER}]
    results = step.run("", "y")
    assert step.asked[1:] == [NEW] and len(step.shown) == 2
    assert export.PICK_AGAIN in step.said
    assert step.said.index(export.PICK_AGAIN) > step.said.index(
        "\nThe Google sign-in was stopped, and its link no longer works."
    )
    assert results == ["Google Docs: 2 of 2 read."] and step.copies() == {DOC, OTHER}


def test_must_refuse_179_the_new_sign_in_shows_only_docs_still_approved(
    step, tmp_path, monkeypatch
):
    approve(tmp_path, DOC, OTHER)
    step.docs = {DOC: step.google.doc(), OTHER: step.google.doc()}
    step.picks = [STOP, {DOC, OTHER}]
    sign_in = export.google_signin.sign_in

    def withdrawn_after_the_first(docs):
        try:
            return sign_in(docs)
        except export.google_signin.SignInStopped:  # withdrawn before the new one opens
            decide(tmp_path, (f"google:{OTHER}", "withdrawn"))
            raise

    monkeypatch.setattr(export.google_signin, "sign_in", withdrawn_after_the_first)
    step.run("", "y")
    assert step.shown == [{DOC, OTHER}, {DOC}]
    assert not any(OTHER in url for url in step.google.urls())


@pytest.mark.parametrize("answer", ["", "n", "no", "anything"])
def test_must_refuse_179_no_or_enter_goes_on_to_the_scrub_without_a_fetch(step, tmp_path, answer):
    approve(tmp_path, DOC, OTHER)
    step.docs = {DOC: step.google.doc(), OTHER: step.google.doc()}
    step.picks = [STOP]
    results = step.run("", answer)
    assert step.asked[1:] == [NEW] and len(step.shown) == 1  # and no "weren't picked" offer
    assert step.google.requests == [] and fetches(tmp_path) == []
    assert "No new Google sign-in. Next: the scrub, with what's collected so far." in step.said
    assert export.PICK_AGAIN not in step.said
    assert results == [
        "Google files listed or approved: 2. On this export:",
        "  read: 0",
        "  not asked for on this export: 2",
        "Not read on this export: 2. Using the copy from an earlier fetch: 0. Never fetched, "
        "so not scrubbed or pushed: 2.",
    ]


def test_must_refuse_179_at_most_two_new_sign_ins_in_one_export(step, tmp_path):
    approve(tmp_path, DOC)
    step.docs = {DOC: step.google.doc()}
    step.picks = [STOP, STOP, STOP]
    results = step.run("", "y", "y")
    assert step.asked[1:] == [NEW, NEW] and len(step.shown) == 3  # no third question
    assert "That's 2 new sign-ins. The docs are fetched on a later export." in step.said
    assert "  not asked for on this export: 1" in results and fetches(tmp_path) == []


def test_must_refuse_179_the_two_count_across_the_retry_for_docs_not_picked(step, tmp_path):
    approve(tmp_path, DOC, OTHER)
    step.docs = {DOC: step.google.doc(), OTHER: step.google.doc()}
    # One new sign-in at the first, then the "weren't picked" one is stopped twice.
    step.picks = [STOP, {DOC}, STOP, STOP]
    results = step.run("", "y", "y", "y")
    assert step.asked[1] == NEW and "weren't picked" in step.asked[2]
    assert step.asked[3:] == [NEW] and len(step.shown) == 4  # no third question
    assert "That's 2 new sign-ins. The docs are fetched on a later export." in step.said
    assert "  read: 1" in results and "  not picked at sign-in: 1" in results


@pytest.mark.parametrize("ending", [KeyboardInterrupt, EOFError])
def test_must_refuse_179_ctrl_c_or_ctrl_d_at_the_question_ends_the_export(step, tmp_path, ending):
    approve(tmp_path, DOC)
    step.docs = {DOC: step.google.doc()}
    step.picks = [STOP, {DOC}]
    answers = iter([""])

    def ask(question):
        if question == NEW:
            raise ending
        return next(answers)

    expected = KeyboardInterrupt if ending is KeyboardInterrupt else export.QuestionEnded
    with pytest.raises(expected) as raised:
        export.collect_docs(ask, step.said.append)
    assert not isinstance(raised.value, export.google_signin.SignInStopped)
    assert len(step.shown) == 1 and fetches(tmp_path) == []


@pytest.mark.parametrize("where", ["sign-in", "fetch"])
def test_must_refuse_179_ctrl_c_anywhere_else_ends_the_export_as_before(
    step, tmp_path, monkeypatch, where
):
    approve(tmp_path, DOC)
    step.docs = {DOC: step.google.doc()}
    step.picks = [{DOC}]

    def interrupt(*args, **kwargs):
        raise KeyboardInterrupt

    target = "sign_in" if where == "sign-in" else "collect"
    module = export.google_signin if where == "sign-in" else export.google_fetch
    monkeypatch.setattr(module, target, interrupt)
    with pytest.raises(KeyboardInterrupt):
        step.run("")
    assert step.asked == [step.asked[0]] and NEW not in step.asked
