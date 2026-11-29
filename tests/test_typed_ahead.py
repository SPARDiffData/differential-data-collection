"""Early typing is dropped before the first `diffdata admin optouts` prompt (#167, must-refuse
9), with the same code as the export's questions. Each system's way is simulated, so both run
everywhere, and a real pseudo-terminal runs it where there is one. `gcloud` is a stand-in, and
every ID is made up."""

import json
import os
import select
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_optouts import FakeGcloud, team_optouts_body

from diffdata.common import export, typed_ahead
from diffdata.store import admin

PTY = pytest.mark.skipif(os.name == "nt", reason="Windows has no pty module")


class FakeTerminalError(Exception):
    """Stands in for termios.error, which isn't an OSError."""


class Screen:
    """One terminal: what's typed waits in it until it's read or dropped. `then` is typed
    once the first question shows. `events` is what happened, in order."""

    def __init__(self, then: str = ""):
        self.waiting = ""
        self.then = then
        self.events: list[str] = []

    def ask(self, question: str) -> str:
        self.events.append(question)
        self.waiting, self.then = self.waiting + self.then, ""
        line, end, self.waiting = self.waiting.partition("\n")
        assert end, "it asked again, with nothing typed"
        return line

    def say(self, text: str) -> None:
        self.events.append(text)

    def dropped(self) -> None:
        self.events.append("drop")

    def flush(self, stream, queue) -> None:  # macOS and Linux
        assert (stream, queue) == ("the input", "typed, not read")
        self.waiting = ""
        self.dropped()

    def kbhit(self) -> bool:  # Windows
        if not self.waiting:
            self.dropped()
        return bool(self.waiting)

    def getwch(self) -> str:
        key, self.waiting = self.waiting[0], self.waiting[1:]
        return key


@pytest.fixture(params=["macOS and Linux", "Windows"])
def system(request, monkeypatch):
    """Connect a Screen to drop_typed_ahead() as this system would, whichever one runs the
    tests. admin refuses to run on Windows, so that check is off here."""

    def use(screen: Screen) -> Screen:
        posix = request.param != "Windows"
        fake = SimpleNamespace(
            TCIFLUSH="typed, not read", error=FakeTerminalError, tcflush=screen.flush
        )
        platform = "linux" if posix else "win32"
        stand_in = SimpleNamespace(platform=platform, stdin="the input")
        keys = SimpleNamespace(kbhit=screen.kbhit, getwch=screen.getwch)
        monkeypatch.setattr(typed_ahead, "termios", fake if posix else None)
        monkeypatch.setattr(typed_ahead, "sys", stand_in)
        monkeypatch.setitem(sys.modules, "msvcrt", keys)
        monkeypatch.setattr(admin, "WINDOWS", False)
        return screen

    return use


class SlowGcloud(FakeGcloud):
    """`early` is typed while gcloud reads the team's current list, its last call before the
    prompt. The write's file mode isn't checked here, since Windows has none."""

    def __init__(self, screen: Screen, early: str):
        super().__init__(existing=team_optouts_body(["UFAKE00008"]))
        self.screen, self.early = screen, early

    def __call__(self, args):
        self.screen.events.append("gcloud " + args[1])
        if args[:2] == ["storage", "cp"]:
            self.written = json.loads(Path(args[2]).read_text(encoding="utf-8"))
            return subprocess.CompletedProcess([], 0, stdout="", stderr="")
        done = super().__call__(args)
        if args[:2] == ["storage", "cat"]:
            self.screen.waiting += self.early
        return done


def run_optouts(screen: Screen, early: str = "", yes: bool = True) -> list[str] | None:
    """Run optouts. Returns the IDs it wrote, or None if it wrote nothing."""
    gcloud = SlowGcloud(screen, early)

    def ask_yes(question: str) -> bool:
        screen.events.append("is this right?")
        return yes

    code = admin.optouts(
        "fake-team", "fake-bucket", screen.ask, ask_yes, say=screen.say, gcloud=gcloud
    )
    assert code == (0 if yes else 1)
    return gcloud.written and gcloud.written["slack_opted_out"]


EARLY = ["none\n", "\n", "UFAKE00009\n", "UFAKE00009\n\ny\n", "none", "UFAKE0"]


@pytest.mark.parametrize("early", EARLY)
def test_must_refuse_167_9_nothing_typed_before_the_first_prompt_is_an_answer(system, early):
    screen = system(Screen(then="UFAKE00001\n\n"))
    assert run_optouts(screen, early) == ["UFAKE00008", "UFAKE00001"]
    said = "".join(screen.events)  # it left nothing in the answers, not even an Enter
    assert "That isn't" not in said and "Type the IDs, or none." not in said
    assert screen.waiting == ""
    assert not any("UFAKE00009" in event for event in screen.events)


