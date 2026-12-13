"""Ask Claude to answer application-form questions — text only, one short call per form.

The code filler (apply.py) fills everything it can from profile.yaml, form_answers.yaml and the question bank.
Only the questions left over are sent here, together, as plain text: no browser, no screenshots, no tools. This
replaces Claude driving Chrome step by step (≈2 M tokens per application) with one small call (a few thousand).
Uses the owner's Claude Code subscription (`claude -p`), on a small model by default (targeting.agent.answer_model).
Answers come back as JSON; nothing here is trusted beyond the question bank's rules (sensitive answers wait for
the owner, essays must not add facts)."""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

from .config import DATA_DIR, Config

# Built-in tools Claude Code must not use for this text-only task.
NO_TOOLS = ["Bash", "Edit", "Write", "MultiEdit", "NotebookEdit", "Read", "Glob", "Grep", "WebFetch", "WebSearch",
            "Task", "Agent", "TodoWrite", "mcp__claude-in-chrome"]


def facts(cfg: Config, approved: list[dict]) -> dict:
    p = cfg.profile
    fa = {k: v for k, v in cfg.form_answers.model_dump(mode="json").items() if v is not None}
    return {
        "name": p.name, "location": fa.get("current_location") or p.location, "headline": p.headline_variants[0],
        "summary": p.summary, "years_of_experience": fa.get("years_of_experience"),
        "experience": [{"title": e.title, "company": e.company, "start": e.start, "end": e.end,
                        "highlights": e.bullets} for e in p.experience],
        "skills": p.skills, "tools": p.tools, "education": p.education, "certifications": p.certifications,
        "proof_points": p.proof_points, "standard_answers": fa, "learned_answers": approved[:60],
    }


def build_prompt(cfg: Config, approved: list[dict], job: dict, questions: list[dict]) -> str:
    return (
        "You fill in a job application for the candidate below. Answer each question ONLY from these facts. "
        "Never invent employers, dates, numbers, degrees, skills, visas or opinions about salary. If a question "
        "cannot be answered truthfully from the facts, answer null. For questions with options, answer with the "
        "exact text of one option. For essay-style questions (why this company, describe…), write 2-4 plain "
        "sentences using only the job description and the facts — no new facts, no clichés.\n\n"
        f"CANDIDATE FACTS:\n{json.dumps(facts(cfg, approved), ensure_ascii=False)}\n\n"
        f"JOB:\n{json.dumps(job, ensure_ascii=False)}\n\n"
        f"QUESTIONS:\n{json.dumps(questions, ensure_ascii=False)}\n\n"
        'Reply with JSON only, no prose: {"answers": [{"id": <id>, "answer": <string or null>}]}'
    )


def _extract(text: str) -> dict:
    m = re.search(r"\{.*\}", text or "", re.S)
    if not m:
        raise ValueError("no JSON in Claude's reply")
    return json.loads(m.group(0))


def ask(cfg: Config, approved: list[dict], job: dict, questions: list[dict], *, timeout: int = 180) -> dict:
    """Returns {'answers': {id: answer_or_None}, 'usage': {...}, 'cost_usd': float}. Raises on failure."""
    from .agent_runner import INSTALL_HINT, find_claude

    claude = find_claude()
    if not claude:
        raise RuntimeError(INSTALL_HINT)
    cwd = DATA_DIR / "ask"                      # empty folder: no project files or skills load into the context
    cwd.mkdir(parents=True, exist_ok=True)
    cmd = [claude, "-p", build_prompt(cfg, approved, job, questions), "--model", cfg.targeting.agent.answer_model,
           "--output-format", "json", "--max-turns", "1", "--disallowedTools", *NO_TOOLS]
    flags = subprocess.CREATE_NO_WINDOW if hasattr(subprocess, "CREATE_NO_WINDOW") else 0
    res = subprocess.run(cmd, cwd=Path(cwd), capture_output=True, timeout=timeout, creationflags=flags,
                         stdin=subprocess.DEVNULL)
    out = res.stdout.decode("utf-8", "replace")
    try:
        meta = json.loads(out)
    except ValueError as e:
        raise RuntimeError(f"Claude gave no answer ({res.returncode}): {out[:300] or res.stderr[:300]!r}") from e
    if meta.get("is_error"):
        raise RuntimeError(f"Claude error: {str(meta.get('result'))[:300]}")
    body = _extract(meta.get("result", ""))
    answers = {}
    for a in body.get("answers", []):
        if isinstance(a, dict) and "id" in a:
            v = a.get("answer")
            answers[a["id"]] = v.strip() if isinstance(v, str) and v.strip() else None
    return {"answers": answers, "usage": meta.get("usage") or {}, "cost_usd": meta.get("total_cost_usd")}
