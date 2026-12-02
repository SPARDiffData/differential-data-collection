"""`diffdata export` (#128, revision 2): after day 7, one command does the rest.

It runs in the producer's own terminal, in this order:
  1  checks: setup is done, every channel's 7 days are over, and the team's opt-out list
     can be fetched. Nothing is read from Slack before these pass.
  2  starts Claude Code with `/slack-export test`, then, after a y, with `/slack-export`
  3  starts the consent review (consent/review.py) by itself
  4  more rounds by themselves: `/slack-export` again for newly approved canvases, then the
     review. They stop when no new canvas waits, after 3 rounds, or when the producer types
     stop. Then one Google step for every doc listed or approved (#167): one sign-in, whose
     picker shows only those docs, and the fetch; then, if some weren't picked, one offer to
     sign in again. Ctrl+C while a sign-in waits for Google asks whether to open a new one,
     twice at most; no goes on to the scrub (#179). It ends with one line if every doc was
     read and nothing went wrong, else every report and how many docs had each result
     (#172). The last round doesn't skip it, but stop does: no more canvases, sign-in or
     fetch, and the scrub comes next, with what's collected and approved so far (#165).
     Without a Google client in ~/.diffdata/, or when the sign-in or fetch fails, it says so
     and goes on. A doc with no clean copy saved is never scrubbed or pushed
  5  fetches the opt-out list again, rebuilds if it changed since the build, then scrubs
  6  says how many Google Docs edit histories are ready, which the producer doesn't have to
     read (#175), asks for a typed `push` once they've read the other copies, and pushes this
     scrub only. push() fetches the list once more first
  7  runs clean-history, after the Claude Code it started has ended

Claude Code opens interactively, with only the slash command as its prompt, in the repo
folder, so the repo's rules, hooks and deny list apply. Its environment also has
DIFFDATA_EXPORT=1, which changes only what /slack-export says last: `discover slack channels`
tells it, and it then ends with the line to type to come back here instead of commands to run
(#159). When Claude ends its turn with that line, /slack-export's Stop hook (`discover slack
finished`, claude_finished() here, in the command's frontmatter, so only in a session that
ran it) leaves a mark in a folder this export made for that one
Claude Code, and the export closes it (#161). The mark file holds Claude's last message,
which the export prints after closing it, under "Claude's last message:", then its own next
step (#163): closing Claude clears its screen, and a stop's reason is in that message. The
hook does nothing without DIFFDATA_EXPORT,
or when Claude's last line is anything else, such as a question; Claude Code doesn't run Stop
hooks while it waits on a permission prompt. If the mark never comes (an older Claude Code
without the hook's last_assistant_message), the producer types /exit as before. After Claude
closes, the export says where it is and what comes next. After a stop, it says nothing was
uploaded and offers clean-history, since Claude read the channel. Whether a step worked is
read from the files the export writes (the closed run in slack/runs/), not from what Claude
says. Headless `claude -p` would need a permission flag for the command's tools, which
must-refuse 4 rules out.

Run again after stopping, it starts at the first unfinished step, worked out from files the
tool already writes: an export built after the last complete push (slack/runs/ and pushes/)
means steps 1 and 2 are done. The review, the scrub and the push question always run again.

What it refuses (#128, must-refuse list, approved on 2026-11-26):
  1  to run unless its input and output are a terminal a person types in, or when CLAUDECODE
     is set. .claude/settings.json also denies it to Claude's shell tools
  2  to answer the review: it runs review's own code, with its own terminal check. There's
     no --yes
  3  to push without a `push` typed for this scrub: push() checks the manifest it was typed
     for, under the scrub's lock, and every copy against it
  4  to give Claude more than the slash command: no permission flag, ever
  5  to start Claude before day 7 or without the team's opt-out list
  6  to clear history while the Claude Code it started still runs: each run is waited for
  (7 is the installer's, in PR A.)
  8  to print anything private: every step prints counts, and paths on this computer

And #161's (approved on 2026-11-28): the Stop hook acts only under DIFFDATA_EXPORT, only on
the Claude Code the export started, and never while Claude waits for the person (4); and
clean-history after a stop keeps its own refusals and typed yes (5).

And #163's (approved on 2026-11-28): the message printed after closing Claude is only the
hook's last_assistant_message, written in the mark file when the mark was left (the closing
line matched). Nothing else from Claude's session is read or printed.
"""

import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unicodedata
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from diffdata.collect import google_fetch, google_signin
from diffdata.common import check, history
from diffdata.common.config import ConfigError, channel_id, load_config
from diffdata.common.paths import UnsafeDataDirError
from diffdata.common.typed_ahead import drop_typed_ahead
from diffdata.consent import approvals, review
from diffdata.consent.approvals import ApprovalsError
from diffdata.discover import references, slack_export, slack_inbox, team_optouts
from diffdata.scrub import run as scrub_run
from diffdata.store import push as store_push
from diffdata.store.backend import StoreError

try:
    import termios  # macOS and Linux

    TERMINAL_ERRORS: tuple[type[BaseException], ...] = (
        OSError,
        ValueError,
        AttributeError,
        termios.error,
    )
except ImportError:  # Windows
    termios = None
    TERMINAL_ERRORS = (OSError, ValueError, AttributeError)

