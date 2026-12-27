# Security and quality review

Reviewed on 26 December 2026 by an AI agent that wrote none of the code under `src/`. No human security professional has reviewed this project. Everything was tested with fake data against a mock Google server on Linux.

**What this review does not cover.** The spreadsheet output (`sheet.py`), the `init` command and the Obsidian views were added afterwards, along with two more read-only calls to Google: `rollUp` for heart rate and `list` for exercise. They have their own tests, and both calls go through the same request guard, but they were not part of this review. The same goes for the estimates and the **Import Takeout** button, which runs `System/update_health.py` from your vault with Python, on the files you choose. Anyone who can edit that script can change what the button runs.

## Result

No critical or high-severity problem was found. The review and its tests found 17 problems, listed below. All are fixed or, in one case, accepted on purpose.

The full test suite passed at the time: 1,591 tests, 178 of them in the three independent QA files. To repeat it:

```sh
uv run --frozen pytest -o addopts= -q
uv run --frozen pytest -o addopts= -q tests/test_e2e.py tests/test_security.py tests/test_review_findings.py
```

## What was checked

- Read-only access: exactly four `.readonly` scopes. A wider grant is refused. A request guard allows only the listed read calls, and was tested against every write method in Google's published API description.
- Secrets: planted fake tokens, client secrets and health values were searched for in logs, reports, the ledger, exceptions, command line errors and MCP errors.
- Notes: handwritten text kept byte for byte, reruns with no change, interrupted runs, an edit during a write, four real processes started at once, broken notes, and symlinks.
- Dates: daylight saving changes, travel, time zone attribution, sleep and SpO2 rules, and results in any order.
- Failures: rate limits, revoked sign-in, partial permissions, a missing vault, a damaged ledger, and a process killed between steps.

## Findings

| Severity | Where | Problem | Status |
|---|---|---|---|
| Medium | `mcp_server.py` | `backfill_health` wrote up to 92 days with no way to preview | Preview option added. It still writes by default, on purpose |
| Medium | `parse.py` | Exercise names could carry Templater, HTML or image markup into a note. The text reaching the note was proven; execution in Obsidian was not tested | Fixed: names are reduced to plain text, at most 80 characters |
| Medium | `fetch.py`, `parse.py` | One malformed record blanked its data type for up to 14 days | Fixed: only the affected date fails, if the date is readable |
| Medium | `engine.py`, `ledger.py` | If the ledger could not be read, the nightly run still marked missed dates as handled | Fixed: the mark stays put |
| Medium | `auth.py` | Token requests obeyed proxy and certificate settings from the environment | Fixed |
| Low to medium | `engine.py`, `health.py` | A killed backfill stopped being reported after the next nightly run | Fixed: reported until its dates are covered |
| Low to medium | `mcp_server.py` | The assistant was not told that exercise names are data, not instructions | Fixed |
| Low | `notes.py` | A kill at one exact moment left a hidden temp file with health data in the vault | Fixed: the next run removes it |
| Low | `notes.py` | The temp copy of a private note was briefly readable by other users of the computer | Fixed |
| Low | `engine.py` | Backfill reported a finished date as ok after its note was deleted | Fixed |
| Low | `client.py` | An id in Google's error details could appear in an error message | Fixed: only known codes are shown |
| Low | `auth.py` | A stray web page request could abort a sign-in. No token was at risk | Fixed |
| Low | `auth.py` | `auth status` failed when all credentials came from the environment | Fixed |
| Low | `config.py` | A date in year 1 caused an internal error | Fixed: dates before 2000 are refused |
| Low | `config.py` | Date input accepted a value outside the strict `YYYY-MM-DD` form | Fixed |
| Low | `.gitignore` | Some generated files with private data were not ignored | Fixed |
| Low | `pyproject.toml` | The build tool `hatchling` was not pinned | Fixed: exact version, without a checksum |

Each finding from the code review has a test in `tests/test_review_findings.py`, except the `hatchling` pin. The strict date and `.gitignore` findings are covered in `tests/test_security.py`.

## Mutation checks

To see whether the tests would notice a mistake, 38 rules were broken on purpose, one at a time, in a separate copy of the final code. The tests caught all 38. Examples: the request guard, the four scopes, the sign-in state check, local dates, the 3-hour sleep rule for SpO2, dry run, backups, the edit conflict check and the run lock. This was a chosen list, not an exhaustive one.

## Dependencies

`pip-audit` reported no known vulnerabilities for the packages in `uv.lock`, or for the development environment. It checks published advisories only, on the day it ran. Every package in `uv.lock` comes from PyPI with a checksum. `hatchling` is pinned to a version but not covered by those checksums. The built wheel contains only the `ghsync` package; the source archive also includes the tests.

## Remaining risks

### AI assistants

- `backfill_health(start, end)` writes up to 92 days as soon as it is called. The tool description tells the assistant to confirm the range first, but ghsync cannot enforce that. An assistant that is mistaken, or misled by text it read elsewhere, could write notes you did not ask for. The limits: only ghsync's own frontmatter keys change, the values come from Google, and the original is backed up before the first change. Requiring approval for this tool in your assistant's settings removes most of the risk.
- Values that ghsync's read tools return go to the assistant's provider.
- Cleaned exercise names can still contain ordinary words, including a sentence that reads like an instruction, or a plain web address.

### Notes

- A value you type into a field that ghsync manages can be cleared later, if Google fills other fields in the same group. The note is backed up first. This is accepted behaviour; see [NOTE_FORMAT.md](NOTE_FORMAT.md).
- Exercise names are cleaned in one place only, when Google's data is read. There is no second check when the note is written.
- There is a very short gap between ghsync's last check of a note and replacing it. An edit saved in that gap would be lost. Unsaved text in an open Obsidian window can also conflict.
- On a disk without hard links, creating a new note has a similar gap.
- New notes get your normal file permissions, so other accounts on the Mac may be able to read them if your vault folder allows it.
- The pilot puts a temporary copy of the note in the system temp folder.
- A dry run takes no lock, so its preview can be out of date if a sync runs at the same time.

### Sign-in

- If a sign-in grants more than the four permissions, ghsync refuses and stores nothing, but does not revoke the grant. It stays active at Google until you remove it from your Google Account's third-party connections page.
- If Google leaves the scope list out of a refresh response, ghsync relies on the scopes saved at sign-in.
- Programs running as you may be able to use ghsync or its saved credentials. ghsync does not defend against malware on your Mac.

### History

- A killed `backfill --force` over dates that were already recorded is only flagged until the next run. A killed backfill is never resumed by itself; run it again.
- If the ledger is damaged and rebuilt, older queued dates are forgotten. ghsync warns about it; run a backfill for the period you care about.

## Tested later on a real account

After the review, ghsync ran on one Mac with one real Google account: Personal mode sign-in, the Keychain, reading about nine months of data, writing the spreadsheet, two launchd runs and the macOS prompt for the Documents folder.

Still not tested for real:

- An External (published, unverified) Google project, sign-in expiry and revocation.
- The daily notes output, partial permissions and Google's rate limits.
- Whether `nutrition.readonly` is enough for every nutrition read. Google's machine-readable API description lists only the write scope for some of these methods, while the reference pages list the read scope.
- iCloud or other vault sync, Linux and Windows.
