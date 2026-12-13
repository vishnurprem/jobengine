"""Question bank: JobEngine learns every application-form question it meets.

Lookup order for a question:
  1. the fixed rules over profile.yaml / form_answers.yaml (prefill.plan_answers) — name, email, CTC, …
  2. an approved answer in the bank (fuzzy match on the normalised question)
New questions are saved by `learn`:
  fact       answered from your profile        -> approved at once, reused next time
  sensitive  salary, notice, visa, consent, …  -> pending until you confirm it once in the dashboard
  essay      "why do you want to join X?"      -> kept for reference, drafted fresh per job, never reused
"""

from __future__ import annotations

import json
import re
import unicodedata
from pathlib import Path

from rapidfuzz import fuzz
from sqlmodel import Session, select

from .config import Config
from .db import Job, QuestionBank, utcnow
from .prefill import FormField, plan_answers

MATCH_THRESHOLD = 90

SENSITIVE = re.compile(
    r"salary|\bctc\b|compensation|\bpay\b|remuneration|stipend|notice period|start date|"
    r"when can you (start|join)|joining|relocat|\bvisa\b|sponsor|authori[sz]|citizen|right to work|work permit|"
    r"nationality|gender|pronoun|\brace\b|ethnic|disab|veteran|sexual|religio|\bcaste\b|marital|date of birth|"
    r"\bage\b|criminal|convict|background (check|verification)|non-?compete|\bbond\b|"
    r"consent|i agree|\bterms\b|privacy|text message|\bsms\b|whatsapp|"
    r"password|\breferr|\breferences?\b",
    re.I)
ESSAY = re.compile(
    r"^(why|what (excites|interests|attracts|motivates)|tell us|describe|explain|share|how would you|"
    r"what (makes|would)|in a few (words|sentences))|cover letter|anything else|additional information", re.I)


def normalise(question: str, company: str | None = None) -> str:
    q = unicodedata.normalize("NFKD", question).encode("ascii", "ignore").decode().lower()
    if company:
        q = re.sub(re.escape(company.lower()), "{company}", q)
    q = re.sub(r"\(required\)|\(optional\)|\*", " ", q)
    q = re.sub(r"[^a-z0-9{} ]+", " ", q)
    return re.sub(r"\s+", " ", q).strip()


def classify(question: str) -> str:
    q = question.strip()
    if SENSITIVE.search(q):
        return "sensitive"
    if ESSAY.search(q) or (len(q) > 140 and "?" in q):
        return "essay"
    return "fact"


def _find(session: Session, key: str, *, status: str | None = None) -> QuestionBank | None:
    rows = session.exec(select(QuestionBank).where(QuestionBank.kind != "essay")).all()
    best, best_score = None, 0
    for r in rows:
        if status and r.status != status:
            continue
        s = 100 if r.key == key else fuzz.token_set_ratio(r.key, key)
        if s > best_score:
            best, best_score = r, s
    return best if best_score >= MATCH_THRESHOLD else None


def _fits_options(answer: str, options: list[str]) -> str | None:
    if not options:
        return answer
    for o in options:
        if o.strip().lower() == answer.strip().lower():
            return o
    from rapidfuzz import process

    m = process.extractOne(answer, options, scorer=fuzz.WRatio)
    return m[0] if m and m[1] >= 85 else None


def lookup(session: Session, cfg: Config, job: Job, question: str, *, options: list[str] | None = None,
           ftype: str = "text", out_dir: Path | None = None) -> dict:
    """{'status': known|pending|unknown, 'answer', 'source', 'kind'}"""
    options = options or []
    kind = classify(question)
    a = plan_answers(cfg, job, [FormField(label=question, type=ftype, options=options)], out_dir or Path("."))[0]
    if a.value is not None and a.source != "flagged":
        return {"status": "known", "answer": a.value, "source": a.source, "kind": kind}
    if kind == "essay":
        return {"status": "unknown", "answer": None, "source": "", "kind": kind,
                "hint": "company-specific: write it fresh from the job description and profile facts only"}
    key = normalise(question, job.client_company or job.company)
    row = _find(session, key)
    if row and row.status == "approved" and row.answer is not None:
        fit = _fits_options(row.answer, options)
        if fit is not None:
            row.times_used += 1
            row.last_job_id = job.id
            session.add(row)
            session.commit()
            return {"status": "known", "answer": fit, "source": f"question_bank#{row.id}", "kind": row.kind}
    if row and row.status == "pending":
        return {"status": "pending", "answer": None, "source": f"question_bank#{row.id}", "kind": row.kind,
                "suggested": row.answer}
    return {"status": "unknown", "answer": None, "source": "", "kind": kind}


def learn(session: Session, job: Job, question: str, answer: str | None, *, options: list[str] | None = None,
          source: str = "claude") -> dict:
    """Save a new question (and Claude's answer). Returns {'use_now': bool, 'status', 'kind', 'id'}.
    use_now False means: do not submit this form; the owner confirms the answer in the dashboard first."""
    kind = classify(question)
    key = normalise(question, job.client_company or job.company)
    row = _find(session, key) if kind != "essay" else None
    now = utcnow()
    if row:
        row.last_job_id = job.id
        row.updated_at = now
        if row.status == "pending" and row.answer is None and answer:
            row.answer = answer                      # keep Claude's suggestion for the owner to confirm
        session.add(row)
        session.commit()
        return {"use_now": row.status == "approved", "status": row.status, "kind": row.kind, "id": row.id,
                "answer": row.answer}
    pending = kind == "sensitive" or not (answer or "").strip()
    row = QuestionBank(key=key, question=question.strip()[:1000], answer=(answer or None), kind=kind,
                       status="pending" if pending else "approved", source=source,
                       options_json=json.dumps(options or []), first_job_id=job.id, last_job_id=job.id,
                       times_used=0 if pending else 1)
    session.add(row)
    session.commit()
    return {"use_now": not pending, "status": row.status, "kind": kind, "id": row.id, "answer": row.answer}


def owner_answer(session: Session, qid: int, answer: str) -> QuestionBank:
    row = session.get(QuestionBank, qid)
    if not row:
        raise ValueError(f"question {qid} not found")
    if not answer.strip():
        raise ValueError("type an answer first")
    if re.search(r"password|passcode|\botp\b", row.question, re.I) and not re.search(r"portfolio", row.question, re.I):
        raise ValueError("passwords are never stored; answer that one on the form yourself")
    row.answer, row.status, row.source, row.updated_at = answer.strip(), "approved", "owner", utcnow()
    session.add(row)
    session.commit()
    return row


def forget(session: Session, qid: int) -> None:
    row = session.get(QuestionBank, qid)
    if row:
        session.delete(row)
        session.commit()


def bank_view(session: Session) -> list[dict]:
    rows = session.exec(select(QuestionBank).order_by(QuestionBank.status.desc(), QuestionBank.updated_at.desc())).all()
    return [{"id": r.id, "question": r.question, "answer": r.answer, "kind": r.kind, "status": r.status,
             "source": r.source, "used": r.times_used, "options": json.loads(r.options_json or "[]"),
             "job_id": r.last_job_id, "updated": r.updated_at.strftime("%d %b") if r.updated_at else ""}
            for r in rows]


def approved_facts(session: Session) -> list[dict]:
    return [{"question": r.question, "answer": r.answer}
            for r in session.exec(select(QuestionBank).where(QuestionBank.status == "approved",
                                                              QuestionBank.kind != "essay")).all()
            if r.answer is not None]