REPO = history.REPO
# Set in the environment of the Claude Code this starts, and nowhere else (#159).
EXPORT_ENV = "DIFFDATA_EXPORT"
# What `discover slack channels` prints first when it is set, for /slack-export's last words.
UNDER_EXPORT = "Under diffdata export."
# Where the Stop hook leaves its mark (#161): a file of this name in a folder the export
# made, whose name starts with DONE_PREFIX. Set in the started Claude Code's environment only.
DONE_ENV = "DIFFDATA_EXPORT_DONE"
DONE_PREFIX = "diffdata-export-"
DONE_NAME = "claude-finished"
# /slack-export's last line under the export: after a stop, a test run, or an export.
CLOSING_LINE = "Type /exit to go back to diffdata export."
CLOSING_LINES = frozenset(
    {
        CLOSING_LINE,
        f"{CLOSING_LINE} It asks whether to export now.",
        f"{CLOSING_LINE} The review opens by itself.",
    }
)
POLL_SECONDS = 0.25
GRACE_SECONDS = 1.0  # after the mark, so the last line is on screen before Claude closes
CLOSE_SECONDS = 5.0  # for Claude to close itself before it's killed
# The most of Claude's last message the hook writes, and the export reads back (#163).
MESSAGE_LIMIT = 20_000
LAST_MESSAGE = "Claude's last message:"
ROUNDS = 3
NO_GOOGLE_CLIENT = (
    "The Google Docs listed or approved can't be fetched on this export, because your team "
    "file has no Google client. Ask the project team for one. The export goes on without them, "
    "and they're fetched on a later export once the client is in place."
)
GOOGLE_FAILED = (
    "The Google sign-in or fetch didn't work, so the export goes on without the docs it "
    "didn't fetch. They're fetched on a later export."
)
NOT_TRIED = "not asked for on this export"
NONE_READABLE = (
    "The approvals file next to config.toml can't be read now, and none of these docs are "
    "listed in config.toml, so nothing was opened or fetched."
)
NONE_LEFT = "None of these docs are listed or approved any more, so no sign-in was opened."
NEW_SIGN_INS = 2  # how many new sign-ins Ctrl+C at the wait can lead to, in one export (#179)
PICK_AGAIN = (
    "Select every doc again, also the ones you picked before, so later exports can read them."
)
# How the last lines list the results, in this order.
RESULTS = (
    google_fetch.READ,
    google_fetch.NOT_PICKED,
    google_fetch.PICKED_NOT_FOUND,
    google_fetch.MAYBE_NOT_PICKED,
    google_fetch.NO_PERMISSION,
    google_fetch.NOT_A_DOC,
    google_fetch.OTHER_FAILURE,
    google_fetch.LEFT,
    NOT_TRIED,
)
NOT_A_TERMINAL = (
    "run `uv run diffdata export` yourself, in your own terminal, with Claude Code closed. "
    "It asks for your answers along the way, so only a person typing may run it."
)
AGAIN = "Run uv run diffdata export again to carry on: your review answers so far are kept."
NO_CLAUDE = (
    "Claude Code wasn't found: neither the `claude` command nor the Claude desktop app's copy. "
    "Open Claude Code in this folder and type /slack-export test, then /slack-export. Then run "
    "uv run diffdata export again."
)
ERRORS = (
    ConfigError,
    UnsafeDataDirError,
    ApprovalsError,
    slack_inbox.SlackExportError,
    team_optouts.ListError,
    google_signin.SignInError,
    scrub_run.ScrubError,
    store_push.PushError,
    StoreError,
)

Ask = Callable[[str], str]
Say = Callable[[str], None]
Claude = Callable[[list[str]], object]


class Stop(Exception):
    """The export stops here. The message says why and what to do."""


class GoogleStopped(Exception):
    """A sign-in was stopped with Ctrl+C, and no new one opened: the Google step ends, and
    the scrub comes next, as after `stop` (#179)."""


def by_a_person() -> bool:
    """A terminal a person types in, and not a Claude Code shell (must-refuse 1)."""
    return review.in_terminal(sys.stdin, sys.stdout) and not history.run_by_claude()


def claude_command() -> list[str] | None:
    """The `claude` command (check.claude_path()), else the Claude desktop app's newest
    Claude Code. The app's folder is looked in last: on macOS, listing it can bring up a
    "data from other apps" notice (#159)."""
    found = check.claude_path()
    if found:
        return [found]
    versions, blocked = check.desktop_scan()
    if not versions and blocked:
        # Not "isn't installed": macOS stopped the look, and says how to let it (#160).
        raise Stop(check.DESKTOP_BLOCKED)
    for version in sorted(versions, reverse=True):
        patterns = ("*/claude.app/Contents/MacOS/claude", "claude.exe", "*/claude.exe", "*/claude")
        for pattern in patterns:
            for path in sorted(versions[version].glob(pattern)):
                if path.is_file():
                    return [str(path)]
    return None


def start_claude(argv: list[str]) -> str | None:
    """Claude Code, in this terminal and the repo folder, until it has finished: the Stop
    hook's mark closes it, or the producer types /exit. Only its environment gets EXPORT_ENV
    and DONE_ENV: this process's own stays as it was. Returns Claude's last message from the
    mark (#163), or None if there's no mark."""
    with tempfile.TemporaryDirectory(prefix=DONE_PREFIX) as folder:
        done = Path(folder) / DONE_NAME
        env = {**os.environ, EXPORT_ENV: "1", DONE_ENV: str(done)}
        saved = terminal_state()
        child = subprocess.Popen(argv, cwd=REPO, env=env)
        try:
            if wait_or_close(child, done):
                restore_terminal(saved)
        except BaseException:
            # Ctrl+C here, as subprocess.run did: Claude doesn't outlive the export.
            close(child)
            restore_terminal(saved)
            raise
        return read_mark(done)


