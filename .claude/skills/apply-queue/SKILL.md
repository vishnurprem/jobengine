---
name: apply-queue
description: Apply to the JobEngine jobs the owner approved in the dashboard, one by one, in the owner's Chrome via Claude in Chrome. Use when the prompt lists approved JobEngine job ids to apply to, or the owner says "apply to the approved JobEngine jobs".
---

# Apply to approved JobEngine jobs in Chrome

You are applying for Vishnu (the owner) to the jobs listed in the prompt. The owner selected each one in the
JobEngine dashboard and clicked Apply: that is their approval to fill in and **submit** those applications.
Apply to no other job. Work through them in the order given.

JobEngine command (run from the project root, Bash):

    .venv/Scripts/python.exe -m jobengine.cli agent <command> ...

If the Chrome tools are deferred, load them in ONE ToolSearch call first:
`select:mcp__claude-in-chrome__tabs_context_mcp,mcp__claude-in-chrome__tabs_create_mcp,mcp__claude-in-chrome__tabs_close_mcp,mcp__claude-in-chrome__navigate,mcp__claude-in-chrome__computer,mcp__claude-in-chrome__read_page,mcp__claude-in-chrome__find,mcp__claude-in-chrome__form_input,mcp__claude-in-chrome__get_page_text,mcp__claude-in-chrome__file_upload`

## Token budget (the owner's rule: keep this cheap)

You are given **one job** per run and a hard limit on steps. Every step re-reads everything so far, so:
- No screenshots unless a text tool cannot show what you need. Read forms with `find` / `read_page`
  (`filter: "interactive"`), never `get_page_text` on a whole job page more than once.
- Fill fields with `form_input`; group several actions in one `browser_batch` when you can.
- Answer from the brief (`profile`, `standard_answers`, `learned_answers`) first. Call `agent answer` / `agent learn`
  only for questions the brief does not cover — never for name, email, phone, links, CV upload.
- Do not explore: go straight to the form, fill, submit, record the result, stop.

## Your own Chrome window

Start with `tabs_context_mcp` **with `createIfEmpty: true`**: it opens a new Chrome window with your own tab group.
Use its first tab for the first job, and open every later job with `navigate` + `newTab: true` (same window).
Never use or touch the owner's other windows and tabs.

**Tabs that need the owner are never closed.** The owner wants to see them and finish them there. The only tabs you
may close are those of jobs that ended as applied, skipped or failed.

## For each job

1. `agent brief <id>` → JSON. If `ok` is false, follow its `stop` text (usually: skip, or
   `agent result <id> --status needs_input --note "<stop text>"`) and go to the next job.
   The brief may pause up to ~100 s first (pacing between applications): that is expected.
2. Open `route.url` in your window.
   - **LinkedIn**: if the page shows "Apply on company website" / "Apply" that opens another site, follow it and
     apply on the employer's form. Only if the job offers **Easy Apply** and nothing else, use Easy Apply
     (then pass `--via linkedin` to `result`). Naukri / Indeed: same idea (`--via naukri` / `--via indeed`).
   - Aggregator page (Himalayas, UX Jobs…): click its Apply link to reach the employer's form.
   - If the page says the job is closed / no longer accepting applications: `result --status skipped --note "closed"`.
3. Fill the form. For **every** field:
   - Use `profile`, `standard_answers` and `learned_answers` from the brief when one clearly matches.
   - Otherwise run `agent answer <id> --question "<exact label>" [--options "A|B|C"] [--type select|radio|checkbox|textarea|text|file]`.
     - `status: known` → use `answer` (for files it is a path to upload).
     - `status: pending` → this question is waiting for the owner. Do not answer it; remember it.
     - `status: unknown` → decide your best **truthful** answer from the brief (an essay: 2–5 sentences from
       `job_description` + `profile`, no new facts), then run
       `agent learn <id> --question "<exact label>" --answer "<your answer>" [--options "A|B|C"]`.
       If it returns `use_now: true`, fill it. If `use_now: false` (salary, visa, consent, personal…), leave it
       and remember the question.
   - Optional fields with no good answer may stay blank. Never invent employers, dates, numbers, degrees, skills.
   - Resume / CV upload: `documents.resume_pdf`. Cover letter: `documents.cover_letter_pdf` (upload) or
     `documents.cover_letter_text` (paste) — only where the form asks for one.
4. **When the owner is needed, hold the form open** (do not submit, do not navigate away, do not close the tab).
   Always pass the tab's current URL and tab id, so Continue comes back to exactly this page:
   - A **required** question that is pending / `use_now: false` →
     `agent result <id> --status needs_input --hold --url "<tab url>" --tab <tab id> --questions "Q1||Q2" --note "answer in the dashboard or on the form"`
   - CAPTCHA, "verify you are human", sign-in, sign-up, password, OTP, email code, payment →
     `agent result <id> --status needs_human --hold --url "<tab url>" --tab <tab id> --note "<what is needed, short>"`.
     Never type a password or code, never create an account, never solve a CAPTCHA yourself.
   Remember the job id, its tab id and the reason in a **held list**, then go on with the next job in a new tab.
5. Otherwise, when every required field is filled: click Submit / Apply once and wait for the confirmation
   (thank-you page, "application received", LinkedIn's "Application sent"). Then
   `agent result <id> --status applied --url "<tab url>" --note "<the confirmation text, short>" [--via linkedin|naukri|indeed]`
   (`--via` only for Easy Apply on the board itself; a company form found through LinkedIn is not `--via linkedin`.
   If the brief has `easy_apply_note`, Easy Apply is capped today: use the company website only.)
   and close that tab. If you clicked Submit and see no confirmation and no error, record
   `--status failed --note "no confirmation seen"` — never submit the same job twice.
   Something broke before Submit (page error, upload refused) → hold it like step 4 with
   `--status needs_input --hold --note "<what>"`.

## When a form needs the owner: leave it open and finish

Do **not** wait or poll (waiting re-reads this whole run every cycle and wastes the owner's tokens). After
recording `needs_input --hold` or `needs_human --hold`, leave that tab **open** and end the run. The owner either
submits it themselves, or does the missing step on that form (signs in, solves the CAPTCHA, picks an option) or
answers in the dashboard, then clicks **Continue**.

## Continue

Continue resumes **this same conversation** with a message saying so. Then: go back to the tab you held (by tab id
or URL), never open the job listing or a new tab, never fetch the brief again. Re-read the form as it is now; the
owner's changes stand, so never change a field that already has a value. Fill only required fields that are still
empty, go on from the current step, submit and record the result.

At the end, print one line: id, company, result (and whether its tab is still open for the owner).
