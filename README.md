# JobEngine

Local tool that finds Lead / Senior Product Designer roles, scores them against `config/profile.yaml`,
and prepares tailored applications for **Vishnu R Prem** to approve. Nothing is submitted without
approval; account-based sites (LinkedIn, Naukri, Instahyre, Bayt, Wellfound, …) are import-only.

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

**LinkedIn, Naukri, Instahyre, Bayt, Wellfound, Weekday, WTTJ are never fetched automatically.**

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

## Phases

Commands for later phases exist but refuse to run until that phase is enabled
(`jobengine/phases.py`). See `uv run jobengine --help`.

## Deviations from the original spec

- PDF rendering uses Playwright Chromium `page.pdf()` instead of WeasyPrint (GTK is unreliable on Windows).
- Account sites are never crawled; jobs enter via URL / alert-email / pasted-description import.
- Rubric replaced by the weights in `targeting.yaml` (seniority 25, skills 25, compensation 20,
  location 15, AI/code 10, company 5); hard eligibility overrides the number.
- Notice period is `null` (pending) and start date provisional; forms leave them blank and flag.
