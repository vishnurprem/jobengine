"""Starts Claude Code (`claude -p --chrome`) from the dashboard, so selecting jobs and clicking Apply hands them to
Claude in your Chrome. Uses your Claude subscription (no API key). One run at a time; its progress is streamed to
the dashboard and saved to runs/<date>/agent_<time>.jsonl.

Claude may only run the `jobengine agent …` commands, read files and use Claude in Chrome (see ALLOWED_TOOLS).
It writes no files: jobs read in Chrome go to JobEngine through `agent stage` (JSON on stdin)."""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import shutil
import subprocess
import threading
from pathlib import Path

from .apply import WorkerState
from .config import ROOT, load_config

STATE = WorkerState()
_LOCK = threading.Lock()
_PROC: dict = {"p": None, "kind": None}

PY = ".venv/Scripts/python.exe -m jobengine.cli agent"
ALLOWED_TOOLS = [
    f"Bash({PY}:*)",
    "Read",
    "mcp__claude-in-chrome",
]


def find_claude() -> str | None:
    cfg_path = load_config().targeting.agent.claude_path
    cands = [cfg_path, os.environ.get("JOBENGINE_CLAUDE"), shutil.which("claude"),
             str(Path.home() / ".local" / "bin" / "claude.exe"),
             str(Path(os.environ.get("APPDATA", "")) / "npm" / "claude.cmd")]
    return next((c for c in cands if c and Path(c).exists()), None)


INSTALL_HINT = ("Claude Code is not installed as a command. In PowerShell run:  "
                "irm https://claude.ai/install.ps1 | iex  then run `claude` once to sign in, and restart JobEngine.")


def apply_prompt(jobs: list[dict]) -> str:
    lines = "\n".join(f"- job {j['id']}: {j['company']} — {j['title']} ({j['route']})" for j in jobs)
    resume = [j for j in jobs if j.get("resume")]
    urls = "".join(f" Job {j['id']} stopped at {j['stop']['url']}: open THAT page, not the job listing."
                   for j in resume if (j.get("stop") or {}).get("url"))
    again = (f"RESUMING job(s) {', '.join(str(j['id']) for j in resume)}: an earlier run left the form open for the "
             "owner, who may have changed it (signed in, picked an option) or answered in the dashboard. If "
             "tabs_context shows that form's tab, continue there; never change a field that already has a value, "
             f"fill only what is still empty (answers are in the brief's learned_answers), then submit.{urls} "
             "Otherwise start the job fresh.\n\n") if resume else ""
    return again + (
        "The owner selected these jobs in the JobEngine dashboard and clicked Apply. That click is their approval to "
        "fill in and SUBMIT an application for each of them, in their own Chrome, using their profile:\n"
        f"{lines}\n\n"
        "Read .claude/skills/apply-queue/SKILL.md and follow it exactly, one job at a time, in this order. "
        "Apply to no other job. Work in a NEW Chrome window of your own (tabs_context_mcp with createIfEmpty: true). "
        "The owner wants any form that needs them (CAPTCHA, sign-in, a question) kept OPEN in that window: never "
        "close it, and do not wait for them — record it with --hold and end the run, as the skill describes. "
        "Keep it cheap: no screenshots unless needed, answer from the brief first.")


def scan_prompt() -> str:
    return ("The owner clicked 'Scan job boards in Chrome' in the JobEngine dashboard. Read "
            ".claude/skills/scan-boards/SKILL.md and follow it exactly: one script per result page, no screenshots, "
            "never open naukri.com. Only read job listings; apply to nothing.")


