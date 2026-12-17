# LinkedIn Follower

I built this because I had a spreadsheet of people I wanted to connect with and didn't want to look up every name by hand. It finds profiles and sends connection, friend, or follow requests on LinkedIn, Instagram, Twitter, and Facebook. Give it a spreadsheet and use an account you control.

## Get it running

Install Python 3.11+ and Google Chrome. From the repo folder, copy `.env.example` to `.env`, fill in your `HATZ_API_KEY`, and put your workbook at `data/unenriched.xlsx`.

**Windows (PowerShell)**

```powershell
py -3 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\run.ps1
```

**macOS or Linux**

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
./run.sh
```

The launchers also recognize an existing `venv` and accept the same options as `python run.py`. If PowerShell blocks scripts, run `.\.venv\Scripts\python.exe run.py` instead.

## What I usually change

```sh
python run.py --platform instagram --input outreach.xlsx
python run.py --input outreach.xlsx --organization-column Company --skip-columns Phone Notes --stop-column "Data Confidence"
```

LinkedIn is the default. `--platform` (or `FOLLOWER_PLATFORM` in `.env`) only picks where to **search**. Use `--platform all` to search every registered platform. URLs supplied in the workbook or already cached still open on their own platform. On Facebook the action is **Add Friend** when available, otherwise **Follow**; protected Twitter accounts get a follow request. By default the app uses the `Organization` column, skips `Phone`, and stops reading columns at `Data Confidence`. Use `--stop-column=` to read all columns; that form also works in Windows PowerShell 5.1.

The default order is Yahoo, Brave, then DuckDuckGo. If I set `BRAVE_SEARCH_API_KEY` in `.env`, Follower uses the [Brave Web Search API](https://api-dashboard.search.brave.com/) for the Brave step instead of public Brave, without changing the order.

For workbook lookups, missing employer info is normal on social profiles. Follower searches with the workbook organization first, then retries with just the name. Hatz can use any corroborating detail. Follower accepts a match only when exactly one candidate visibly corroborates a supplied detail; it skips names with no independent evidence or ambiguous common names rather than guess. The stricter company/role check still applies when discovering people at a company in the first place.

## Login and saved progress

Sign into Chrome when the app asks; it checks a platform only when there's something to open there. It waits for login on the selected platform in headed mode, but skips cached items on other platforms if you're signed out there. A login wall or an action limit stops that platform, not the rest of the run.

Profile matches go in `data/<platform>/urlcache.json`. Completion history goes in `data/<platform>/accounts/<profile-key>/succeedlist.csv` so using a different Chrome profile won't skip someone the first account followed. Use a different profile directory for each account; switching accounts inside one Chrome profile shares its history. The default Chrome profile is `data/<platform>/chrome_profile`, except LinkedIn keeps its legacy `data/chrome_profile`. LinkedIn still reads the old cache and the default account's old history, including `suceedlist.csv`.

| Option | What it does |
| --- | --- |
| `--profile-dir` / `CHROME_PROFILE_DIR` | Use a specific Chrome profile for every platform in this run. |
| `--state-dir` | Change the `data` root. |
| `--chrome-path` / `CHROME_PATH` | Set a custom Chrome executable. |
| `CHROME_START_TIMEOUT` | Seconds allowed per Chrome startup attempt (default: 180). A timeout retries once. |
| `--headless` / `CHROME_HEADLESS=1` | Run without a window; sign in first. Headed Chrome on Linux needs a graphical session. |
| `--no-login-wait` | Skip sign-in waits, even on the selected platform. |
| `--engines brave duckduckgo` | Choose which search engines to try. |

Exit codes: `0` = finished (individual profiles can still fail or have no match); `1` = runtime error; `2` = missing Hatz key or invalid options; `3` = at least one platform stopped early; `130` = interrupted. Completed work is saved even if the run stops early.

## Find people at a company

Choose a platform or use `--platform all` to search across platforms. In All mode, `--limit` counts people rather than profiles. To check the matches without opening Chrome or sending connection requests:

```sh
python run.py --platform linkedin --company "Acme" --role recruiter --role "talent partner" --location Toronto --limit 10 --dry-run
```

Location is optional. Hatz checks the public search snippets for evidence of a current role; those snippets can be out of date. I get a list and a `company-search.csv` in my state directory (`data/` by default). I leave off `--dry-run` when I want to process the matches instead of using a workbook.

In the dashboard I switch **Input** to **People search**, choose a search platform, enter comma-separated roles, and hit **Find people**. I review **Profiles** before I hit **Start run**. **Export Excel (.xlsx)** downloads the matches without starting outreach. The file opens on the Results sheet and can be uploaded as-is in Workbook mode to use the saved URLs directly. Workbook column settings are under **Workbook columns**.

**Find all** (CLI: `--find-all` instead of `--limit`) removes the people limit. For each company/role query, it checks public search pages until results repeat or run out (up to 50 pages per provider). Brave gets one pass per role query: with an API key, it can fetch up to 10 pages of 20 results; without a key, it uses one public Brave page. If the pass returns results, that query stops there. If Brave returns nothing or fails before returning results, the search tries the next configured provider. Looking up a matched person on other platforms still uses the normal smaller search. This finds available matches, not everyone at the company.

## Find someone's accounts

This one is experimental. In the dashboard I switch **Input** to **Account search**, keep the platform on **All** or choose one, and enter one person per line:

```text
Todd Chavez | Acme | based in Toronto
Amber Smith
```

The parts are `name | company | info`. Company and info are optional; commas also work for simple lines, but pipes are safer when the info has commas. A name alone rarely has enough evidence, so add any detail I know. Follower accepts a match only when exactly one candidate visibly corroborates a supplied detail; otherwise it skips rather than guess. I review **Profiles** before hitting **Start run** or **Export Excel (.xlsx)**.

## Run it from another computer

I put a long, unique `WEB_PASSWORD` in `.env` on the machine running Chrome, then run `python run.py serve` and open `http://127.0.0.1:8765`.

