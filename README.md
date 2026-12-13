# JobEngine

Local tool that finds Lead / Senior Product Designer roles, scores them against `config/profile.yaml`,
and prepares tailored applications for **Vishnu R Prem** to approve. Nothing is submitted without
approval; approved jobs are applied to by Claude in your own Chrome.

## Setup (Windows)

```powershell
uv sync
uv run playwright install chromium
copy .env.example .env   # then add ANTHROPIC_API_KEY
uv run jobengine check-config
uv run jobengine init-db
```

## Config

| File | Purpose |
|---|---|
| `config/profile.yaml` | Master resume — the only source of facts. Also central email + availability. |
| `config/targeting.yaml` | Titles, locations, compensation targets, rubric weights, sources. |
| `config/companies.yaml` | Company ATS boards to watch (add rows, no code changes). |
| `config/form_answers.yaml` | Reusable form answers; `null` = leave blank and flag. |
| `config/voice.md` | Cover-letter rules. |

## Phase 1 — find and score (read-only)

```powershell
uv run jobengine companies verify --fix   # check every ATS board live; fixes slugs, disables dead ones
uv run jobengine run --limit 60           # discover -> normalize -> dedupe -> filter -> score -> CSV
uv run jobengine top 15                   # best matches
uv run jobengine companies candidates     # new companies seen in aggregator apply links
uv run jobengine companies promote 3 7    # add candidates to config/companies.yaml
```

Output: `runs/<date>/discovery.csv` (column `list`: recommended, below_threshold, secondary_restricted,
filtered_out, duplicate) and `runs/<date>/run_log.json`.

LinkedIn is read from its public signed-out pages; LinkedIn, Indeed and Naukri searches are also read by Claude in
your Chrome (see "Applying with Claude in Chrome"). Instahyre, Bayt, Wellfound, Weekday and WTTJ are import-only.

```powershell
uv run jobengine import-jd --company "Acme" --title "Lead Product Designer" --url "<link>" --file jd.txt
uv run jobengine import-email alerts\          # saved .eml job alerts: lists links, imports public ATS ones
uv run jobengine import-url "https://jobs.lever.co/acme/123"   # public employer/ATS postings only
```

### Scoring without API credit (default)

1. **Rules matcher** (`scorer: rules` in targeting.yaml, model `rules-v2`): free and deterministic. It reads
   the job's requirements against skills derived from profile.yaml, detects years required and hard
   blockers (work authorisation, "no sponsorship", language, degree), estimates a salary band without
   inventing numbers, and lists gaps and portfolio picks.
2. **Claude Code session review**: `uv run jobengine shortlist export`, then ask Claude Code
   "score the JobEngine shortlist"; it writes `runs/<date>/shortlist_scores.json`, then
   `uv run jobengine shortlist import`. Same schema and limits as the API scorer; stored as
   `claude-code-session` and never overwritten by later rules runs.

`scorer: llm` uses the Anthropic API instead (needs credit).

## Step 1 (2026-12-14): cheaper applying, more sources

**Token budget.** Applying used ~2 M tokens per job (one long Claude-in-Chrome run re-reading its history every
step). Now:
- Greenhouse, Lever, Ashby, Rippling, Workable forms are filled and submitted **by code**. Questions code can't
  answer go to the question bank, then to Claude **as text in one call per form** (`agent.answer_model`, default
  haiku): measured ~42 k tokens per form (~2 % of before). Sensitive answers still wait for you.
- Other sites (LinkedIn Easy Apply, company sites) go to Claude in Chrome **one short run per job**
  (`agent.apply_model`, `agent.max_turns_per_job`), no waiting loops, no screenshots unless needed.
- The Chrome board scan reads each result page with one script (~3 steps per page) and never opens Naukri.

**Sources (no AI tokens):** company boards incl. **Workday** (Salesforce, Target, Adobe, Mastercard), Himalayas,
UX Jobs, **We Work Remotely, Jobicy, Arbeitnow**, LinkedIn public listings. Searches run by themselves at
`discover_times` (07:00, 13:00, 19:00) while the dashboard is open. Not used: RemoteOK and Naukri (their robots.txt
turns away AI agents), Remotive (robots.txt disallows its API).