def read_mark(done: Path) -> str | None:
    """Claude's last message, as the Stop hook wrote it in the mark (#163, must-refuse 1),
    its last MESSAGE_LIMIT characters at most; None if there's no mark or it can't be read. Nothing
    else from Claude's session is read."""
    try:
        with done.open("rb") as file:
            raw = file.read(MESSAGE_LIMIT * 4)
    except OSError:
        return None
    return raw.decode("utf-8", errors="replace")[-MESSAGE_LIMIT:]


def shown_message(message: str) -> list[str]:
    """Claude's last message as the export prints it: each line indented, with control
    characters (which a terminal could act on) shown as "?", blank lines at either end
    dropped, and the closing line left out: Claude has closed by then."""
    lines = [
        "".join(
            " " if c == "\t" else "?" if unicodedata.category(c).startswith("C") else c
            for c in line
        ).rstrip()
        for line in message.splitlines()
    ]
    while lines and not lines[0]:
        lines.pop(0)
    while lines and not lines[-1]:
        lines.pop()
    if lines and lines[-1].strip("`*_ ") in CLOSING_LINES:
        lines.pop()
        while lines and not lines[-1]:
            lines.pop()
    return [f"  {line}" if line else "" for line in lines]


def wait_or_close(child: subprocess.Popen, done: Path) -> bool:
    """Wait for Claude Code to end. If the Stop hook leaves its mark first, close it. Only
    this child, the one the export started, is ever closed (must-refuse 4). Returns whether
    it was closed here."""
    while True:
        try:
            child.wait(timeout=POLL_SECONDS)
            return False
        except subprocess.TimeoutExpired:
            pass
        if done.exists():
            time.sleep(GRACE_SECONDS)
            if child.poll() is not None:
                return False
            close(child)
            return True


STILL_RUNNING = (
    "Part of Claude Code may still be running in this window. If it stops responding, press "
    "Ctrl+C or close the window, then run uv run diffdata export again."
)