def test_must_refuse_167_9_early_typing_is_dropped_then_the_prompt_shows_then_its_read(system):
    screen = system(Screen(then="UFAKE00001\n\n"))
    assert run_optouts(screen, "none\n") is not None
    before, after = (
        screen.events[: screen.events.index("drop")],
        screen.events[screen.events.index("drop") :],
    )
    # All the slow work, and the instructions, come first. Then nothing but the prompt.
    assert [e for e in before if e.startswith("gcloud")] == [
        "gcloud managed-folders",
        "gcloud objects",
        "gcloud cat",
    ]
    assert before[-1].startswith("Paste the Slack user IDs")
    assert after[:3] == ["drop", "> ", "> "]
    assert after.index("is this right?") < after.index("gcloud cp")


def test_must_refuse_167_9_an_answer_must_still_be_typed_and_the_list_confirmed(system):
    screen = system(Screen())
    with pytest.raises(AssertionError, match="asked again, with nothing typed"):
        run_optouts(screen, "UFAKE00009\n\ny\n")
    assert "is this right?" not in screen.events and "gcloud cp" not in screen.events
    screen = system(Screen(then="UFAKE00001\n\n"))
    assert run_optouts(screen, yes=False) is None
    assert "is this right?" in screen.events and "gcloud cp" not in screen.events


@pytest.mark.parametrize(
    "pasted, added",
    [
        ("UFAKE00001\nUFAKE00002\nWFAKE00003\n\n", ["UFAKE00001", "UFAKE00002", "WFAKE00003"]),
        ("none\n", []),
        ("\n\nnone\n", []),
        ("\nnot an ID\nUFAKE00001\nUFAKE00001\nUFAKE00002\n\n", ["UFAKE00001", "UFAKE00002"]),
    ],
)
def test_must_refuse_167_9_only_the_first_prompt_drops_so_a_paste_is_kept(system, pasted, added):
    screen = system(Screen(then=pasted))
    assert run_optouts(screen, "UFAKE00009\n") == ["UFAKE00008", *added]
    assert screen.events.count("drop") == 1
    assert screen.events.count("> ") == pasted.count("\n")


def test_the_export_drops_early_typing_before_each_question_as_before(system):
    assert export.drop_typed_ahead is typed_ahead.drop_typed_ahead
    screen = system(Screen(then="maybe\ny\n"))
    screen.waiting = "n\n"
    with pytest.raises(AssertionError, match="nothing typed"):
        export.yes(screen.ask, screen.say, "Go on?")  # the "y" was typed before it asked again
    assert screen.events == [
        "drop", "Go on? [y/n] ", "Please type y or n.", "drop", "Go on? [y/n] ",
    ]  # fmt: skip


# Input that isn't a terminal: nothing is dropped, and what it holds is read as before.


@pytest.mark.parametrize("error", [OSError, ValueError, FakeTerminalError])
def test_input_that_isnt_a_terminal_is_left_alone(system, monkeypatch, error):
    screen = system(Screen())

    def refuse(stream, queue):
        raise error("not a terminal")

    if typed_ahead.termios is not None:
        monkeypatch.setattr(typed_ahead.termios, "tcflush", refuse)
    else:
        # The console has no keys waiting, and the redirected input itself is never read.
        monkeypatch.setattr(sys.modules["msvcrt"], "kbhit", lambda: False)
    assert run_optouts(screen, "UFAKE00001\nUFAKE00002\n\n") == [
        "UFAKE00008",
        "UFAKE00001",
        "UFAKE00002",
    ]


def test_a_real_pipe_keeps_what_it_holds(monkeypatch):
    read, write = os.pipe()
    with os.fdopen(read) as piped:
        with os.fdopen(write, "w") as sender:
            sender.write("UFAKE00001\n")
        if os.name == "nt":  # so a key pressed in the console running the tests isn't taken
            monkeypatch.setitem(sys.modules, "msvcrt", SimpleNamespace(kbhit=lambda: False))
        monkeypatch.setattr(typed_ahead, "sys", SimpleNamespace(platform=sys.platform, stdin=piped))
        typed_ahead.drop_typed_ahead()
        assert piped.readline() == "UFAKE00001\n"


# A real pseudo-terminal, with the real `input`.