**Send to JobEngine** (dashboard → drag the button to Chrome's bookmarks bar): on any job page you're viewing
(Naukri, Indeed, LinkedIn, Wellfound…) one click saves and scores it; on a search results page it saves every card
to "Saved from lists". Only the page you're looking at is sent, when you click.

## Applying with Claude in Chrome (Phase 5)

JobEngine finds, scores and tailors; **Claude applies in your own Chrome** (Claude in Chrome), on your Claude
subscription — no API key. Any form works: Greenhouse, Lever, Ashby, Workday, company sites, LinkedIn Easy Apply,
Naukri, Indeed.

One-time setup:

```powershell
irm https://claude.ai/install.ps1 | iex   # installs the `claude` command
claude                                     # sign in once, then /exit
```

In Chrome: install the Claude extension and sign in with the same account. Sign in to LinkedIn, Naukri and Indeed
yourself. To let Claude act on those sites without asking each time, allow them in the extension's site permissions.

Daily use (dashboard, `JobEngine.cmd`):

1. **Find new jobs** — company boards, Himalayas, UX Jobs and LinkedIn's public (signed-out) listings.
   **Scan job boards in Chrome** — Claude reads your LinkedIn/Indeed/Naukri searches (`boards.chrome_searches` in
   `config/targeting.yaml`) at human pace and adds new jobs. It applies to nothing.
2. Tick jobs → **Apply with Claude**. Your click is the approval. Claude starts in the background, opens each job in a
   new Chrome tab, fills it from `profile.yaml`, `form_answers.yaml` and learned answers, uploads the tailored resume,
   submits, and records the result. Progress shows at the top of the dashboard; **Stop Claude** ends it.
3. **Questions from application forms** — every new question is saved. Answers from your profile are reused next time
   automatically; sensitive ones (salary, notice, visa, consent, personal) wait there for you to confirm once, then are
   reused. Jobs that stopped on them show "needs your input": confirm the answers and click Apply again.

Claude works in a **new Chrome window of its own**. When a form needs you (CAPTCHA, sign-in, a code, or a
sensitive question), that tab **stays open**: the dashboard shows "⚠ Needs you", Claude goes on with the other
jobs, then waits up to `agent.hold_minutes` (20) for you. Solve the CAPTCHA or answer the question (on the form
or in the dashboard) and Claude fills the rest and submits; if you submit it yourself, Claude sees the
confirmation and marks it applied. Finished it after Claude stopped waiting? Click **I finished it — mark applied**.

Limits: max 10 applications per site per day (`boards.apply_caps`), 45–90 s between applications on the same site.
CAPTCHAs, sign-ins, passwords and one-time codes are always left to you ("needs you").

Claude may only run `jobengine agent …` commands, read files, write to `data/inbox/`, and use Claude in Chrome
(`jobengine/agent_runner.py`). Its instructions are in `.claude/skills/apply-queue` and `.claude/skills/scan-boards`;
each run's log is in `runs/<date>/agent_*.jsonl`.

Indeed and Naukri refuse signed-out access, so they come in only through Chrome. LinkedIn's public listings are
rate-limited: the search stops for the run at LinkedIn's first refusal and tries again next time.

## Phases

Commands for later phases exist but refuse to run until that phase is enabled
(`jobengine/phases.py`). See `uv run jobengine --help`.

## Deviations from the original spec

- PDF rendering uses Playwright Chromium `page.pdf()` instead of WeasyPrint (GTK is unreliable on Windows).
- Account sites are never crawled; jobs enter via URL / alert-email / pasted-description import.
- Rubric replaced by the weights in `targeting.yaml` (seniority 25, skills 25, compensation 20,
  location 15, AI/code 10, company 5); hard eligibility overrides the number.
- Notice period is `null` (pending) and start date provisional; forms leave them blank and flag.
