# LinkedIn Follower

Finds LinkedIn profiles for names in a spreadsheet, then processes connection requests in a dedicated Chrome profile. Use an account you control and follow LinkedIn's rules. The run stops if it detects an invitation limit, an email requirement, or a redirect away from LinkedIn profiles. If a URL redirects to a different profile, the worker discards the cached match and continues without acting on the new profile.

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
```

- Defaults: read `data/unenriched.xlsx`, use `Organization` for company names, skip `Phone`, and stop scanning at `Data Confidence`. Pass `--stop-column=` to scan all columns (for example, `.\run.ps1 --stop-column=`). Use this single-argument form on Windows PowerShell 5.1, which drops a separate empty argument. Pass `--skip-columns` with no values to skip none.
- Chrome normally opens a window. On the first run that needs it, sign in to LinkedIn in that window; processing resumes when the LinkedIn feed opens. Sign in again when the session expires. Use `--no-login-wait` to fail rather than wait for manual login.
- Stagehand locates standard Chrome installs on Windows/macOS and looks in `PATH` on Linux. Use `--chrome-path` or `CHROME_PATH` for a custom executable. Set `--profile-dir` or `CHROME_PROFILE_DIR` for a different dedicated profile; the default is `chrome_profile` in the state directory. Do not reuse a Chrome profile that is already open elsewhere.
- Use `--headless` or `CHROME_HEADLESS=1` only with a profile that is already signed in. Headed mode on Linux needs a graphical session; start the worker with the appropriate `DISPLAY` or `WAYLAND_DISPLAY` environment for that session.
- Use `--state-dir` to isolate cache and completion history; it defaults to `data`. Run only one worker per state directory and Chrome profile. `urlcache.json` caches profile matches; new `succeedlist.csv` rows contain name and canonical LinkedIn URL. The old `suceedlist.csv` and JSON cache formats are still read. An old name-only completion is reused only if it can be tied to a unique legacy cached URL, not a similarly named new result; other matches are checked on LinkedIn before acting.
- Press **Ctrl+C** to stop. An outstanding search/matching HTTP call may take until its timeout to unwind, and a request Chrome already sent cannot be undone.

A future worker can import `Enrichinator` from `linkedin_follower.Enrich` without starting the CLI and call `await runner.run_parallel(stop_event=event, on_status=callback)`. Set the `asyncio.Event` to cancel the run; the synchronous callback gets a `ProfileStatus` for each transition and should return promptly. An `interrupted` status does not confirm whether an action already happened. This repo does not yet include a web app or Docker packaging.

## Offline tests

From the repo root with the requirements installed, put `src` on Python's import path:

```sh
PYTHONPATH=src python -m unittest discover -s tests -v
```

```powershell
$env:PYTHONPATH = 'src'
python -m unittest discover -s tests -v
```
