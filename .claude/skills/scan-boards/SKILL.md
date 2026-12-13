---
name: scan-boards
description: Read the owner's LinkedIn, Indeed and Naukri job searches in their signed-in Chrome (Claude in Chrome) and add new job listings to JobEngine. Use when the owner clicks "Scan job boards in Chrome" or asks to scan LinkedIn/Indeed/Naukri for JobEngine.
---

# Scan job boards in Chrome for JobEngine

Read-only: open searches and job pages, copy the listing details, apply to **nothing**, click no Apply / Save /
Follow / Message buttons, change no settings. Work at a human pace: a few seconds between pages, at most the page
counts below. If a site shows a CAPTCHA, a sign-in wall or "unusual activity", stop that site and say so.

JobEngine command (Bash, from the project root):

    .venv/Scripts/python.exe -m jobengine.cli agent <command> ...

If the Chrome tools are deferred, load them in ONE ToolSearch call first:
`select:mcp__claude-in-chrome__tabs_context_mcp,mcp__claude-in-chrome__tabs_create_mcp,mcp__claude-in-chrome__tabs_close_mcp,mcp__claude-in-chrome__navigate,mcp__claude-in-chrome__computer,mcp__claude-in-chrome__read_page,mcp__claude-in-chrome__find,mcp__claude-in-chrome__get_page_text`
Start with `tabs_context_mcp` with `createIfEmpty: true` (a new Chrome window of your own) and work in its tab.
If a site needs the owner (sign-in wall, CAPTCHA), leave that tab open, say so, and go on with the other sites.

## Steps

1. `agent searches` → the search URLs, `pages_per_search` and `max_new_jobs`.
2. For each search: open it, read the job cards on up to `pages_per_search` result pages. Collect each card's job
   URL (LinkedIn: `https://www.linkedin.com/jobs/view/<id>`), title, company, location, posted text.
3. `agent known <url1> <url2> …` → drop the URLs JobEngine already has.
4. For the remaining jobs (stop at `max_new_jobs` in total), open the job and read:
   full description text, salary if shown, whether the only way to apply is Easy Apply / Apply on Naukri / Indeed
   Apply (`easy_apply: true`) or it sends you to the company site (`easy_apply: false`; if the employer's URL is
   visible without clicking Apply, put it in `employer_url`). Skip jobs that are clearly not product/UX design roles.
5. Write all of them to `data/inbox/chrome_<yyyymmdd_hhmm>.json` as a JSON list of objects:
   `{"site": "linkedin|indeed|naukri", "url": "...", "title": "...", "company": "...", "location": "...",
     "posted": "3 days ago", "salary": "... or null", "easy_apply": true|false|null, "employer_url": "... or null",
     "description": "full text"}`
6. `agent ingest data/inbox/chrome_<...>.json` → it de-duplicates and scores them. Report its numbers.