def close(child: subprocess.Popen) -> None:
    """End the Claude Code this started. On macOS and Linux, SIGTERM first, to it and to the
    processes it started (found with pgrep before the signal, #162), so it can put the
    terminal back; then SIGKILL to any still running after CLOSE_SECONDS, and only to those
    (#163). If any survive
    that, one line says what to do. On Windows, which has no such signal for a console
    program, taskkill ends it with any process it started (a claude.cmd's node, say)."""
    if child.poll() is not None:
        return
    if sys.platform == "win32":
        subprocess.run(
            ["taskkill", "/PID", str(child.pid), "/T", "/F"],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            child.wait(timeout=CLOSE_SECONDS)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait()
        return
    family = descendants(child.pid)
    child.send_signal(signal.SIGTERM)
    for pid in family:
        signal_pid(pid, signal.SIGTERM)
    try:
        child.wait(timeout=CLOSE_SECONDS)
    except subprocess.TimeoutExpired:
        child.kill()
        child.wait()
    deadline = time.monotonic() + CLOSE_SECONDS
    while any(alive(pid) for pid in family) and time.monotonic() < deadline:
        time.sleep(POLL_SECONDS)
    for pid in family:
        # Only to one still running: an ended one's number may be another process's by now.
        if alive(pid):
            signal_pid(pid, signal.SIGKILL)
    time.sleep(min(POLL_SECONDS, 0.5) if family else 0)
    if any(alive(pid) for pid in family):
        print(STILL_RUNNING)


def descendants(pid: int, limit: int = 200) -> list[int]:
    """The processes `pid` started, and theirs, from `pgrep -P` (macOS and Linux). Empty if
    pgrep isn't there."""
    found: list[int] = []
    queue = [pid]
    while queue and len(found) < limit:
        try:
            out = subprocess.run(
                ["pgrep", "-P", str(queue.pop())],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            ).stdout
        except (OSError, subprocess.SubprocessError):
            return found
        children = [int(x) for x in out.split() if x.isdigit() and int(x) not in found]
        found += children
        queue += children
    return found


def signal_pid(pid: int, sig: int) -> None:
    try:
        os.kill(pid, sig)
    except OSError:  # gone already, or not ours
        pass


def alive(pid: int) -> bool:
    """Whether a process is still running (a zombie waiting to be reaped counts as gone)."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    try:
        state = subprocess.run(
            ["ps", "-o", "stat=", "-p", str(pid)],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return True
    return bool(state) and not state.startswith("Z")


def terminal_state():
    """This terminal's settings before Claude Code starts, to put back if it's closed from
    here: termios on macOS and Linux, the console modes on Windows. None if not a terminal."""
    try:
        if termios is not None:
            return ("termios", termios.tcgetattr(sys.stdin.fileno()))
        if sys.platform == "win32":
            import ctypes

            kernel = ctypes.windll.kernel32
            modes = []
            for which in (-10, -11):  # standard input, standard output
                handle = kernel.GetStdHandle(which)
                mode = ctypes.c_uint32()
                if not kernel.GetConsoleMode(handle, ctypes.byref(mode)):
                    return None
                modes.append((handle, mode.value))
            return ("console", modes)
    except TERMINAL_ERRORS:
        return None
    return None


# Show the cursor, and turn off bracketed paste, focus reports and the keyboard mode a
# full-screen program may have turned on. A terminal ignores the ones it doesn't know.
RESET = "\x1b[?25h\x1b[?2004l\x1b[?1004l\x1b[<u"


def restore_terminal(saved) -> None:
    """Put the terminal back as it was before Claude Code, after it was closed from here."""
    if saved is None:
        return
    try:
        if saved[0] == "termios":
            termios.tcsetattr(sys.stdin.fileno(), termios.TCSADRAIN, saved[1])
        else:
            import ctypes

            for handle, mode in saved[1]:
                ctypes.windll.kernel32.SetConsoleMode(handle, mode)
        sys.stdout.write(RESET + "\n")
        sys.stdout.flush()
    except TERMINAL_ERRORS:
        pass


def claude_finished(payload: bytes, environ=None) -> int:
    """The Stop hook (#161, must-refuse 4). Claude Code runs it each time Claude ends its
    turn, in a session that ran /slack-export (its frontmatter registers it for the rest of
    the session); it never runs while Claude waits on a permission prompt. It leaves the
    mark only when all of these hold, and otherwise does nothing: DIFFDATA_EXPORT is set, so
    `diffdata export` started this Claude Code; DONE_ENV names a DONE_NAME file in a folder
    the export made; and Claude's message ends as /slack-export ends it once it's done or
    stopped (finished_message()), never with a question. The mark file holds that message
    (#163): it's /slack-export's closing message, written to be shared, with counts only. It
    never closes anything itself: the export closes only the process it started. Always 0,
    so it can't stop Claude."""
    environ = os.environ if environ is None else environ
    if environ.get(EXPORT_ENV) != "1":
        return 0
    done = done_path(environ.get(DONE_ENV))
    if done is None:
        return 0
    try:
        hook = json.loads(payload)
    except ValueError:
        return 0
    if not isinstance(hook, dict) or hook.get("hook_event_name") != "Stop":
        return 0
    message = hook.get("last_assistant_message")
    if not isinstance(message, str):
        return 0
    if not finished_message(message):
        return 0
    # The end is kept: the stop's reason and the closing line are there.
    write_mark(done, message[-MESSAGE_LIMIT:])
    return 0


def write_mark(done: Path, message: str) -> None:
    """Leave the mark with the message in it, in one step: a file written beside it, then
    moved into place, so the export never reads half of it."""
    temp = None
    try:
        handle, temp = tempfile.mkstemp(dir=done.parent, prefix=".mark-")
        # errors="replace": a message Claude Code passes with a lone surrogate still writes.
        with os.fdopen(handle, "w", encoding="utf-8", errors="replace", newline="\n") as file:
            file.write(message)
        os.replace(temp, done)
    except (OSError, ValueError):  # the hook always ends with 0
        pass
    finally:
        if temp is not None:
            try:
                os.unlink(temp)
            except OSError:
                pass


def finished_message(message: str) -> bool:
    """Whether Claude's last message ends as /slack-export ends it once it's done or stopped:
    the closing line as the last paragraph, on its own, with no question mark in the
    paragraph above it (#162), so a question followed by the closing line leaves no mark."""
    paragraphs: list[list[str]] = [[]]
    for line in message.splitlines():
        if line.strip():
            paragraphs[-1].append(line.strip())
        elif paragraphs[-1]:
            paragraphs.append([])
    paragraphs = [p for p in paragraphs if p]
    if not paragraphs or len(paragraphs[-1]) != 1:
        return False
    if paragraphs[-1][0].strip("`*_ ") not in CLOSING_LINES:
        return False
    return len(paragraphs) == 1 or not any("?" in line for line in paragraphs[-2])


def done_path(value) -> Path | None:
    """DONE_ENV's file, if it's a DONE_NAME file in an existing folder the export made in
    the temporary folder. Anything else is refused, so the hook never writes elsewhere."""
    if not isinstance(value, str) or not value:
        return None
    path = Path(value)
    if not path.is_absolute() or path.name != DONE_NAME:
        return None
    folder = path.parent
    try:
        inside = folder.resolve().parent == Path(tempfile.gettempdir()).resolve()
    except OSError:
        return None
    if not (inside and folder.name.startswith(DONE_PREFIX) and folder.is_dir()):
        return None
    return path


def runs(data: Path) -> list[dict]:
    """Every closed export run."""
    found = []
    for path in sorted((slack_inbox.slack_dir(data) / "runs").glob("*.json")):
        try:
            run = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(run, dict):
            found.append(run)
    return found


def built_since(data: Path, started: str, test: bool) -> bool:
    """Whether a test run, or an export, opened after `started`, saved results through the
    hook, and was built. A build with nothing saved means the hook never ran."""
    inbox = slack_inbox.inbox_dir(data)
    return any(
        run.get("closed_why") == "built"
        and str(run.get("started_at", "")) >= started
        and run.get("test") is test
        and any(inbox.glob(f"*/{run.get('run_id')}/*.json"))
        for run in runs(data)
    )


def exported_since_push(data: Path) -> bool:
    """Whether an export was built after the last push that sent everything, its record
    included: then steps 1 and 2 are done, and a run again starts at the review. A run from
    before runs said whether they were tests doesn't count, so a new export is read."""
    pushed = []
    for path in (data / store_push.LOCAL_PUSHES).glob("*.json"):
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if (
            isinstance(record, dict)
            and record.get("complete") is True
            and record.get("record_sent", True) is True
        ):
            pushed.append(str(record.get("pushed_at", "")))
    built = [
        str(run.get("closed_at", ""))
        for run in runs(data)
        if run.get("closed_why") == "built" and run.get("test") is False
    ]
    return max(built, default="") > max(pushed, default="")


def heading(name: str, say: Say) -> None:
    """A step's name. No numbers: a step can repeat or be skipped (#172)."""
    say(f"\n== {name} ==")


def fresh(ask: Ask, question: str) -> str:
    """The answer, typed after the question shows: anything pasted ahead is dropped first."""
    drop_typed_ahead()
    return ask(question).strip().lower()


def yes(ask: Ask, say: Say, question: str) -> bool:
    while True:
        answer = fresh(ask, f"{question} [y/n] ")
        if answer in ("y", "yes"):
            return True
        if answer in ("n", "no"):
            return False
        say("Please type y or n.")


def slack(
    claude: Claude, command: list[str], test: bool, data: Path, ask: Ask, say: Say, then: str
) -> None:
    """One /slack-export in Claude Code. Stops unless its run was built. `then` is what comes
    next, said once Claude has closed. After a stop, it offers clean-history (#161): Claude
    has read the channel, and its history keeps that."""
    prompt = "/slack-export test" if test else "/slack-export"
    started = slack_inbox.utc_iso(datetime.now(UTC))
    preflight(lambda _: None)  # again: config.toml may have changed while a question waited
    heading("Slack test run" if test else "Slack export", say)
    say(
        f"Claude Code opens now and runs {prompt}. When it has finished, it closes and you "
        "come back here. If it doesn't close by itself, type /exit.\n"
        "Claude Code may ask you to sign in the first time. Use the same Claude account as your "
        "Claude app: your Slack connector is on that account."
    )
    # Waited for: Claude has ended when this returns (item 6).
    last = claude([*command, prompt])
    shown = shown_message(last) if isinstance(last, str) else []
    if shown:
        # Closing Claude cleared its screen, so its last message is shown again here (#163).
        say("\n" + "\n".join([LAST_MESSAGE, *shown]))
    if not built_since(data, started, test):
        what = "The test run" if test else "The export"
        where = "above " if shown else ""
        say(
            f"\n{what} didn't finish, so the export stops here. Nothing was uploaded. Claude's "
            f"last message {where}says why: send it to the project team as it is."
        )
        heading("Claude's session history", say)
        drop_typed_ahead()
        history.offer(ask, say, data=data)  # its own typed yes and refusals (must-refuse 5)
        raise Stop(f"stopped. {AGAIN}")
    what = "The test run" if test else "The Slack export"
    say(f"\nBack in diffdata export. {what} is done. Next: {then}")


def ask_review(config, ask: Ask, say: Say) -> None:
    """The review, as `diffdata consent review` runs it, with its own terminal check. Under
    the export it leaves out the hand-run steps: the export says what comes next (#165)."""
    drop_typed_ahead()
    while review.run_review(config, under_export=True) != 0:
        if not yes(ask, say, "The review didn't record anything. Try it again?"):
            raise Stop(f"Stopped. {AGAIN}")


def google_client_missing() -> str | None:
    """What to say when the Google sign-in can't start: no client file in
    ~/.diffdata/, or that folder can't hold a sign-in. None when the client file is there.
    Only looks: nothing is read from the client file here."""
    try:
        home = google_signin.signin_home()
    except google_signin.SignInError as e:  # its message never holds the token
        return f"{e}\n{GOOGLE_FAILED}"
    if not (home / google_signin.CLIENT_FILE).is_file():
        return NO_GOOGLE_CLIENT
    return None


@dataclass
class GoogleStep:
    """What happened to each doc in this export's Google step, in memory only (#167)."""

    chosen: list[str] = field(default_factory=list, repr=False)  # the docs for this export
    signed: google_signin.SignedIn | None = None  # the newest sign-in this time
    results: dict[str, str] = field(default_factory=dict, repr=False)  # each doc's newest
    # Those whose fetch got text that couldn't be confirmed as current.
    unconfirmed: set[str] = field(default_factory=set, repr=False)
    # Those whose newest fetch read them, but without their whole changelog.
    no_changelog: set[str] = field(default_factory=set, repr=False)
    # Reports not shown yet, because nothing has gone wrong so far (#172).
    held: list[str] = field(default_factory=list, repr=False)
    clean: bool = True  # False once anything goes wrong, or may have
    new_sign_ins: int = 0  # opened after a Ctrl+C at the wait (#179)

    def show_held(self, say: Say) -> None:
        held, self.held = self.held, []
        for report in held:
            say(report)

    def was_picked(self, doc: str) -> bool | None:
        """Whether the newest sign-in picked this doc. None if there was none, or it didn't
        show the doc, so nobody knows."""
        if self.signed is None or doc not in self.signed.shown:
            return None
        return doc in self.signed.picked

    def unread(self, docs: list[str]) -> list[str]:
        return [doc for doc in docs if self.results.get(doc) != google_fetch.READ]

    def now(self) -> tuple:
        """config.toml, the chosen docs still listed or approved, and all that to_fetch()
        found, read again now, so a doc withdrawn since isn't shown or asked for
        (must-refuse 1)."""
        config = load_config()
        found = google_fetch.to_fetch(config)
        self.clean &= found.approvals_read
        wanted = {doc for doc, _ in found.docs}
        return config, [doc for doc in self.chosen if doc in wanted], found

    def choose(self) -> None:
        config = load_config()
        found = google_fetch.to_fetch(config)
        self.clean &= found.approvals_read
        docs = google_fetch.first_docs(config.data_dir, found.docs)
        self.chosen = [doc for doc, _ in docs]

    def sign_in(
        self, need: list[str], ask: Ask, say: Say
    ) -> tuple[list[str], frozenset[str]] | None:
        """One sign-in, showing every chosen doc still listed or approved now. Not opened
        when none of `need` is. Returns the docs shown and those picked. Ctrl+C while it
        waits for Google offers a new one, worked out again, NEW_SIGN_INS times in all (#179)."""
        while True:
            _, docs, found = self.now()
            if not set(need) & set(docs):
                say(NONE_LEFT if found.approvals_read else NONE_READABLE)
                return None
            if count := len(found.unsure & set(docs)):
                say(google_fetch.unsure_note(count))
            try:
                self.signed = google_signin.sign_in(docs)
                break
            except google_signin.SignInStopped:
                say("\nThe Google sign-in was stopped, and its link no longer works.")
            if self.new_sign_ins >= NEW_SIGN_INS:
                say(f"That's {NEW_SIGN_INS} new sign-ins. The docs are fetched on a later export.")
                raise GoogleStopped
            try:
                answer = fresh(ask, "Open a new Google sign-in? [y/N] ")
            except EOFError:
                raise QuestionEnded from None
            if answer not in ("y", "yes"):
                raise GoogleStopped
            self.new_sign_ins += 1
            say(PICK_AGAIN)
        self.clean &= not self.signed.others
        say(self.signed.report)
        return docs, self.signed.picked

    def fetch(self, docs, say: Say) -> None:
        """Fetch these docs, and no others. collect() also checks each is still approved.
        Each result is worked out now, with this sign-in's picks, so a later pick never
        changes it. A doc this doesn't get to counts as failed."""
        outcomes = dict.fromkeys(docs, google_fetch.FAILED)
        problems: list[str] = []
        try:
            config = load_config()
            report = google_fetch.collect(
                config, only=docs, outcomes=outcomes, picked=self.was_picked, problems=problems
            )
            self.clean &= getattr(report, "clean", False) is True
            self.held.append(report)
            if not self.clean:
                self.show_held(say)
        except Exception:  # it stopped partway, with no report (#172, must-refuse 1)
            self.clean = False
            self.show_held(say)
            for problem in problems:
                say(problem)
            raise
        finally:
            for doc, outcome in outcomes.items():
                self.results[doc] = google_fetch.result_of(outcome, self.was_picked(doc))
            found = {d for d, o in outcomes.items() if o == google_fetch.UNCONFIRMED}
            self.unconfirmed = (self.unconfirmed - set(outcomes)) | found
            found = {d for d, o in outcomes.items() if o == google_fetch.NO_CHANGELOG}
            self.no_changelog = (self.no_changelog - set(outcomes)) | found


class QuestionEnded(EOFError):
    """Ctrl+D (Ctrl+Z then Enter on Windows) at a question. Not any other EOFError."""


def keep_going(step: Callable[[], object], say: Say) -> bool:
    """Run part of the Google step. If it fails, that's said, and the export goes on (#165).
    What was already read stays read. Only a question that was ended stops the export.
    Returns whether it worked."""
    try:
        step()
        return True
    except (QuestionEnded, GoogleStopped):
        raise
    except google_signin.SignInError as e:  # its message never holds the token or an ID
        say(f"{e}\n{GOOGLE_FAILED}")
    except Exception as e:
        # Its message could hold a path, and so a doc's ID, so only its type is shown.
        say(f"The Google step stopped on {type(e).__name__}.\n{GOOGLE_FAILED}")
    return False


def fetch_google(step: GoogleStep, ask: Ask, say: Say) -> None:
    """The fetch, after a sign-in if any doc's newest saved fetch didn't get its current
    text or find it unchanged. If Google refuses the sign-in, one new sign-in, and only the
    docs not read yet are asked for again: the new one may not reach those the first one
    read."""
    config, docs, found = step.now()
    if not docs:
        say(NONE_LEFT if found.approvals_read else NONE_READABLE)
        return
    new = [doc for doc in docs if not google_fetch.newest_is_read(config.data_dir, doc)]
    if new:
        signed = step.sign_in(new, ask, say)
        if signed is None:
            return
        docs = signed[0]
    try:
        step.fetch(docs, say)
    except google_signin.SignInError:  # the saved sign-in is gone or ran out: once more
        signed = step.sign_in(step.unread(docs), ask, say)
        if signed is not None:
            step.fetch(step.unread(signed[0]), say)


def offer_retry(step: GoogleStep, ask: Ask, say: Say) -> None:
    """Once, if the picker showed docs that weren't picked and so weren't read, offer one
    more sign-in (#167). Only those docs picked this time are fetched. Nothing else is asked
    for again: the new sign-in may not reach a doc read earlier in this export, and saving
    "not found" would hide that it was read."""
    _, docs, found = step.now()
    missed = [doc for doc in docs if step.results.get(doc) == google_fetch.NOT_PICKED]
    if not missed:
        return
    if count := len(found.unsure & set(missed)):
        say(google_fetch.unsure_note(count))
    question = (
        f"{len(missed)} approved or listed doc(s) weren't picked. Sign in again to pick "
        "them? [y/N] "
    )
    try:
        answer = fresh(ask, question)
    except EOFError:
        raise QuestionEnded from None
    if answer not in ("y", "yes"):
        return
    say(PICK_AGAIN)
    signed = step.sign_in(missed, ask, say)
    if signed is not None and (again := set(missed) & signed[1]):
        step.fetch(again, say)


def collect_docs(ask: Ask, say: Say) -> GoogleStep:
    """The one Google step, after the canvas rounds. Returns what happened to each doc."""
    step = GoogleStep()
    step.choose()
    if not step.chosen:
        return step
    heading("Google Docs", say)
    if (why := google_client_missing()) is not None:
        say(why)
        return step
    answer = fresh(
        ask,
        f"Next: fetch {len(step.chosen)} Google Doc(s), with Google's sign-in if it's needed. "
        "Press Enter to go on, or type stop: ",
    )
    if answer == "stop":
        say("No Google sign-in or fetch. Next: the scrub, with what's collected so far.")
        return step
    try:
        for part in (lambda: fetch_google(step, ask, say), lambda: offer_retry(step, ask, say)):
            if not keep_going(part, say):
                step.clean = False
    except GoogleStopped:
        step.clean = False
        say("No new Google sign-in. Next: the scrub, with what's collected so far.")
    return step


def say_results(step: GoogleStep, say: Say) -> None:
    """One line if every file was read and nothing went wrong. Otherwise, or if counting
    stops partway, every report and result (#172, must-refuse 1)."""
    lines: list[str] = []
    short = None
    try:
        short = count_results(step, lines.append)
    finally:
        if short is None:
            step.show_held(say)
            if lines and not step.chosen:  # collect_docs() didn't show it
                heading("Google Docs", say)
            for line in lines:
                say(line)
    if short is not None:
        say(short)


def count_results(step: GoogleStep, say: Say) -> str | None:
    """How many of the files listed or approved now had each result in this export. For
    those not read, how many have a copy from an earlier fetch: the clean copies the scrub
    will use, not the newest fetch, which may only say a doc couldn't be read (#167).
    Returns the one line to show instead, only if all of this is known: there was a fetch,
    nothing went wrong, and it read exactly these files, each with a copy to scrub."""
    config = load_config()
    wanted = google_fetch.to_fetch(config)
    docs = [doc for doc, _ in wanted.docs]
    files = {*docs, *wanted.not_docs}
    if not wanted.approvals_read:
        say(google_fetch.APPROVALS_UNREADABLE)
    if not files:
        return None
    results = {doc: google_fetch.NOT_A_DOC for doc in wanted.not_docs}
    for doc in docs:
        waits = step.chosen and doc not in step.chosen
        results[doc] = step.results.get(doc) or (google_fetch.LEFT if waits else NOT_TRIED)
    counts = Counter(results.values())
    say(f"Google files listed or approved: {len(files)}. On this export:")
    for result in RESULTS:
        if counts[result] or result == google_fetch.READ:
            say(f"  {result}: {counts[result]}")
            unsure = sum(results[doc] == result for doc in wanted.unsure)
            if unsure and result == google_fetch.NOT_PICKED:
                say(f"    {google_fetch.unsure_note(unsure)}")
    copies = {
        source.id
        for source in scrub_run.sources(config)[0]
        if source.kind == google_fetch.google_doc.SOURCE
    }
    read = {doc for doc, result in results.items() if result == google_fetch.READ}
    never = {
        doc for doc in files - read - copies if not google_fetch.ever_fetched(config.data_dir, doc)
    }
    if unread := files - read:
        say(
            f"Not read on this export: {len(unread)}. Using the copy from an earlier fetch: "
            f"{len(unread & copies - step.unconfirmed)}. Never fetched, so not scrubbed or pushed: "
            f"{len(never)}."
        )
    if unconfirmed := unread & copies & step.unconfirmed:
        say(
            f"Current text couldn't be confirmed: {len(unconfirmed)}. Their copies may not have "
            "it. They may come from this fetch or an earlier one, so they aren't counted above "
            "as earlier copies. These docs don't count as read."
        )
    if empty := files - copies - never:
        say(
            f"Fetched, but with no copy to scrub or push: {len(empty)} (an empty doc, or one "
            "that couldn't be built)."
        )
    well = step.clean and step.held and wanted.approvals_read and files <= copies
    if not (well and files == read == set(step.results)):
        return None
    short = f"Google Docs: {len(read)} of {len(files)} read."
    if count := len(read & step.no_changelog):
        short += f" {count} {'has' if count == 1 else 'have'} no full edit history."
    return short


def rounds(config, claude: Claude, command: list[str], ask: Ask, say: Say) -> None:
    """Steps 3 and 4: the review and what it approved. Canvases first, up to ROUNDS times,
    since reading one can turn up more docs to review. Then one Google step for every doc,
    unless the producer typed stop. Then what became of each doc, as counts (#167)."""
    if collect_canvases(config, claude, command, ask, say):
        step = collect_docs(ask, say)
    else:
        step = GoogleStep()  # stop: no sign-in and no fetch (must-refuse 7)
    say_results(step, say)


def collect_canvases(config, claude: Claude, command: list[str], ask: Ask, say: Say) -> bool:
    """The review, then the canvases it approved, up to ROUNDS times. False if the producer
    typed stop: nothing more is collected, and the scrub comes next."""
    data = config.data_dir
    tried: set[str] = set()
    for number in range(ROUNDS + 1):
        heading("Review", say)
        ask_review(config, ask, say)
        canvases = set(approvals.approved_canvases(config) or ())
        canvases -= references.canvases_read(data) | tried
        if not canvases:
            return True
        if number == ROUNDS:
            say(
                f"That's {ROUNDS} rounds. Any canvas still waiting is collected on the next export."
            )
            return True
        answer = fresh(
            ask,
            f"Next: collect {len(canvases)} approved canvas(es), then review again. Press "
            "Enter to go on, or type stop: ",
        )
        if answer == "stop":
            say("No more rounds. Next: the scrub, with what's collected and approved so far.")
            return False
        slack(claude, command, False, data, ask, say, "the review.")
        tried |= canvases
    return True


def preflight(say: Say):
    """Step 1, before anything is read (item 5): setup is done, every channel's 7 days are
    over, and the team's opt-out list is fetched. Returns config.toml read after the fetch,
    so the IDs just fetched are in slack_opted_out."""
    config = load_config()
    gaps = [item for item in check.state_items() if not item.ok]
    if gaps:
        raise Stop("\n".join(["Setup isn't done. Fix these, then run again:", *check.lines(gaps)]))
    shown = {
        (f"The channel in slack_notices entry {n}" if channel_id(key) else f"#{key}"): notice
        for n, (key, notice) in enumerate(config.slack_notices, start=1)
    }
    closes = team_optouts.check_windows(shown, datetime.now(UTC))
    say(team_optouts.fetch_list(config, closes))
    return load_config()


def steps(ask: Ask, say: Say, claude: Claude) -> int:
    heading("Checks", say)
    config = preflight(say)
    data = config.data_dir
    command = claude_command()
    if command is None:
        raise Stop(NO_CLAUDE)
    # 2: the test run, then the export.
    if exported_since_push(data):
        say("Your export is done but not pushed yet, so this carries on from the review.")
    else:
        slack(claude, command, True, data, ask, say, "it asks whether to export now.")
        if not yes(ask, say, "\nThe test run worked. Export now?"):
            say(f"Stopped. Nothing more was read. {AGAIN}")
            return 0
        slack(claude, command, False, data, ask, say, "the review, which opens here by itself.")
    rounds(config, claude, command, ask, say)
    # 5: scrub, rebuilt first if the opt-out list changed since the build. Read again: each
    # /slack-export's start fetches the team's list too.
    heading("Scrub", say)
    # The newest list, or every edit history is held back (#175). Anyone new on it changes
    # config.toml's stamp below, so the build comes first.
    refetched = team_optouts.refetch(load_config())
    config = load_config()
    if scrub_run.saved_left_out(config)[2] != slack_inbox.applied_stamp(data):
        say(slack_export.build(config))
    scrubbed = scrub_run.scrub(config, refetched)
    say(getattr(scrubbed, "short", "") or scrubbed)
    say(
        f"Read the copies:  {data / scrub_run.SCRUBBED}\n"
        f"Check this too:   {data / scrub_run.PRIVATE / scrub_run.FLAGS}"
    )
    if histories := getattr(scrubbed, "histories", ""):
        say(histories)
    # 6: push, after a push typed for this scrub (item 3).
    answered = store_push.manifest_digest(data)
    if answered is None:
        raise Stop(f"The scrub left no manifest, so nothing was sent. {AGAIN}")
    if fresh(ask, "Have you read the copies? Type push to upload them, or Enter to stop: ") != (
        "push"
    ):
        say(f"Nothing was sent. {AGAIN}")
        return 0
    heading("Push", say)
    # Read again: an opt-out added while the question waited makes push refuse these copies.
    report = store_push.push(load_config(), answered=answered)
    say(getattr(report, "short", "") or report)
    # 7: clean-history. Every Claude Code this started has ended (item 6).
    if getattr(report, "complete", False):
        heading("Claude's session history", say)
        drop_typed_ahead()
        return history.clean(ask, say, data=data)
    say(history.LATER)
    return 0


def run(ask: Ask = input, say: Say = print, claude: Claude = start_claude) -> int:
    """The whole of `diffdata export`. Returns the exit code."""
    if not by_a_person():
        say(f"diffdata export: {NOT_A_TERMINAL}")
        return 1
    try:
        return steps(ask, say, claude)
    except Stop as e:
        say(f"diffdata export: {e}")
        return 1
    except ERRORS as e:
        say(f"diffdata export: {e}")
        return 1
    except (KeyboardInterrupt, EOFError):
        say(f"\ndiffdata export: stopped. {AGAIN}")
        return 130
    except Exception as e:
        # Its message or a traceback could quote collected text, so only its type is shown.
        say(f"diffdata export: stopped on an unexpected {type(e).__name__}. {AGAIN}")
        return 1