def continue_prompt(job: dict) -> str:
    """For Continue: the SAME Claude conversation is resumed, so Claude knows its tab and what it filled."""
    stop = job.get("stop") or {}
    where = (f"tab {stop['tab']} " if stop.get("tab") else "") + (f"({stop['url']})" if stop.get("url") else "")
    return (
        f"The owner clicked Continue for job {job['id']} ({job['company']}). You stopped on its form earlier in this "
        f"conversation{': ' + where if where else ''}. Since then the owner may have done things on that form "
        "themselves: signed in, solved a CAPTCHA, picked an option, typed an answer. Their changes stand.\n"
        "1. Go back to THAT tab (tabs_context_mcp; find it by tab id or URL). Do not open the job page again, do not "
        "open a new tab, do not run `agent brief` again: you already have it above.\n"
        "2. Re-read the form as it is NOW (find / read_page filter interactive). Never change a field that already has "
        "a value. Fill only required fields that are still empty: answers in the brief, else `agent answer` "
        "(newly approved answers show up there).\n"
        "3. Go on from the step you are on (Next / Review), submit, wait for the confirmation and record the result "
        "exactly as the apply-queue skill says. If something still needs the owner, hold it again with "
        "`agent result ... --hold --url <tab url> --tab <tab id>` and end.\n"
        f"Only if that tab is closed: open {stop.get('url') or 'the job from the brief'} in your window and carry on "
        "from what the page shows.")


def command(claude: str, prompt: str, *, per_job: bool = False, session: str | None = None) -> list[str]:
    a = load_config().targeting.agent
    turns = a.max_turns_per_job if per_job else 45          # scans: ~3 steps per result page
    limits = ["--model", a.apply_model, "--max-turns", str(turns)]
    again = ["--resume", session] if session else []
    return [claude, "-p", prompt, *again, "--chrome", "--output-format", "stream-json", "--verbose", *limits,
            "--allowedTools", *ALLOWED_TOOLS]


# One short Claude run per job: a long run re-reads its whole history on every step, which is what made
# applying cost ~2 M tokens per job. Fresh runs keep each job's context small.
_QUEUE: list[dict] = []


def queue_apply(jobs: list[dict]) -> dict:
    if not find_claude():
        raise ValueError(INSTALL_HINT)
    with _LOCK:
        have = {j["id"] for j in _QUEUE} | ({_PROC["job"]} if _PROC.get("job") else set())
        jobs = [j for j in jobs if j["id"] not in have]          # a double click never runs a job twice
        _QUEUE.extend(jobs)
        STATE.queue = [j["id"] for j in _QUEUE]
        busy = _PROC.get("queue_thread") is not None and _PROC["queue_thread"].is_alive()
        if not busy:
            t = threading.Thread(target=_run_queue, daemon=True)
            _PROC["queue_thread"] = t
            t.start()
    return {"ok": True, "queued": [j["id"] for j in jobs]}


def _run_queue() -> None:
    import time

    from .pipeline import run_dir

    claude = find_claude()
    STATE.running, STATE.stop = True, False
    try:
        while True:
            with _LOCK:
                if STATE.stop or not _QUEUE:
                    break
                job = _QUEUE.pop(0)
                STATE.queue = [j["id"] for j in _QUEUE]
            while running():                       # a board scan may still be running
                time.sleep(2)
            why = _precheck(job["id"])
            if why:                                # costs no tokens: Claude is not started at all
                STATE.say(f"job {job['id']} ({job['company']}) not started: {why}", job["id"])
                continue
            _PROC["job"] = job["id"]
            STATE.current = {"step": f"Claude in Chrome: {job['company']} — {job['title']}", "kind": "apply"}
            STATE.say(f"Claude started on job {job['id']} ({job['company']})")
            log_path = run_dir() / f"agent_apply_{job['id']}_{dt.datetime.now():%H%M%S}.jsonl"
            flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
            sid = (job.get("stop") or {}).get("session")
            if sid:
                STATE.say(f"continuing Claude's earlier run on job {job['id']} in the same tab", job["id"])
            prompt = continue_prompt(job) if sid else apply_prompt([job])
            p = subprocess.Popen(command(claude, prompt, per_job=True, session=sid), cwd=ROOT,
                                 stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                 creationflags=flags)
            _PROC.update(p=p, kind="apply")
            info = _pump(p, log_path, reset=False)
            until = settle(job, info)
            _PROC["job"] = None
            if until:                              # usage limit: this job goes first again after the reset
                with _LOCK:
                    _QUEUE.insert(0, {**job, "resume": True})
                    STATE.queue = [j["id"] for j in _QUEUE]
                _pause_until(until)
    finally:
        with _LOCK:
            _QUEUE.clear()
        STATE.running, STATE.current, STATE.queue = False, {}, []
        STATE.say("Claude queue finished")