# Says when early typing can start, then waits until the test has seen the terminal take it.
WAIT = """
import json, os, subprocess, sys
from functools import partial
from pathlib import Path

def early_typing():
    print("READY:", end="", flush=True)
    assert os.read(int(sys.argv[1]), 1) == b"."
    print(":TAKEN", flush=True)
"""
OPTOUTS = (
    WAIT
    + """
from diffdata import cli
from diffdata.store import admin

def gcloud(args):
    out = "{}"
    if args[:3] == ["storage", "objects", "describe"]:
        out = json.dumps({"generation": "41"})
    if args[:2] == ["storage", "cat"]:
        early_typing()
        out = json.dumps({"format": "diffdata-opted-out", "version": 1,
                          "team": "fake-team", "slack_opted_out": []})
    if args[:2] == ["storage", "cp"]:
        print("WRITTEN", json.loads(Path(args[2]).read_text())["slack_opted_out"])
    return subprocess.CompletedProcess([], 0, stdout=out, stderr="")

admin.optouts = partial(admin.optouts, gcloud=gcloud)
sys.exit(cli.main(["admin", "optouts", "fake-team", "--bucket", "fake-bucket"]))
"""
)
EXPORT = (
    WAIT
    + """
from diffdata.common import export

early_typing()
print("ANSWER", export.yes(input, print, "Go on?"))
"""
)


class RealTerminal:
    """Runs a script with a real pseudo-terminal as its input and output."""

    def __init__(self, script: str, home: Path):
        import pty

        self.master, slave = pty.openpty()
        go_read, self.go = os.pipe()
        env = {**os.environ, "HOME": str(home), "PYTHONUNBUFFERED": "1"}
        self.child = subprocess.Popen(
            [sys.executable, "-c", script, str(go_read)], stdin=slave, stdout=slave, stderr=slave,
            env=env, cwd=home, pass_fds=(go_read,), start_new_session=True,
        )  # fmt: skip
        os.close(slave)
        os.close(go_read)
        self.output = ""

    def wait_for(self, text: str, start: int = 0) -> int:
        """Wait until the screen shows `text` from `start` on. Returns where it ends."""
        deadline = time.monotonic() + 60
        while text not in self.output[start:]:
            assert time.monotonic() < deadline, f"no {text!r} in: {self.output}"
            if select.select([self.master], [], [], 0.1)[0]:
                try:
                    chunk = os.read(self.master, 4096)
                except OSError:  # Linux's end of output
                    chunk = b""
                assert chunk, f"it ended with no {text!r} in: {self.output}"
                self.output += chunk.decode(errors="replace")
        return self.output.index(text, start) + len(text)

    def type(self, text: str) -> None:
        os.write(self.master, text.encode())

    def type_early(self, text: str) -> int:
        """Type `text` while the script is busy. The terminal shows it as it takes it, so
        once it's all shown, it's waiting to be read. Returns where the screen is then."""
        start = self.wait_for("READY:")
        self.type(text)
        self.wait_for(text.replace("\n", "\r\n"), start)
        os.write(self.go, b".")
        return self.wait_for(":TAKEN", start)

    def close(self) -> None:
        if self.child.poll() is None:
            self.child.kill()
        self.child.wait(timeout=60)
        os.close(self.master)
        os.close(self.go)


@pytest.fixture
def real_terminal(tmp_path):
    opened: list[RealTerminal] = []

    def make(script: str) -> RealTerminal:
        opened.append(RealTerminal(script, tmp_path))
        return opened[-1]

    yield make
    for terminal in opened:
        terminal.close()


@PTY
@pytest.mark.parametrize("early", EARLY)
def test_must_refuse_167_9_a_real_terminal_drops_early_typing_and_keeps_a_paste(
    real_terminal, early
):
    terminal = real_terminal(OPTOUTS)
    start = terminal.type_early(early)
    start = terminal.wait_for("private log.", start)
    start = terminal.wait_for("> ", start)
    terminal.type("UFAKE00001\nUFAKE00002\n\n")
    start = terminal.wait_for("is this list right? [y/n] ", start)
    assert "WRITTEN" not in terminal.output
    terminal.type("y\n")
    terminal.wait_for("The producer's next export fetches it.", start)
    assert "WRITTEN ['UFAKE00001', 'UFAKE00002']" in terminal.output
    assert "That isn't a Slack user ID" not in terminal.output
    assert "Type the IDs, or none." not in terminal.output


@PTY
def test_a_real_terminal_drops_what_was_typed_before_the_exports_question(real_terminal):
    terminal = real_terminal(EXPORT)
    start = terminal.type_early("y\n")
    start = terminal.wait_for("Go on? [y/n] ", start)
    terminal.type("n\n")
    terminal.wait_for("ANSWER False", start)
