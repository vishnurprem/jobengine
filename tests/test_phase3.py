"""Phase 3: form answers only from config (R1/R6), unknowns flagged, cap (R5), nothing approves or submits."""

import json

import pytest
from sqlmodel import Session, select

from jobengine.config import load_config
from jobengine.db import Application, Job, Status, get_engine, migrate, set_status
from jobengine.phases import PhaseLocked
from jobengine.prefill import FormField, daily_count, mark_prefilled, plan_answers, save_plan
from jobengine.submit import assert_submittable

CFG = load_config()


def _job(bucket="remote_india", location="Remote, India"):
    return Job(id=1, site="ashby", source_url="u", apply_url="u", external_id="x", company="Acme", title="Lead PD",
               location=location, location_bucket=bucket, description="d" * 300)


def _ans(fields, job=None, out=None):
    from pathlib import Path

    return {a.label: a for a in plan_answers(CFG, job or _job(), fields, out or Path("nowhere"))}


def test_basic_fields_come_from_profile():
    a = _ans([FormField("First Name", required=True), FormField("Last Name"), FormField("Email", "email"),
              FormField("Phone"), FormField("LinkedIn Profile"), FormField("Portfolio / Website"),
              FormField("Current company")])
    assert a["First Name"].value == "Vishnu" and a["Last Name"].value == "R Prem"
    assert a["Email"].value == CFG.profile.email and a["Email"].source == "profile.email"
    assert a["Current company"].value == "SpeedRadio"
    assert a["Portfolio / Website"].value.startswith("https://www.vishnurprem.com")


def test_unknown_question_left_blank_and_flagged():
    a = _ans([FormField("Describe a time you resolved conflict with an engineer", "textarea", required=True),
              FormField("Do you have a GitHub?")])
    for v in a.values():
        assert v.value is None and v.source == "flagged"


def test_password_questions_never_answered():
    label = "If your portfolio is password-protected, kindly include the password so our team can access your work."
    a = _ans([FormField(label, required=True)])[label]
    assert a.value is None and a.source == "flagged"          # portfolio_password_note is null in config
    for q in ("Password", "Enter the OTP", "Verification code"):
        assert _ans([FormField(q)])[q].value is None


def test_rippling_style_questions(tmp_path):
    (tmp_path / "Vishnu_R_Prem_Resume_Acme.pdf").write_bytes(b"%PDF")
    a = _ans([FormField("Résumé", "file", True), FormField("Phone number", "combobox", True),
              FormField("Phone number", "tel", True), FormField("Overall Experience (Years)", "text", True),
              FormField("Notice Period (days)", "textarea", True)], out=tmp_path)
    vals = [x.value for x in plan_answers(CFG, _job(), [FormField("Résumé", "file", True)], tmp_path)]
    assert vals[0].endswith("Vishnu_R_Prem_Resume_Acme.pdf")
    phone = plan_answers(CFG, _job(), [FormField("Phone number", "combobox", True),
                                        FormField("Phone number", "tel", True)], tmp_path)
    assert phone[0].value.startswith("India") and phone[1].value == "9496369244"
    assert a["Overall Experience (Years)"].value == "10"
    assert a["Notice Period (days)"].value == "0"


def test_file_uploads_only_get_cv_or_cover(tmp_path):
    (tmp_path / "Vishnu_R_Prem_Resume_Acme.pdf").write_bytes(b"%PDF")
    a = _ans([FormField("Name", "file"), FormField("Resume", "file")], out=tmp_path)
    assert a["Name"].value is None                           # Ashby's "autofill from resume" box
    assert a["Resume"].source == "tailored.resume"


def test_salary_by_region_and_never_invented():
    india = _ans([FormField("Expected CTC", "number")])["Expected CTC"]
    fa = CFG.form_answers.model_dump()
    if fa.get("expected_ctc_confirmed"):
        assert india.value == str(fa["expected_ctc_inr"])
    else:                                                   # unconfirmed: blank and wait for the owner
        assert india.value is None and "not confirmed" in india.note
    usd = _ans([FormField("Desired salary")], _job("remote_worldwide", "Remote"))["Desired salary"]
    assert usd.value.startswith("USD")


def test_sponsorship_and_authorization_depend_on_location():
    ind = _ans([FormField("Will you require visa sponsorship?", "select", options=["Yes", "No"])])
    assert ind["Will you require visa sponsorship?"].value == "No"
    us = _ans([FormField("Will you require visa sponsorship?", "select", options=["Yes", "No"]),
               FormField("Are you legally authorized to work in the US?", "select", options=["Yes", "No"])],
              _job("restricted:us_only", "San Francisco"))
    assert us["Will you require visa sponsorship?"].value == "Yes"
    assert us["Are you legally authorized to work in the US?"].value == "No"


def test_options_are_matched_or_flagged():
    a = _ans([FormField("Notice period", "select", options=["15 days or less", "30 days", "60+ days"]),
              FormField("How did you hear about us?", "select", options=["LinkedIn", "Job board", "Referral"]),
              FormField("Gender", "select", options=["Woman", "Non-binary", "Prefer not to say"])])
    assert a["Notice period"].value == "15 days or less"
    assert a["How did you hear about us?"].value == "Job board"
    assert a["Gender"].value is None and a["Gender"].source == "flagged"


def test_relocation_is_flagged_unless_dubai():
    assert _ans([FormField("Are you open to relocating?")])["Are you open to relocating?"].value is None
    dubai = _ans([FormField("Are you open to relocating?")], _job("uae", "Dubai, UAE"))
    assert dubai["Are you open to relocating?"].value == "Yes"


@pytest.fixture
def session(tmp_path):
    engine = get_engine(tmp_path / "t.db")
    migrate(engine)
    with Session(engine) as s:
        j = _job()
        j.id = None
        s.add(j)
        s.commit()
        s.add(Application(job_id=j.id, status=Status.tailored, resume_path=str(tmp_path / "r" / "x.pdf")))
        s.commit()
        yield s


def test_required_unanswered_goes_to_needs_input(session, tmp_path):
    plan = save_plan(session, CFG, 1, [FormField("Why us?", "textarea", required=True)], tmp_path / "r", "url")
    assert plan["required_unanswered"] == ["Why us?"]
    assert session.exec(select(Application)).one().status == Status.needs_input
    assert json.loads((tmp_path / "r" / "fill_plan.json").read_text(encoding="utf-8"))["form_url"] == "url"


def test_prefilled_goes_to_ready_not_approved(session, tmp_path):
    save_plan(session, CFG, 1, [FormField("Email", required=True)], tmp_path / "r", "url")
    app = mark_prefilled(session, CFG, 1, "shot.png")
    assert app.status == Status.ready and app.approved_at is None
    with pytest.raises(PermissionError):
        set_status(session, app, Status.approved)          # only the owner, via review
    with pytest.raises((PermissionError, PhaseLocked)):
        assert_submittable(app)                           # submit is still locked


def test_daily_cap(session, tmp_path, monkeypatch):
    save_plan(session, CFG, 1, [FormField("Email")], tmp_path / "r", "url")
    mark_prefilled(session, CFG, 1, None)
    assert daily_count(session, "ashby") == 1
    monkeypatch.setattr(CFG.targeting, "max_per_site_per_day", 1)
    with pytest.raises(ValueError, match="daily cap"):
        mark_prefilled(session, CFG, 1, None)
