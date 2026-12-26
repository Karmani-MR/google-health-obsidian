import plistlib
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCHED = ROOT / "scheduler"
TEMPLATE = SCHED / "com.ghsync.nightly.plist.template"
SECRETS = re.compile(r"GOCSPX-|ya29\.|\b1//|client_secret|refresh_token|GHSYNC_CLIENT|GHSYNC_REFRESH|password", re.I)


def plist():
    return plistlib.loads(TEMPLATE.read_bytes())


def test_plist_runs_the_nightly_twice_a_day():
    p = plist()
    assert p["ProgramArguments"] == ["__REPO__/.venv/bin/python", "-m", "ghsync.cli", "nightly"]
    times = [(t["Hour"], t["Minute"]) for t in p["StartCalendarInterval"]]
    assert times[0] == (3, 30) and len(times) == 2 and times[1] > times[0]
    assert all(set(t) == {"Hour", "Minute"} for t in p["StartCalendarInterval"])      # every day
    assert not any(h in (1, 2) for h, _ in times)                                     # DST change hours


def test_plist_is_private_and_does_not_start_by_itself():
    p = plist()
    assert p["RunAtLoad"] is False and "KeepAlive" not in p and "SessionCreate" not in p
    assert p["Umask"] == 0o077
    assert "EnvironmentVariables" not in p


def test_no_secrets_and_no_personal_paths():
    for f in (TEMPLATE, SCHED / "crontab.example"):
        text = f.read_text()
        assert not SECRETS.search(text), f.name
        assert "/Users/" not in text, f.name


def test_nothing_in_the_project_enables_the_schedule():
    """The enable commands exist only as documentation."""
    enable = re.compile(r"launchctl|LaunchAgents|crontab\s+-|crontab\b.*<")
    code = [f for folder in ("src", "scripts") for f in (ROOT / folder).rglob("*")
            if f.suffix in {".py", ".sh", ".toml"}] + [ROOT / "pyproject.toml"]
    assert [f.name for f in code if enable.search(f.read_text())] == []
    assert {f.suffix for f in SCHED.iterdir()} <= {".template", ".example", ".md"}
    assert not any(f.stat().st_mode & 0o111 for f in SCHED.iterdir())


def test_filled_in_with_the_documented_sed_command_it_still_parses(tmp_path):
    out = subprocess.run(["sed", "-e", "s|__REPO__|/fake/my repo|g", "-e", "s|__HOME__|/fake/home|g", TEMPLATE],
                         capture_output=True, check=True).stdout
    p = plistlib.loads(out)
    assert b"__" not in out and p["WorkingDirectory"] == "/fake/my repo"
    assert p["StandardErrorPath"].startswith("/fake/home/Library/Logs/")


def test_readme_covers_enable_disable_verify_and_privacy():
    text = (SCHED / "README.md").read_text()
    for needed in ("launchctl bootstrap", "launchctl bootout", "launchctl kickstart", "Full Disk Access",
                   "EPERM", "support.apple.com", "Keychain"):
        assert needed in text


# Commands as written in hints and docs: after a prompt word, a backtick or the .venv path.
MENTION = re.compile(r"(?:(?:Run: |then |`)ghsync|\.venv/bin/ghsync|-m ghsync\.cli)[ \t]+([a-z][^`\"'\n,.|>&]*)", re.M)
DATES = {"START": "2031-03-01", "END": "2031-03-02", "DATE": "2031-03-01", "$DAY": "2031-03-02", "YYYY-MM-DD": "2031-03-01"}  # any valid date


def mentioned(text):
    for m in MENTION.finditer(text):
        yield [DATES.get(w := word.strip("[]<>"), w) for word in re.split(r" and | then | \(|  +#", m[1])[0].split()]


def documented_commands():
    files = [*(ROOT / "src" / "ghsync").glob("*.py"), *(ROOT / "scripts").glob("*"),
             *SCHED.iterdir(), *(ROOT / "docs").glob("*.md"), *ROOT.glob("*.md")]
    found = [(f.name, c) for f in files for c in mentioned(f.read_text().replace('"$HOME/Documents/My Vault"', "VAULT"))]
    args = plist()["ProgramArguments"]
    return [*found, (TEMPLATE.name, args[args.index("ghsync.cli") + 1:])]


def test_every_command_we_mention_exists():
    from ghsync.cli import build_parser
    found = documented_commands()
    assert {"README.md", "crontab.example", TEMPLATE.name, "health.py", "pilot.py", "engine.py"} <= {f for f, _ in found}
    wrong = []
    for name, args in found:
        try:
            build_parser().parse_args(args)
        except SystemExit:
            wrong.append((name, args))
    assert wrong == []


def test_the_command_check_would_catch_a_wrong_name():
    import pytest
    from ghsync.cli import build_parser
    assert list(mentioned("Run: ghsync health --online")) == [["health", "--online"]]
    with pytest.raises(SystemExit):
        build_parser().parse_args(["health", "--online"])