Over Tailscale I run `python run.py serve --host YOUR_TAILSCALE_IP` instead, then open `http://YOUR_TAILSCALE_IP:8765` from another device on my tailnet. I don't expose the port publicly.

### Sharing through Cloudflare Access

I create a self-hosted Access app for the dashboard hostname, allow only the people who need it, and set `CF_ACCESS_TEAM_DOMAIN` to the Access team hostname and `CF_ACCESS_AUD` to the **Application Audience (AUD)** from that app. Access mode uses the signed Access login instead of `WEB_PASSWORD`; leaving both Access settings blank keeps the single-user dashboard.

I put my admin emails in `WEB_ADMIN_EMAILS`, comma-separated. Everyone starts with their own empty history and Chrome profile, and signs into each platform through the live view. Admins can see run progress and stop runs, but can't open someone else's Chrome or download their results.

One run holds Chrome at a time, including while it waits for sign-in. Other starts join a queue; I can see my position and cancel while I wait. Queued runs are marked interrupted if the server restarts.

## Docker

On my Mac I start Docker Desktop, run `cp .env.example .env`, and set `WEB_PASSWORD` and `HATZ_API_KEY` in `.env`. Then I run `docker compose up --build` and open [localhost:8765](http://localhost:8765). When Chrome asks me to sign in, I use **Take control** in the live view; the run picks up the login automatically, or I can use **Recheck login** for an immediate check.

I use Docker Compose 2.30.0 or newer and leave `WEB_PASSWORD` unquoted in `.env` so characters like `$` are passed through literally.

Compose keeps my Chrome login and run history in named volumes. For Tailscale I add `FOLLOWER_BIND_IP=YOUR_TAILSCALE_IP` to `.env` and open `http://YOUR_TAILSCALE_IP:8765` instead. I keep it off the public internet.

I set `WEB_TRUSTED_PROXIES` (or `serve --trusted-proxies`) to the peer IP the app actually sees: the host's IP for a host-network proxy hitting the published port, or the proxy container's IP or Compose network subnet for a proxy on that network. I keep `WEB_PASSWORD` set, have the proxy preserve `Host` and set `X-Forwarded-Proto`, and only use `*` when the port is private and only trusted proxies can reach it.

## Hacking on it

Platform behavior lives in adapters under `src/linkedin_follower/platforms/`; register new ones in `PLATFORMS` and the platform pickers and `all` mode pick them up. To embed the worker, `Enrichinator.run_parallel()` accepts a stop event and a per-item callback and returns a `RunResult` with completed URLs and any stop reason.

Run the offline tests with `PYTHONPATH=src python -m unittest discover -s tests -v`. In PowerShell, set `$env:PYTHONPATH = 'src'` first, then run the same Python command.
