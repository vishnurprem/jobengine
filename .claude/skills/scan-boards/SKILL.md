---
name: scan-boards
description: Read the owner's LinkedIn and Indeed job searches in their signed-in Chrome (Claude in Chrome) and add the job cards to JobEngine. Use when the owner clicks "Scan job boards in Chrome" or asks to scan LinkedIn/Indeed for JobEngine.
---

# Scan job boards in Chrome for JobEngine (cheap version)

Read-only: open search result pages and copy the job cards. Apply to **nothing**, click no Apply / Save / Follow /
Message buttons, change no settings. **Never open naukri.com** (its robots.txt asks AI agents to stay off; the owner
adds Naukri jobs with the "Send to JobEngine" bookmark). If a site shows a CAPTCHA, sign-in wall or "unusual
activity", stop that site and say so.

**Token budget:** about 3 steps per result page. Do not open individual job pages, do not take screenshots, do not
use `get_page_text` or `read_page` on result pages — the one script below reads every card.

JobEngine command (Bash, from the project root): `.venv/Scripts/python.exe -m jobengine.cli agent <command> ...`
Keep each Bash command simple: it must start with `.venv/Scripts/python.exe -m jobengine.cli agent`.

If the Chrome tools are deferred, load them in ONE ToolSearch call:
`select:mcp__claude-in-chrome__tabs_context_mcp,mcp__claude-in-chrome__navigate,mcp__claude-in-chrome__javascript_tool`
Start with `tabs_context_mcp` with `createIfEmpty: true` (a new Chrome window of your own) and work in its tab.

## Steps

1. `agent searches` → search URLs and `pages_per_search`. Skip any naukri.com URL.
2. For each search URL (and up to `pages_per_search` result pages — for page 2 add `&start=25` on LinkedIn or
   `&start=10` on Indeed):
   a. `navigate` to it.
   b. `javascript_tool` with exactly this code; it returns one line per job card:

      ```js
      [...document.querySelectorAll('a[href]')].filter(a => /jobs\/view\/\d+|viewjob|[?&]jk=/.test(a.href)).slice(0, 60).map(a => { const c = a.closest('li,[data-jk],[class*="job_seen"],[class*="job-card"],[data-job-id]') || a; const t = (c.innerText || '').split('\n').map(s => s.trim()).filter(Boolean).join(' | '); return [a.href.split('#')[0], (a.innerText || '').trim().split('\n')[0], t].map(s => s.replace(/;;|"|`|\$|\n/g, ' ')).join(' ;; '); }).filter((v, i, arr) => arr.indexOf(v) === i).join('\n')
      ```
   c. Save all of them in one step (paste the returned lines as they are, inside double quotes):

          .venv/Scripts/python.exe -m jobengine.cli agent cards --cards "<the lines>"

3. Report the totals from each `agent cards` (new / already had). They appear in the dashboard under
   "Saved from lists"; the owner opens the ones they like and clicks "Send to JobEngine" for the full description.