def _precheck(job_id: int, engine=None) -> str | None:
    from sqlmodel import Session

    from . import agent
    from .db import get_engine

    try:
        with Session(engine or get_engine()) as s:
            return agent.precheck(s, load_config(), job_id)
    except Exception as e:  # noqa: BLE001 — let Claude's brief report it instead
        return None if "not found" not in str(e) else str(e)


LIMIT_TEXT = re.compile(r"hit your .{0,20}limit|usage limit|rate limit", re.I)


def settle(job: dict, info: dict, *, engine=None, now: float | None = None) -> float | None:
    """After one Claude run: a job that is still 'approved' got no result (usage limit, step limit, crash), so it
    would sit there forever. Usage limit -> returns the epoch time to wait until (the job is retried then).
    Anything else -> the job is held for the owner with a Continue button; its form may still be open."""
    import time

    from sqlmodel import Session, select

    from .db import Application, Status, get_engine, log_event, set_status

    now = now or time.time()
    with Session(engine or get_engine()) as s:
        app = s.exec(select(Application).where(Application.job_id == job["id"])).first()
        limited = bool(info.get("limited_until") or LIMIT_TEXT.search(info.get("result") or ""))
        # Only a conversation that got as far as a page is worth resuming. One that stopped before opening anything
        # (brief refused, daily cap…) would only remember that it stopped: Continue then starts afresh instead.
        if app and info.get("session") and info.get("opened"):  # Continue resumes it: same tab, same progress
            log_event(s, "agent_session", {"session": info["session"]}, app.id)
            s.commit()
        elif app and (job.get("stop") or {}).get("session") and not limited:
            log_event(s, "agent_session", {"session": None, "note": "nothing to resume"}, app.id)
            s.commit()
        if not app or app.status != Status.approved:
            return None                            # Claude recorded a result (or the owner changed it)
        if limited:
            until = max(float(info.get("limited_until") or 0), now + 60)
            log_event(s, "agent_paused", {"reason": "usage limit", "until": until}, app.id)
            s.commit()
            return until
        said = (info.get("result") or "").strip().splitlines()
        said = f" Claude said: {said[0][:220]}" if said else ""
        if info.get("opened"):
            why = ("it reached its step limit" if info.get("subtype") == "error_max_turns"
                   else "the run was stopped" if STATE.stop else "the run ended without a result")
            note = (f"Claude stopped before finishing ({why}).{said} The form is open in Claude's Chrome window: "
                    "finish it there, or click Continue and Claude picks it up from where it stopped")
        else:
            note = (f"Claude stopped before opening the form.{said} Nothing was filled. Click Continue to start it "
                    "again from the beginning")
        set_status(s, app, Status.needs_input, detail=note)
        log_event(s, "held_open", {"note": note}, app.id)
        s.commit()
    STATE.say(f"⚠ job {job['id']} ({job['company']}): {note}", job["id"])
    return None


def _pause_until(until: float) -> None:
    import time

    when = dt.datetime.fromtimestamp(until).strftime("%H:%M")
    msg = f"Claude usage limit reached — paused until {when}; the queue carries on by itself then"
    STATE.say(msg)
    STATE.current = {"step": msg, "kind": "apply", "paused_until": when}
    while time.time() < until + 30 and not STATE.stop:
        time.sleep(5)
    if not STATE.stop:
        STATE.say("usage limit has reset: carrying on with the queue")


def running() -> bool:
    p = _PROC["p"]
    return p is not None and p.poll() is None


def start(kind: str, prompt: str, job_ids: list[int] | None = None) -> dict:
    claude = find_claude()
    if not claude:
        raise ValueError(INSTALL_HINT)
    with _LOCK:
        if running():
            raise ValueError(f"Claude is already {'applying' if _PROC['kind'] == 'apply' else 'scanning'}; "
                             "wait for it to finish or stop it")
        from .pipeline import run_dir

        log_path = run_dir() / f"agent_{kind}_{dt.datetime.now():%H%M%S}.jsonl"
        flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        p = subprocess.Popen(command(claude, prompt), cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             stdin=subprocess.DEVNULL, creationflags=flags)
        _PROC.update(p=p, kind=kind)
        STATE.running, STATE.stop = True, False
        STATE.queue = list(job_ids or [])
        STATE.current = {"step": "starting Claude in Chrome", "kind": kind}
        STATE.say(f"Claude started ({kind}{': jobs ' + ', '.join(map(str, job_ids)) if job_ids else ''})")
    threading.Thread(target=_pump, args=(p, log_path), daemon=True).start()
    return {"ok": True, "log": str(log_path)}


