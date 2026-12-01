"""The dry-run scripts: they move old settings and data aside, then start the installer.

dry-run.sh runs in a fake home, with a stand-in for curl that gives a made-up installer, so
nothing is downloaded or installed and the real home is never touched. dry-run.ps1 runs on
Windows as `irm … | iex` does, with a stand-in for Invoke-RestMethod. GitHub's Windows runners
are elevated, so there it shows the administrator refusal. .github/scripts/
test-as-non-admin.ps1 runs the rest as a throwaway non-admin user.
"""

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from test_install import (
    INSTALL_SH,
    NONADMIN,
    POSIX,
    SHELLS,
    WINDOWS,
    box,  # noqa: F401  (a fixture)
    calls,
    code_lines,
    elevated,
    run_in_pty,
    stub,
)

ROOT = Path(__file__).resolve().parents[1]
SH, PS1 = ROOT / "dry-run.sh", ROOT / "dry-run.ps1"
MAIN = "https://raw.githubusercontent.com/SPARDiffData/differential-data-collection/main/"
OLD = (".diffdata", "diffdata-data")
RUN = r"\d{4}-\d{6}"


def fill(home: Path, *names: str) -> None:
    for name in names:
        (home / name).mkdir(parents=True)
        (home / name / "kept.txt").write_text(f"made up: {name}", encoding="utf-8")


def check_moved(home: Path, out: str, *names: str) -> str:
    """The run name, once every folder in `names` was renamed with its file, and nothing else
    is in the home."""
    run = re.search(rf"RUN-NAME: ({RUN})\s", out)[1]
    again = out.index("run the dry-run line again")
    assert again < out.index("Anything already moved") < out.index("INSTALLER")
    assert sorted(p.name for p in home.iterdir()) == sorted(f"{n}-before-{run}" for n in names)
    for name in names:
        kept = home / f"{name}-before-{run}" / "kept.txt"
        assert kept.read_text(encoding="utf-8") == f"made up: {name}"
    return run


def check_untouched(home: Path, out: str) -> None:
    assert sorted(p.name for p in home.iterdir()) == sorted(OLD), out
    assert "INSTALLER" not in out and "RUN-NAME" not in out


@pytest.fixture
def home(tmp_path):
    folder = tmp_path / "home"
    folder.mkdir()
    return folder


def run_sh(home: Path, *args: str, script: bytes | None = None, stubs=None, **env: str):
    bin_dir = home.parent / "bin"
    bin_dir.mkdir()
    found = {
        "curl": '#!/bin/sh\necho "$*" > "$ASKED"\n'
        "echo 'echo \"INSTALLER repo=$DIFFDATA_REPO args=$*\"; exit 7'\n"
    }
    for name, text in (found | (stubs or {})).items():
        (bin_dir / name).write_text(text, encoding="utf-8")
        (bin_dir / name).chmod(0o755)
    for tool in ("bash", "date", "id", "mv"):
        if not (bin_dir / tool).exists():
            os.symlink(shutil.which(tool), bin_dir / tool)
    asked = home.parent / "asked.txt"
    full = {"HOME": str(home), "PATH": str(bin_dir), "ASKED": str(asked), **env}
    done = subprocess.run(
        ["/bin/bash", "-s", "--", *args], input=script or SH.read_bytes(), capture_output=True,
        env=full, cwd=home.parent, timeout=60, check=False,
    )  # fmt: skip
    return done.returncode, done.stdout.decode() + done.stderr.decode()


@POSIX
@pytest.mark.parametrize("names", [(), OLD, OLD[:1], OLD[1:]])
def test_sh_moves_what_is_there_then_installs_in_a_new_folder(home, names):
    fill(home, *names)
    code, out = run_sh(home, "/keys/team file.json", DIFFDATA_REPO="/elsewhere")
    run = check_moved(home, out, *names)
    assert f"INSTALLER repo={home}/ddc-{run} args=/keys/team file.json" in out
    assert code == 7  # the installer's own
    asked = (home.parent / "asked.txt").read_text(encoding="utf-8")
    assert asked == f"-fsSL {MAIN}install.sh\n"


