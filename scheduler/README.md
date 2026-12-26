# Nightly schedule (off until you turn it on)

Nothing in this project installs or enables a schedule. Do one manual sync first, then follow this page. It assumes you installed with `uv sync --frozen --no-dev` in `~/Developer/google-health-obsidian`. The files here are templates:

- `com.ghsync.nightly.plist.template`: launchd, recommended.
- `crontab.example`: cron, an alternative.

The job runs at 03:30 and again at 12:30, local time. Each run covers the recheck window (default 7 days), every queued, failed or partly read date, and every date missed since the last nightly run. The second run is a harmless repeat that catches late phone syncs and a missed first run.

What happens when the Mac is not awake:

- Asleep at 03:30: launchd starts the job when the Mac wakes, and several missed times become one run ([launchd.plist manual](https://man.freebsd.org/cgi/man.cgi?query=launchd.plist&sektion=5&manpath=macOS+13.6.5)).
- Powered off: the run does not happen until the next scheduled time ([Apple, Scheduling Timed Jobs](https://developer.apple.com/library/archive/documentation/MacOSX/Conceptual/BPSystemStartup/Chapters/ScheduledJobs.html)). The next run fills the gap, even after weeks.
- Logged out: a launchd agent belongs to your login session and does not run ([Apple DTS](https://developer.apple.com/forums/thread/759833?answerId=799329022)). The next run after login fills the gap.

## Before you enable it

1. Keep this repository outside Documents, Desktop, Downloads and iCloud Drive. `~/Developer` is fine. The job starts from the repository, and the launchd manual warns that privacy-sensitive paths in a plist may stop a job from running. Only the vault may stay in Documents.
2. Put the settings in `~/Library/Application Support/ghsync/config.toml`. launchd does not read your shell profile, so variables exported there are not seen.

   ```toml
   vault_path = "/Users/you/Documents/Your Vault"
   output = "spreadsheet"
   sheet_dir = "Health/System"
   timezone = "Europe/London"
   ```

   The setup command in the main README writes this file for you.

3. Check that a manual run works: `.venv/bin/ghsync doctor --online`

## Enable

Run from the repository folder:

```sh
PLIST=~/Library/LaunchAgents/com.ghsync.nightly.plist
mkdir -p ~/Library/LaunchAgents ~/Library/Logs
sed -e "s|__REPO__|$PWD|g" -e "s|__HOME__|$HOME|g" scheduler/com.ghsync.nightly.plist.template > "$PLIST"
chmod 600 "$PLIST"
plutil -lint "$PLIST"
launchctl bootstrap gui/$(id -u) "$PLIST"
```

If the repository path contains `|`, `&`, `<` or `>`, edit the copy by hand instead.

## Verify

Run it once now, the way launchd will run it. A test in Terminal is not enough, because the job has different permissions.

```sh
launchctl kickstart gui/$(id -u)/com.ghsync.nightly
launchctl print gui/$(id -u)/com.ghsync.nightly | grep -E "state|last exit code"
tail -n 20 ~/Library/Logs/ghsync-launchd.log
tail -n 20 ~/Library/Application\ Support/ghsync/ghsync.log
.venv/bin/ghsync status
```

Good: `last exit code = 0`, and `status` shows a recent good nightly run. It warns when the last good nightly is more than 36 hours old.

## Disable

```sh
launchctl bootout gui/$(id -u)/com.ghsync.nightly
rm ~/Library/LaunchAgents/com.ghsync.nightly.plist
```

Notes, credentials and sync history stay. To change the times, edit the plist, run `bootout`, then `bootstrap` again.

## Vault in Documents

macOS asks for your consent before a program may use Documents, Desktop, Downloads, iCloud Drive or network volumes ([Apple Platform Security](https://support.apple.com/en-gb/guide/security/secddd1d86a6/web)). In Terminal, the permission of Terminal counts. Under launchd, Terminal is not involved, so the job can be blocked even though the same command works by hand ([Apple DTS on responsible code](https://developer.apple.com/forums/thread/756510)).

How to recognise it: the log shows `vault_unavailable` or `io_error` with `EPERM`. `EPERM` ("Operation not permitted") points to macOS privacy or a similar system block. `EACCES` ("Permission denied") means ordinary file permissions ([Apple DTS](https://developer.apple.com/forums/thread/678819)). Affected dates are queued or marked failed and are retried after you fix it.

Try these in order:

1. Run the `kickstart` command above while logged in and watch for a dialog that Python wants to access Documents. Choose Allow. macOS shows it only once and remembers the answer. If you refused earlier, open System Settings > Privacy & Security > Files & Folders and turn Documents on for Python.
2. If there is no dialog and no Python entry, find the program that really runs. The `python` in `.venv` is usually a link, and some Pythons start a second program:

   ```sh
   .venv/bin/python -c 'import time; time.sleep(5)' & ps -o comm= -p $!
   ```

   In System Settings > Privacy & Security > Full Disk Access, click +, press Shift-Command-G and enter that path. From macOS 27.3 the Mac may offer to choose specific folders instead: pick only Documents ([Apple Support](https://support.apple.com/en-us/149699)). Then run `kickstart` again.
3. Or move the vault to a folder that is not protected, such as `~/Vaults`, and update `vault_path` and Obsidian. No permission is needed then.

The cost of option 2: macOS cannot tell scripts run by the same Python apart, so every script using that Python gets the access ([Apple DTS](https://developer.apple.com/forums/thread/678819)). Use a Python that only this project uses, choose Documents rather than the full disk where offered, and remove the entry if you stop using the job. After a Python upgrade, macOS may ask again.

If the vault is in iCloud Drive or on an external disk, the same rules apply.

## Keychain from the job

The job is a LaunchAgent, not a LaunchDaemon, because an agent runs in your login session. In an [Apple forum thread](https://developer.apple.com/forums/thread/685967), access to the login Keychain worked from an agent and failed from a daemon, and an Apple engineer advised using an agent. Do not add `SessionCreate`: it broke access in the same test.

Two things can still get in the way:

- A different Python. A Keychain item can be read without a prompt only by the Python that created it ([keyring documentation](https://keyring.readthedocs.io/en/stable/)). Run `.venv/bin/ghsync auth login` from this same folder, so that it uses the job's Python. After a Python upgrade, run `kickstart` once while at the Mac and choose Always Allow.
- A locked Keychain. If you set the login Keychain to lock after inactivity, the job cannot open it at night. Turn that off in Keychain Access or rely on the 12:30 run.

`doctor` in Terminal does not prove that the job can read the Keychain. The `kickstart` test does.

## cron instead

Replace the placeholders in `crontab.example` and add the line with `crontab -e`. Apple calls cron deprecated in favour of launchd, and cron skips runs missed during sleep ([Apple](https://developer.apple.com/library/archive/documentation/MacOSX/Conceptual/BPSystemStartup/Chapters/ScheduledJobs.html)). Dates are still filled in on the next run. cron may also lack access to Documents and the login Keychain, so launchd is the better choice here. Remove the line with `crontab -e` to disable it. Do not use both.

The launchd steps ran on one Mac, with the vault in Documents: macOS asked once for access and later runs finished by themselves. The cron steps are untested.