def stop() -> None:
    STATE.stop = True
    with _LOCK:
        _QUEUE.clear()
    p = _PROC["p"]
    if p is not None and p.poll() is None:
        STATE.say("stopping Claude")
        p.terminate()


def outcome(line: str, info: dict) -> None:
    """Note what matters for what happens next: a usage-limit refusal (and when it resets), how the run ended."""
    try:
        ev = json.loads(line)
    except ValueError:
        return
    if ev.get("type") == "system" and ev.get("subtype") == "init" and ev.get("session_id"):
        info["session"] = ev["session_id"]
    elif ev.get("type") == "rate_limit_event":
        r = ev.get("rate_limit_info") or {}
        if r.get("status") == "rejected" and r.get("resetsAt"):
            info["limited_until"] = float(r["resetsAt"])
    elif ev.get("type") == "assistant" and (ev.get("message") or {}).get("model") != "<synthetic>":
        info["worked"] = True                      # a real step (a run refused at once has nothing to resume)
        for c in ev["message"].get("content") or []:
            name = c.get("name", "") if c.get("type") == "tool_use" else ""
            if name.startswith("mcp__claude-in-chrome__") and not name.startswith("mcp__claude-in-chrome__tabs_"):
                info["opened"] = True              # it worked on a page: there is a tab and a step to go back to
    elif ev.get("type") == "result":
        info["subtype"], info["result"] = ev.get("subtype"), str(ev.get("result") or "")[:500]


def _pump(p: subprocess.Popen, log_path: Path, reset: bool = True) -> dict:
    info: dict = {}
    try:
        with log_path.open("w", encoding="utf-8") as log:
            for raw in iter(p.stdout.readline, b""):
                line = raw.decode("utf-8", "replace").strip()
                if not line:
                    continue
                log.write(line + "\n")
                log.flush()
                outcome(line, info)
                for msg in describe(line):
                    STATE.say(msg)
                    STATE.current["step"] = msg[:120]
        code = p.wait()
        STATE.say("Claude finished" if code == 0 else f"Claude stopped (exit code {code})")
    except Exception as e:  # noqa: BLE001
        STATE.say(f"runner error: {e}")
    finally:
        if reset:
            STATE.running = False
            STATE.current = {}
            STATE.queue = []
    return info


def describe(line: str) -> list[str]:
    """Short human lines from one stream-json event."""
    try:
        ev = json.loads(line)
    except ValueError:
        return [line[:200]]
    out = []
    if ev.get("type") == "assistant":
        for c in ev.get("message", {}).get("content", []):
            if c.get("type") == "text" and c.get("text", "").strip():
                out.append(c["text"].strip().splitlines()[0][:200])
            elif c.get("type") == "tool_use":
                inp = c.get("input", {})
                name = c.get("name", "").replace("mcp__claude-in-chrome__", "chrome: ")
                if name == "Bash":
                    cmd = inp.get("command", "").replace(PY, "jobengine agent")
                    m = re.search(r"agent result (\d+) .*--status (needs_human|needs_input).*--hold", cmd)
                    if m:
                        out.append(f"⚠ NEEDS YOU: job #{m.group(1)} is waiting in Claude's Chrome window "
                                   f"({'CAPTCHA / sign-in' if m.group(2) == 'needs_human' else 'a question'})")
                    elif re.search(r"agent wait \d+", cmd):
                        continue
                    else:
                        out.append(f"→ {cmd[:160]}")
                elif "navigate" in name:
                    out.append(f"→ open {inp.get('url', '')[:140]}")
                elif name.startswith("chrome: ") and name not in ("chrome: computer", "chrome: read_page",
                                                                   "chrome: get_page_text", "chrome: find"):
                    out.append(f"→ {name}")
    elif ev.get("type") == "result":
        out.append(("done: " if not ev.get("is_error") else "ended with an error: ")
                   + str(ev.get("result", ""))[:300])
    return out