@POSIX
def test_sh_moves_links_without_touching_what_they_point_to(home):
    fill(home.parent, "real")
    (home / "diffdata-data").symlink_to(home.parent / "real")
    (home / ".diffdata").symlink_to("missing")
    _, out = run_sh(home)
    assert "INSTALLER" in out
    assert all(p.is_symlink() and "-before-" in p.name for p in home.iterdir())
    assert (home.parent / "real" / "kept.txt").is_file()


@POSIX
@pytest.mark.parametrize(
    "stubs, env, words",
    [
        ({"curl": "#!/bin/sh\necho 'echo INSTALLER'\nexit 22\n"}, {}, "Couldn't download"),
        ({"curl": "#!/bin/sh\n"}, {}, "Couldn't download"),
        ({"id": "#!/bin/sh\necho 0\n"}, {}, "as root"),
        ({}, {"SUDO_USER": "someone"}, "as root"),
        ({}, {"CLAUDECODE": ""}, "not through Claude"),
        ({}, {"HOME": ""}, "home folder"),
        ({}, {"HOME": "/no-such-home"}, "home folder"),
        ({}, {"HOME": "home"}, "home folder"),  # the fake home, as a relative path
    ],
)
def test_sh_stops_before_it_moves_anything(home, stubs, env, words):
    fill(home, *OLD)
    code, out = run_sh(home, stubs=stubs, **env)
    assert code == 1 and words in out and "Nothing was changed" in out, out
    check_untouched(home, out)


@POSIX
@pytest.mark.parametrize("taken", [".diffdata-before-", "diffdata-data-before-", "ddc-"])
def test_sh_never_uses_a_name_that_is_taken(home, taken):
    fill(home, *OLD, taken + "0102-030405")
    stubs = {"date": "#!/bin/sh\necho 0102-030405\n"}
    code, out = run_sh(home, stubs=stubs)
    assert code == 1 and "already there" in out and "INSTALLER" not in out
    assert sorted(p.name for p in home.iterdir()) == sorted([*OLD, taken + "0102-030405"])


@POSIX
def test_sh_stops_before_installing_if_a_folder_cannot_be_moved(home):
    fill(home, *OLD)
    code, out = run_sh(home, stubs={"mv": "#!/bin/sh\nexit 1\n"})
    assert code == 1 and "Couldn't move" in out
    check_untouched(home, out)


@POSIX
def test_sh_cut_short_runs_nothing(home):
    fill(home, *OLD)
    whole = SH.read_bytes()
    _, out = run_sh(home, script=whole[: whole.rindex(b"main")])
    check_untouched(home, out)


@POSIX
def test_sh_with_the_real_installer_starts_setup_with_the_team_file(box):  # noqa: F811
    stub(box["bin"], "curl", f"#!/bin/sh\n/bin/cat '{INSTALL_SH}'\n")
    for tool in ("bash", "date", "mv"):
        os.symlink(shutil.which(tool), box["bin"] / tool)
    code, out = run_in_pty(["/bin/bash"], SH.read_bytes(), box["env"])
    assert code == 0, out
    run = re.search(rf"RUN-NAME: ({RUN})\s", out)[1]
    repo = box["home"] / f"ddc-{run}"
    assert any(
        c.startswith(f"uv run diffdata setup {box['team']} (in ") and c.endswith(f"/{repo.name})")
        for c in calls(box)
    ), calls(box)
    assert "uv stdin is a terminal" in calls(box)
    assert (box["home"] / f".diffdata-before-{run}" / "config.toml").is_file()
    assert not (box["home"] / ".diffdata").exists()


