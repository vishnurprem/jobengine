---
name: apply-queue
description: Apply to the JobEngine jobs the owner approved in the dashboard, one by one, in the owner's Chrome via Claude in Chrome. Use when the prompt lists approved JobEngine job ids to apply to, or the owner says "apply to the approved JobEngine jobs".
---

# Apply to approved JobEngine jobs in Chrome

You are applying for Vishnu (the owner) to the jobs listed in the prompt. The owner selected each one in the
JobEngine dashboard and clicked Apply: that is their approval to fill in and **submit** those applications.
Apply to no other job. Work through them one at a time, in the order given.

JobEngine command (run from the project root, Bash):

    .venv/Scripts/python.exe -m jobengine.cli agent <command> ...

If the Chrome tools are deferred, load them in ONE ToolSearch call first:
`select:mcp__claude-in-chrome__tabs_context_mcp,mcp__claude-in-chrome__tabs_create_mcp,mcp__claude-in-chrome__navigate,mcp__claude-in-chrome__computer,mcp__claude-in-chrome__read_page,mcp__claude-in-chrome__find,mcp__claude-in-chrome__form_input,mcp__claude-in-chrome__get_page_text,mcp__claude-in-chrome__file_upload`
Work in one new tab of your own (tabs_create_mcp); never touch the owner's other tabs.

## For each job

1. `agent brief <id>` → JSON. If `ok` is false, follow its `stop` text (usually: skip, or
   `agent result <id> --status needs_input --note "<stop text>"`) and go to the next job.
   The brief may pause up to ~100 s first (pacing between applications): that is expected.
2. Open `route.url`.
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
4. Stop conditions (do not submit; record and move on):
   - Any remembered pending / use_now=false question that is **required** →
     `agent result <id> --status needs_input --questions "Q1||Q2" --note "waiting for your answers in the dashboard"`.
   - CAPTCHA, "verify you are human", sign-in, sign-up, password, OTP, or payment → `--status needs_human`
     with a short note. Never type a password or code, never create an account, never solve a CAPTCHA.
   - Something broke (page error, upload refused, form won't accept an answer) → `--status failed --note "<what>"`
     **only if Submit was already clicked**; otherwise `--status needs_input --note "<what>"`.
5. When every required field is filled: click Submit / Apply once. Wait for the confirmation (thank-you page,
   "application received", or LinkedIn's "Application sent"). Then
   `agent result <id> --status applied --note "<the confirmation text, short>" [--via linkedin|naukri|indeed]`.
   If you clicked Submit but see no confirmation and no error, record `--status failed --note "no confirmation seen"`
   — never submit the same job twice.
6. Close your tab's form (navigate to about:blank) and continue with the next job.

At the end, print one line per job: id, company, result.
