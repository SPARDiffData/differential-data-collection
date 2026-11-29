"""The export's Google step (#167) with the real approvals, fetcher, build and scrub list, and
a fake Google and sign-in. What it reports must match what the scrub will use. Every value
is made up; no network."""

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
        self.now = WHEN
        real = export.google_fetch.collect

        def sign_in(docs):
            self.shown.append(set(docs))
            picked = self.picks.pop(0)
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
        self.said = []
        left = list(answers)
        step = export.collect_docs(lambda question: left.pop(0), self.said.append)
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
    log_types(tmp_path, **{SHEET: "google-sheet", deck: "google-file"})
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
    assert "  read: 2" in step.run("") and len(step.shown) == 2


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
    assert results == ["Google files listed or approved: 1. On this export:", "  read: 1"]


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