def run_ps1(shell: str, home: Path, download="'made up'", extra="", **env: str) -> str:
    """Run dry-run.ps1 as `irm … | iex` does. `download` is what the stand-in for
    Invoke-RestMethod runs, so nothing is fetched. `extra` runs first. PowerShell makes folders
    in USERPROFILE as it starts, so it starts in a spare fake one, and the script gets `home`."""
    profile = home.parent / "profile"
    profile.mkdir()
    user_folder = env.pop("USERPROFILE", str(home)).replace("'", "''")
    base = {k: v for k, v in os.environ.items() if k not in ("CLAUDECODE", "DIFFDATA_REPO")}
    command = (
        f'function Invoke-RestMethod {{ Write-Host "ASKED $args"; {download} }}; {extra}; '
        f"$env:USERPROFILE = '{user_folder}'; "
        f"Get-Content -Raw -LiteralPath '{PS1}' | Invoke-Expression; "
        'Write-Host "AFTER repo=[$env:DIFFDATA_REPO]"'
    )
    done = subprocess.run(
        [shell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", command],
        capture_output=True, text=True, env={**base, "USERPROFILE": str(profile), **env},
        timeout=180, check=False,
    )  # fmt: skip
    out = done.stdout + done.stderr
    assert "AFTER repo=" in out, out  # the window is still open
    return out


def stopped_as_admin(shell: str, home: Path, out: str) -> bool:
    if not elevated(shell):
        return False
    assert not NONADMIN, "the non-admin run is elevated"
    assert "Don't run this as administrator" in out and "Nothing was changed" in out, out
    assert "ASKED" not in out and "INSTALLER" not in out
    assert not any("-before-" in p.name for p in home.iterdir())
    return True


INSTALLER = "'Write-Host \"INSTALLER repo=$env:DIFFDATA_REPO\"'"


@WINDOWS
@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("names", [(), OLD, OLD[:1], OLD[1:]])
def test_ps1_moves_what_is_there_then_installs_in_a_new_folder(tmp_path, shell, names):
    home = tmp_path / "some [one]"  # brackets are wildcards to PowerShell
    home.mkdir()
    fill(home, *names)
    out = run_ps1(shell, home, INSTALLER, DIFFDATA_REPO="C:\\elsewhere")
    if stopped_as_admin(shell, home, out):
        return
    run = check_moved(home, out, *names)
    assert f"ASKED {MAIN}install.ps1" in out
    assert f"INSTALLER repo={home}\\ddc-{run}" in out
    assert "AFTER repo=[C:\\elsewhere]" in out


@WINDOWS
@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize(
    "download, env, words",
    [
        ("throw 'made up'", {}, "Couldn't download"),
        ("''", {}, "Couldn't download"),
        (INSTALLER, {"CLAUDECODE": "1"}, "not through Claude"),
        (INSTALLER, {"USERPROFILE": "C:\\no-such-folder"}, "user folder"),
    ],
)
def test_ps1_stops_before_it_moves_anything(home, shell, download, env, words):
    fill(home, *OLD)
    out = run_ps1(shell, home, download, **env)
    if not stopped_as_admin(shell, home, out):
        assert words in out and "Nothing was changed" in out, out
        check_untouched(home, out)


@WINDOWS
@pytest.mark.parametrize("shell", SHELLS)
@pytest.mark.parametrize("taken", [".diffdata-before-", "diffdata-data-before-", "ddc-"])
def test_ps1_never_uses_a_name_that_is_taken(home, shell, taken):
    fill(home, *OLD, taken + "0102-030405")
    out = run_ps1(shell, home, INSTALLER, "function Get-Date { '0102-030405' }")
    if elevated(shell):
        assert "Don't run this as administrator" in out
        return
    assert "already in your user folder" in out and "INSTALLER" not in out
    assert sorted(p.name for p in home.iterdir()) == sorted([*OLD, taken + "0102-030405"])


@WINDOWS
@pytest.mark.parametrize("shell", SHELLS)
def test_ps1_stops_before_installing_if_a_folder_cannot_be_moved(home, shell):
    fill(home, *OLD)
    out = run_ps1(shell, home, INSTALLER, "function Rename-Item { throw 'made up' }")
    if not stopped_as_admin(shell, home, out):
        assert "Couldn't move" in out
        check_untouched(home, out)


@pytest.mark.parametrize("path", [SH, PS1], ids=["sh", "ps1"])
def test_the_scripts_only_fetch_the_installer_and_never_delete(path):
    text = path.read_text(encoding="utf-8")
    code = "\n".join(code_lines(path))
    assert re.findall(r"https?://[^\s'\"]+", code) == [f"{MAIN}install{path.suffix}"]
    assert not re.search(r"\b(rm|rmdir|unlink|Remove-Item|del|sudo)\b(?!\.)", code.replace(
        "with sudo", ""), re.IGNORECASE)  # fmt: skip
    assert b"\r\n" not in path.read_bytes()
    assert path != PS1 or not re.search(r"\bexit\b", code, re.IGNORECASE)
    assert text.isascii()  # Windows PowerShell 5.1 misreads anything else
