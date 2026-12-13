"""Step 1 (token budget): code fills; leftover questions go to Claude once, as text; answers are learned."""

from pathlib import Path

import pytest
from sqlmodel import Session

from jobengine import apply as worker
from jobengine import ask
from jobengine.config import load_config
from jobengine.db import EventLog, Job, QuestionBank, get_engine, migrate
from jobengine.prefill import FormField, plan_answers

CFG = load_config()


@pytest.fixture
def s(tmp_path):
    engine = get_engine(tmp_path / "t.db")
    migrate(engine)
    with Session(engine) as session:
        session.add(Job(site="greenhouse", source_url="u", apply_url="u", external_id="gh:acme:1", company="Acme",
                        title="Lead Product Designer", location="Remote, India", location_bucket="remote_india",
                        description="We build B2B tools. " * 30))
        session.commit()
        yield session


def _form(questions):
    raw = [{"idx": i, "label": q, "type": t, "required": r, "options": o, "option_idx": {}}
           for i, (q, t, r, o) in enumerate(questions)]
    fields = [FormField(label=f["label"], type=f["type"], required=f["required"], options=f["options"]) for f in raw]
    return raw, plan_answers(CFG, None or _job_stub(), fields, Path("."))


def _job_stub():
    return Job(site="greenhouse", source_url="u", company="Acme", title="Lead Product Designer",
               location="Remote, India", location_bucket="remote_india")


def test_one_text_call_for_all_unknown_questions_and_answers_are_reused(s):
    job = s.get(Job, 1)
    raw, answers = _form([("Email", "email", True, []),
                          ("Which design tool do you use most?", "select", True, ["Figma", "Sketch", "XD"]),
                          ("Why do you want to join Acme?", "textarea", False, []),
                          ("Are you bound by a non-compete agreement?", "text", True, []),
                          ("Password", "text", True, [])])
    calls = []

    def fake(cfg, approved, jobinfo, questions):
        calls.append(questions)
        return {"answers": {1: "Figma", 2: "Acme builds B2B tools, which matches my B2B work.", 3: "No"},
                "usage": {"input_tokens": 1200, "output_tokens": 80}, "cost_usd": 0.001}

    out = worker.resolve_unknown(s, CFG, job, raw, answers, Path("."), lambda m: None, asker=fake)
    assert len(calls) == 1                                    # one call for the whole form
    asked = {q["question"] for q in calls[0]}
    assert "Email" not in asked and "Password" not in asked   # known fields and secrets are never sent
    assert out[1].value == "Figma" and out[2].value.startswith("Acme")
    assert out[3].value is None                               # legal/sensitive: waits for the owner
    assert s.exec(__import__("sqlmodel").select(QuestionBank)).all()
    ev = [e for e in s.exec(__import__("sqlmodel").select(EventLog)).all() if e.type == "ai_answers"]
    assert ev and '"input_tokens": 1200' in ev[0].detail       # token use is logged for measurement

    # The same factual question on another form is answered from the bank: no Claude call.
    raw2, answers2 = _form([("Which design tool do you use most?", "select", True, ["Figma", "Sketch"])])
    out2 = worker.resolve_unknown(s, CFG, job, raw2, answers2, Path("."), lambda m: None,
                                  asker=lambda *a: pytest.fail("Claude should not be asked again"))
    assert out2[0].value == "Figma"


def test_claude_failure_leaves_fields_blank(s):
    raw, answers = _form([("Which design tool do you use most?", "text", True, [])])

    def boom(*a):
        raise RuntimeError("usage limit")

    out = worker.resolve_unknown(s, CFG, s.get(Job, 1), raw, answers, Path("."), lambda m: None, asker=boom)
    assert out[0].value is None


def test_prompt_is_small_and_text_only():
    p = ask.build_prompt(CFG, [], {"company": "Acme", "title": "T", "description": "x" * 3000},
                         [{"id": 1, "question": "Q?", "type": "text", "required": True}])
    assert len(p) < 20000                                     # a few thousand tokens, not millions
    assert "Never invent" in p
    assert "Bash" in ask.NO_TOOLS and "mcp__claude-in-chrome" in ask.NO_TOOLS


def test_extract_json_from_reply():
    assert ask._extract('Here: {"answers": [{"id": 1, "answer": "Figma"}]}')["answers"][0]["answer"] == "Figma"
