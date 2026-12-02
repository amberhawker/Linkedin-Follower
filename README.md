# LinkedIn Follower

Finds profiles for names in a spreadsheet, then sends LinkedIn connection requests or follows accounts on Instagram in a dedicated Chrome profile. Use an account you control and follow the platform's rules. The run stops when it detects a platform restriction or a redirect away from profile pages. If a URL redirects to a different profile, the worker discards the cached match and continues without acting on the new profile.

## Install

Install **Python 3.11+** and Google Chrome, then clone the repo. From its directory:

**Windows (PowerShell)**

```powershell
py -3 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
Copy-Item .env.example .env
.\run.ps1
```

**macOS/Linux**

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
cp .env.example .env
./run.sh
```

Before running, set `HATZ_API_KEY` in `.env` (or export it in your environment), and put your spreadsheet at `data/unenriched.xlsx`. Keep the key and spreadsheet private. Both launchers use `.venv` or the existing `venv` layout and accept CLI options. If PowerShell blocks scripts, run the venv's Python executable with `run.py` directly. The launchers don't pull or install updates; rerun the requirements command after updating dependencies.

## Run and configure

```text
python run.py --help
python run.py --input outreach.xlsx --organization-column Company --skip-columns Phone Notes --stop-column "Data Confidence" --engines brave duckduckgo
python run.py --platform instagram --input outreach.xlsx
```

- Defaults: read `data/unenriched.xlsx`, use `Organization` for company names, skip `Phone`, and stop scanning at `Data Confidence`. Pass `--stop-column=` to scan all columns (for example, `.\run.ps1 --stop-column=`). Use this single-argument form on Windows PowerShell 5.1, which drops a separate empty argument. Pass `--skip-columns` with no values to skip none.
- Select `--platform linkedin` or `--platform instagram`. The flag overrides `FOLLOWER_PLATFORM` in your environment or `.env`; LinkedIn is the default. LinkedIn reports sent requests or existing connected/pending states and stops for invitation limits or an email requirement. Instagram reports followed, requested (including a pending request for a private account), already following, or failed. Instagram stops if it detects an action restriction such as “Try Again Later.”
- Chrome normally opens a window. Sign in to the selected platform in that window when prompted; processing resumes after the app verifies the session. Use `--no-login-wait` to fail rather than wait for manual login.
- Stagehand locates standard Chrome installs on Windows/macOS and looks in `PATH` on Linux. Use `--chrome-path` or `CHROME_PATH` for a custom executable. Set `--profile-dir` or `CHROME_PROFILE_DIR` for a different dedicated profile. LinkedIn keeps the existing `data/chrome_profile` by default; Instagram uses `data/instagram/chrome_profile`. Do not reuse a Chrome profile that is already open elsewhere.
- Use `--headless` or `CHROME_HEADLESS=1` only with a profile that is already signed in. Headed mode on Linux needs a graphical session; start the worker with the appropriate `DISPLAY` or `WAYLAND_DISPLAY` environment for that session.
- Use `--state-dir` to change the data root; it defaults to `data`. Each platform writes `urlcache.json` and `succeedlist.csv` under its own subdirectory, such as `data/linkedin/` or `data/instagram/`. Run only one worker per platform state directory and Chrome profile. LinkedIn can still read the old root-level `urlcache.json`, `succeedlist.csv`, and `suceedlist.csv`. An old name-only completion is reused only if it maps to a unique legacy cached URL; Instagram never reads those files.
- Press **Ctrl+C** to stop. An outstanding search/matching HTTP call may take until its timeout to unwind, and a request Chrome already sent cannot be undone.

**CLI exit codes:** `0` means the spreadsheet was processed without stopping early (individual profiles may still fail or have no match); `1` is a runtime error such as an unreadable spreadsheet; `2` is a missing Hatz key or invalid CLI options; `3` means a platform block or sign-in requirement stopped the run; `130` means it was interrupted. Completed profiles are still saved when the run stops early.

A future worker can import `Enrichinator` from `linkedin_follower.Enrich` without starting the CLI and call `await runner.run_parallel(stop_event=event, on_status=callback)`. It returns a `RunResult` with `completed_urls` and `stop_reason` (`None`, `platform_block`, or `cancelled`). Set the `asyncio.Event` to cancel; the synchronous callback gets a `ProfileStatus` for each transition and should return promptly. An `interrupted` status does not confirm whether an action already happened. This repo does not yet include a web app or Docker packaging.

## Adding a platform

Facebook and Twitter/X are not supported yet. To add one, implement `Platform` in `src/linkedin_follower/platforms/` and register it in that package's `PLATFORMS` mapping. Define profile URL validation and canonicalization, the search query and match rule, login verification, and the Stagehand action and status handling (including when to stop). The worker handles the common search, queue, cancellation, and state flow; use the same adapter for `RunState` and `BrowserDriver` when embedding it.

## Offline tests

From the repo root with the requirements installed, put `src` on Python's import path:

```sh
PYTHONPATH=src python -m unittest discover -s tests -v
```

```powershell
$env:PYTHONPATH = 'src'
python -m unittest discover -s tests -v
```
