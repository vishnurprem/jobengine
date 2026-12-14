"""Phase 4: apply automatically to jobs the owner approved in the dashboard (or `jobengine approve`).

One job at a time, in a visible Chromium window using the persistent profile (.browser-profile/):
  resolve the employer's application form -> read every field -> answer from config only (prefill.plan_answers)
  -> upload tailored CV / cover letter -> stop if a required question has no answer (needs_input)
  -> stop on CAPTCHA / "verify you're human" (needs_human, R4) -> click Submit (only if status == approved)
  -> wait for the site's confirmation -> applied + screenshot.  Anything uncertain -> failed + screenshot, never
  retried automatically (R7). Account sites (LinkedIn, Naukri, ...) are never automated (R9).
Pacing (R5): max N per ATS platform per 24 h, 2-5 min between applications on the same platform."""

from __future__ import annotations

import collections
import datetime as dt
import json
import os
import random
import re
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from sqlmodel import Session, select

from .config import BROWSER_PROFILE_DIR, Config, load_config
from .db import Application, EventLog, Job, Status, get_engine, log_event, migrate, set_status, utcnow
from .imports import account_site
from .prefill import FormField, plan_answers
from .submit import assert_submittable

CONFIRM = re.compile(r"thank(s| you)[^.]{0,80}(appl|submi|interest)|application (has been |was )?(received|submitted|sent)"
                     r"|we('ve| have) received your application|successfully (applied|submitted)", re.I)
HUMAN_CHECK = re.compile(r"verify (that )?(you are|you're) (a )?human|are you a robot|complete the captcha|"
                         r"security check", re.I)
SUBMIT_TEXT = re.compile(r"^\s*(submit( (your )?application)?|apply( now)?|send( application)?|apply for this job)\s*$",
                         re.I)


ATS_HOSTS = {"greenhouse": ("greenhouse.io",), "lever": ("lever.co",), "ashby": ("ashbyhq.com",),
             "rippling": ("rippling.com",), "workable": ("workable.com",)}


# ---------------- form location ----------------
def form_url(job: Job) -> tuple[str | None, str]:
    """(ats kind, application form URL) or (None, reason)."""
    extra = json.loads(job.flags_json or "{}") if job.flags_json else {}
    override = extra.get("form_url") if isinstance(extra, dict) else None
    url = override or job.apply_url or job.source_url or ""
    if account_site(url):
        return None, f"{account_site(url)} is assist-only (you apply there yourself)"
    u = urlparse(url)
    host, path = u.netloc.lower(), u.path.rstrip("/")
    if "greenhouse.io" in host or "gh_jid" in u.query:
        # Greenhouse's embed page is the bare form; company career sites wrap it in an iframe or redirect to it.
        m = re.search(r"greenhouse\.io/(?:embed/job_app\?for=)?([\w-]+)(?:/jobs/|&token=)(\d+)", url)
        if m:
            return "greenhouse", f"https://boards.greenhouse.io/embed/job_app?for={m.group(1)}&token={m.group(2)}"
        jid = parse_qs(u.query).get("gh_jid", [None])[0]
        slug = (job.external_id or "").split(":")[1] if (job.external_id or "").count(":") >= 2 else None
        if jid and slug:
            return "greenhouse", f"https://boards.greenhouse.io/embed/job_app?for={slug}&token={jid}"
        if "greenhouse.io" in host:
            return "greenhouse", url
    if host.endswith("lever.co"):
        return "lever", url if path.endswith("/apply") else f"{u.scheme}://{host}{path}/apply"
    if host == "jobs.ashbyhq.com":
        return "ashby", url if path.endswith("/application") else f"https://{host}{path}/application"
    if host == "ats.rippling.com":
        return "rippling", url if path.endswith("/apply") else f"https://{host}{path}/apply"
    if host == "apply.workable.com":
        return "workable", url if "/apply" in path else f"https://{host}{path}/apply/"
    return None, f"no application form known for {host or 'this job'}; set the application link in the dashboard"


# ---------------- page helpers (run in the browser) ----------------
SCAN_JS = r"""
() => {
  const vis = el => { const r = el.getBoundingClientRect(), s = getComputedStyle(el);
    return r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none'; };
  const txt = n => ((n && (n.innerText || n.textContent)) || '').replace(/\s+/g, ' ').trim();
  const GENERIC = /^(drop or select|drag|upload|browse|attach|choose( a)? file|select( one)?|search|type here|please select|total \d+ files? selected|no file chosen|\(?optional\)?)\b/i;
  const own = el => {
    let t = '';
    if (el.id) { const l = document.querySelector(`label[for="${CSS.escape(el.id)}"]`); if (l) t = txt(l); }
    const lb = el.getAttribute('aria-labelledby');
    if (!t && lb) t = lb.split(/\s+/).map(i => txt(document.getElementById(i))).join(' ').trim();
    if (!t && el.getAttribute('aria-label')) t = el.getAttribute('aria-label');
    if (!t) { const l = el.closest('label'); if (l) t = txt(l); }
    return GENERIC.test(t) ? '' : t;
  };
  // The question is the nearest text block above the field: walk up the tree, looking at earlier siblings.
  const question = el => {
    const fs = el.closest('fieldset'); if (fs) { const lg = fs.querySelector('legend'); if (lg && txt(lg)) return txt(lg); }
    let node = el;
    for (let depth = 0; depth < 8 && node && node !== document.body; depth++, node = node.parentElement) {
      for (let sib = node.previousElementSibling; sib; sib = sib.previousElementSibling) {
        if (sib.querySelector('input,select,textarea')) return '';
        const t = txt(sib);
        if (t && !GENERIC.test(t)) return t.slice(0, 300);
      }
    }
    return '';
  };
  const req = (el, label) => el.required || el.getAttribute('aria-required') === 'true' || /\*\s*$/.test(label);
  const out = []; const groups = {}; let i = 0;
  for (const el of document.querySelectorAll('input,textarea,select')) {
    const t = (el.getAttribute('type') || el.tagName).toLowerCase();
    if (['hidden','submit','button','image','reset'].includes(t)) continue;
    if (t !== 'file' && !vis(el) && t !== 'radio' && t !== 'checkbox') continue;
    el.setAttribute('data-je', String(i));
    if (t === 'radio') {
      const key = el.name || question(el);
      if (!groups[key]) { groups[key] = {idx: i, label: question(el) || el.name, type: 'radio', required: false, options: [], option_idx: {}};
                          out.push(groups[key]); }
      const g = groups[key]; const o = own(el) || el.value;
      g.options.push(o); g.option_idx[o] = i; g.required = g.required || req(el, g.label);
    } else {
      const label = own(el) || question(el) || el.placeholder || '';
      const combo = el.getAttribute('role') === 'combobox' || el.hasAttribute('aria-autocomplete');
      const type = el.tagName === 'SELECT' ? 'select' : el.tagName === 'TEXTAREA' ? 'textarea' : combo ? 'combobox'
        : t === 'input' ? 'text' : t;
      const options = el.tagName === 'SELECT' ? [...el.options].map(o => o.text.trim()).filter(o => o && !/^select|^--|^choose/i.test(o)) : [];
      out.push({idx: i, label, type, required: req(el, label), options, option_idx: {}});
    }
    i++;
  }
  return out;
}
"""

FILLED_JS = r"""
(idxs) => idxs.filter(i => {
  const el = document.querySelector(`[data-je="${i}"]`); if (!el) return false;
  if (el.type === 'radio') { return !document.querySelector(`input[type=radio][name="${CSS.escape(el.name)}"]:checked`); }
  if (el.type === 'checkbox') return !el.checked;
  if (el.type === 'file') return false;
  return !String(el.value || '').trim();
})
"""


def human_check(page) -> bool:
    sel = ('iframe[src*="recaptcha"][src*="bframe"], iframe[src*="hcaptcha"][src*="challenge"], '
           'iframe[src*="challenges.cloudflare.com"], iframe[title*="challenge" i]')
    for fr in page.locator(sel).all():
        try:
            if fr.is_visible() and (fr.bounding_box() or {}).get("height", 0) > 100:
                return True
        except Exception:  # noqa: BLE001
            continue
    anchor = page.locator('iframe[src*="recaptcha"][src*="anchor"]:not([src*="size=invisible"])')
    if any(a.is_visible() for a in anchor.all()):
        return True
    try:
        return bool(HUMAN_CHECK.search(page.locator("body").inner_text(timeout=2000)[:20000]))
    except Exception:  # noqa: BLE001
        return False


def _pause(a=0.4, b=1.2):
    time.sleep(random.uniform(a, b))


# ---------------- worker ----------------
@dataclass
class WorkerState:
    running: bool = False
    queue: list[int] = field(default_factory=list)
    current: dict = field(default_factory=dict)
    log: collections.deque = field(default_factory=lambda: collections.deque(maxlen=300))
    stop: bool = False

    def say(self, msg: str, job_id: int | None = None):
        self.log.appendleft({"ts": dt.datetime.now().strftime("%H:%M:%S"), "job": job_id, "msg": msg})

    def view(self) -> dict:
        return {"running": self.running, "queue": list(self.queue), "current": self.current, "log": list(self.log)[:80]}


STATE = WorkerState()
_LOCK = threading.Lock()
_HELD: dict[int, object] = {}        # job id -> form page left open for the owner


def submitted_last_24h(session: Session, ats: str) -> list[dt.datetime]:
    since = utcnow() - dt.timedelta(hours=24)
    out = []
    for e in session.exec(select(EventLog).where(EventLog.type == "submitted", EventLog.ts >= since)).all():
        if json.loads(e.detail or "{}").get("ats") == ats:
            ts = e.ts if e.ts.tzinfo else e.ts.replace(tzinfo=dt.UTC)
            out.append(ts)
    return out


def enqueue(job_ids: list[int], *, dry_run: bool = False, engine=None) -> None:
    with _LOCK:
        for j in job_ids:
            if j not in STATE.queue:
                STATE.queue.append(j)
        if not STATE.running:
            STATE.running, STATE.stop = True, False
            threading.Thread(target=_run, args=(dry_run, engine), daemon=True).start()


def _run(dry_run: bool, engine) -> None:
    engine = engine or get_engine()
    migrate(engine)
    pw = ctx = None
    try:
        from playwright.sync_api import sync_playwright

        pw = sync_playwright().start()
        headless = os.environ.get("JOBENGINE_HEADLESS") == "1"     # tests / no-display shells only
        ctx = pw.chromium.launch_persistent_context(str(BROWSER_PROFILE_DIR), headless=headless,
                                                    viewport={"width": 1280, "height": 900})
        while True:
            with _LOCK:
                if STATE.stop:
                    break
                job_id = STATE.queue.pop(0) if STATE.queue else None
            if job_id is None:
                # Forms that stopped for you stay open; the worker waits until you close them (or the window).
                try:
                    left = [p for p in ctx.pages if not p.is_closed() and p.url not in ("about:blank", "")]
                except Exception:  # noqa: BLE001 — window closed by you
                    left = []
                if not left:
                    break
                STATE.current = {"step": f"{len(left)} form(s) left open for you in the browser window — finish "
                                         "them there, then close the tab or window"}
                time.sleep(2)
                continue
            try:
                with Session(engine) as s:
                    apply_one(s, load_config(), ctx, job_id, dry_run=dry_run)
            except Exception as e:  # noqa: BLE001 — one job's failure must not stop the queue
                STATE.say(f"error: {e}", job_id)
    except Exception as e:  # noqa: BLE001
        STATE.say(f"browser could not start: {e}")
    finally:
        STATE.current = {}
        if ctx:
            ctx.close()
        if pw:
            pw.stop()
        with _LOCK:
            STATE.running = False
        STATE.say("worker idle")


def _shot(page, out_dir: Path, name: str) -> str:
    out_dir.mkdir(parents=True, exist_ok=True)
    p = out_dir / f"{name}_{dt.datetime.now():%H%M%S}.png"
    try:
        page.screenshot(path=str(p), full_page=True)
    except Exception:  # noqa: BLE001
        page.screenshot(path=str(p))
    return str(p)


def _ensure_documents(session: Session, cfg: Config, job: Job, app: Application) -> None:
    if app.resume_path and Path(app.resume_path).exists():
        return
    from .phase2 import rules
    from .pipeline import run_dir

    STATE.say("no tailored resume yet: building one from your master resume (no cover letter)", job.id)
    res = rules(session, cfg, [job.id], run_dir())[0]
    if res["status"] != "tailored":
        raise RuntimeError(f"tailoring failed: {res['errors'][:3]}")
    session.refresh(app)


def apply_one(session: Session, cfg: Config, ctx, job_id: int, *, dry_run: bool = False) -> str:
    job = session.get(Job, job_id)
    app = session.exec(select(Application).where(Application.job_id == job_id)).first()
    if not job or not app:
        raise ValueError(f"job {job_id} not found")
    say = lambda m: STATE.say(m, job_id)  # noqa: E731
    STATE.current = {"job_id": job_id, "company": job.client_company or job.company, "title": job.title,
                     "step": "starting", "dry_run": dry_run}
    if not dry_run and app.status != Status.approved:
        say(f"skipped: status is '{app.status}', not approved by you")
        return "skipped"
    kind, url = form_url(job)
    if not kind:
        app.flagged_questions_json = json.dumps([url])
        set_status(session, app, Status.needs_input, detail=url)
        session.commit()
        say(url)
        return "needs_input"
    if not dry_run:
        cap = cfg.targeting.max_per_site_per_day
        recent = submitted_last_24h(session, kind)
        if len(recent) >= cap:
            say(f"daily cap reached for {kind} ({cap}/24h); stays approved, will go in a later run")
            return "capped"
        if recent:
            gap = random.uniform(*cfg.targeting.pacing.between_applications_s)
            wait = gap - (utcnow() - max(recent)).total_seconds()
            if wait > 0:
                STATE.current["step"] = f"waiting {int(wait)}s (pacing for {kind})"
                say(f"pacing: waiting {int(wait)}s before the next {kind} application")
                end = time.time() + wait
                while time.time() < end and not STATE.stop:
                    time.sleep(1)
                if STATE.stop:
                    return "stopped"
    _ensure_documents(session, cfg, job, app)
    out_dir = Path(app.resume_path).parent
    # Continue: the form left open for you last time (CAPTCHA solved, a question answered) is picked up where it
    # stopped instead of starting over.
    old = _HELD.pop(job_id, None)
    try:
        reuse = old is not None and not old.is_closed() and urlparse(old.url).netloc != ""
    except Exception:  # noqa: BLE001 — its window was closed
        reuse = False
    page = old if reuse else ctx.new_page()
    try:
        if reuse:
            STATE.current["step"] = "continuing in the open form"
            say("continuing in the form left open for you")
        else:
            STATE.current["step"] = "opening form"
            say(f"opening {url}")
            page.goto(url, wait_until="domcontentloaded", timeout=45000)
            page.wait_for_timeout(2500)
        # A career site may wrap the ATS form in an iframe: open the form itself.
        frame_src = page.evaluate("""() => { const f = [...document.querySelectorAll('iframe')].find(f =>
            /greenhouse\\.io\\/embed\\/job_app|jobs\\.(eu\\.)?lever\\.co|ashbyhq\\.com|apply\\.workable\\.com|ats\\.rippling\\.com/
            .test(f.src)); return f ? f.src : null; }""")
        if frame_src:
            say("form is embedded in the career site; opening it directly")
            page.goto(frame_src, wait_until="domcontentloaded", timeout=45000)
            page.wait_for_timeout(2500)
        host = urlparse(page.url).netloc.lower()
        if not any(h in host for h in ATS_HOSTS[kind]):
            raise RuntimeError(f"ended up on {host}, not the {kind} application form; nothing was filled")
        if human_check(page):
            return _needs_human(session, app, page, out_dir, say)
        # Some boards show the description first with an Apply button.
        if not page.locator("input[type=file], input[type=email]").count():
            btn = page.get_by_role("button", name=re.compile(r"^\s*apply", re.I)).or_(
                page.get_by_role("link", name=re.compile(r"^\s*apply", re.I))).first
            if btn.count():
                btn.click()
                page.wait_for_timeout(2500)
        STATE.current["step"] = "reading questions"
        page.set_default_timeout(8000)

        def scan():
            r = page.evaluate(SCAN_JS)
            _label_neighbours(r)
            fs = [FormField(label=f["label"], type=f["type"], required=f["required"], options=f["options"]) for f in r]
            return r, plan_answers(cfg, job, fs, out_dir)

        raw, answers = scan()
        if not raw:
            raise RuntimeError("no form fields found on the page")
        STATE.current["step"] = "uploading documents"
        # Files first, one at a time: CV parsers (Rippling, Ashby) rebuild the form after an upload, so the form
        # is read again after each one.
        uploaded: set[str] = set()
        if reuse:   # files already attached in the open form stay; re-uploading can make a CV parser reset fields
            has = set(page.evaluate("ids => ids.filter(i => { const e = document.querySelector(`[data-je=\"${i}\"]`);"
                                    " return e && e.files && e.files.length; })",
                                    [f["idx"] for f in raw if f["type"] == "file"]))
            uploaded |= {a.source for f, a in zip(raw, answers, strict=True) if f["idx"] in has}
        for _ in range(4):
            todo = [(f, a) for f, a in zip(raw, answers, strict=True)
                    if f["type"] == "file" and a.value and a.source not in uploaded]
            if not todo:
                break
            f, a = todo[0]
            uploaded.add(a.source)
            try:
                _fill(page, f, a.value)
            except Exception as e:  # noqa: BLE001
                say(f"could not upload '{f['label'][:60]}': {str(e).splitlines()[0]}")
            page.wait_for_timeout(4000)
            raw, answers = scan()
        STATE.current["step"] = "answering new questions"
        answers = resolve_unknown(session, cfg, job, raw, answers, out_dir, say, app_id=app.id)
        STATE.current["step"] = "filling"
        for f, a in zip(raw, answers, strict=True):
            if a.value is None or f["type"] == "file":
                continue
            try:
                _fill(page, f, a.value)
            except Exception as e:  # noqa: BLE001
                say(f"could not fill '{f['label'][:60]}': {str(e).splitlines()[0]}")
            _pause()
        plan = {"job_id": job_id, "form_url": url, "ats": kind,
                "answers": [{**a.__dict__} for a in answers], "created": dt.datetime.now().isoformat(timespec="seconds")}
        (out_dir / "fill_plan.json").write_text(json.dumps(plan, indent=1, ensure_ascii=False), encoding="utf-8")
        # The CV parser may have rewritten fields: set planned text values once more.
        for f, a in zip(raw, answers, strict=True):
            if a.value is not None and f["type"] in ("text", "email", "tel", "url", "number", "textarea"):
                loc = page.locator(f'[data-je="{f["idx"]}"]')
                if loc.count() and loc.input_value() != a.value:
                    loc.fill(a.value)
        from .filters import load as load_filters

        required = [f["idx"] for f in raw if f["required"]]
        empty = set(page.evaluate(FILLED_JS, required))
        missing = [f["label"] for f in raw if f["idx"] in empty]
        essays = [f["label"] for f, a in zip(raw, answers, strict=True)
                  if f["type"] == "textarea" and not f["required"] and a.value is None]
        if essays and not load_filters().submit_with_blank_essays:
            missing += [f"(optional essay) {q}" for q in essays]
        flagged = [a.label for a in answers if a.source == "flagged"]
        app.flagged_questions_json = json.dumps(missing or flagged)
        app.prefill_screenshot = _shot(page, out_dir, "prefill")
        if dry_run:   # report the submit button and what each picker shows, so a test fill can be checked
            btn = _submit_button(page)
            if btn is not None:
                say(f"submit button found: {btn.inner_text()[:40]!r}")
            else:
                texts = [t.strip()[:30] for t in page.locator("button, input[type=submit], [role=button]")
                         .all_inner_texts() if t.strip()]
                say(f"submit button NOT found; buttons on page: {texts[:15]}")
            for f in raw:
                if f["type"] == "combobox":
                    try:
                        shown = page.locator(f'[data-je="{f["idx"]}"]').evaluate(
                            "e => (e.parentElement.parentElement.innerText || e.value || '').replace(/\\s+/g,' ').trim()")
                    except Exception:  # noqa: BLE001
                        shown = "?"
                    say(f"picker '{f['label'][:40]}' shows: {shown[:60]!r}")
        if missing and dry_run:
            log_event(session, "dry_run", {"form_url": url, "fields": len(raw), "would_wait_for": missing}, app.id)
            session.commit()
            say(f"test fill done (not submitted); a real run would wait for you on: {', '.join(m[:50] for m in missing[:4])}")
            return "dry_run"
        if missing:
            set_status(session, app, Status.needs_input, detail=f"required without an answer: {missing[:6]}")
            log_event(session, "fill_plan", {"form_url": url, "missing": missing}, app.id)
            session.commit()
            say(f"needs your input: {', '.join(m[:50] for m in missing[:4])}")
            return "needs_input"
        if human_check(page):
            return _needs_human(session, app, page, out_dir, say)
        if dry_run:
            log_event(session, "dry_run", {"form_url": url, "fields": len(raw), "flagged": flagged}, app.id)
            session.commit()
            say("dry run: form filled, NOT submitted")
            return "dry_run"
        assert_submittable(app)                                     # R2: approved by the owner, Phase 4
        STATE.current["step"] = "submitting"
        btn = _submit_button(page)
        if btn is None:
            raise RuntimeError("submit button not found or disabled")
        log_event(session, "submit_clicked", {"ats": kind, "form_url": url}, app.id)
        session.commit()
        btn.click()
        return _confirm(session, app, page, out_dir, kind, url, say)
    except Exception as e:
        shot = _shot(page, out_dir / "errors", "error")
        if dry_run:                                         # a test fill never changes the job's status
            log_event(session, "dry_run_error", {"error": f"{e}"[:300], "screenshot": shot}, app.id)
            session.commit()
            say(f"test fill stopped: {e}")
            return "dry_run_error"
        clicked = session.exec(select(EventLog).where(EventLog.application_id == app.id,
                                                      EventLog.type == "submit_clicked")).first()
        set_status(session, app, Status.failed if clicked else Status.needs_input,
                   detail=f"{e}"[:300] + f" · screenshot {shot}")
        session.commit()
        say(f"{'failed' if clicked else 'stopped'}: {e}")
        return "failed" if clicked else "needs_input"
    finally:
        STATE.current["step"] = "done"
        try:
            session.refresh(app)
            keep = os.environ.get("JOBENGINE_HEADLESS") != "1" and (
                dry_run or app.status in (Status.needs_input, Status.needs_human))
            if keep:
                _HELD[job_id] = page
                say("form left open in the browser window for you")
            else:
                page.close()
        except Exception:  # noqa: BLE001
            pass


_NEVER_ASK = re.compile(r"password|passcode|\botp\b|verification code|security question|captcha", re.I)


def resolve_unknown(session, cfg: Config, job: Job, raw: list[dict], answers: list, out_dir: Path, say,
                    *, app_id: int | None = None, asker=None) -> list:
    """Fill the questions the fixed rules could not: question bank first, then ONE text-only Claude call for the
    rest (apply.ask). Sensitive answers and empty answers wait for the owner (question bank 'pending')."""
    from . import answers as bank

    if asker is None:
        from .ask import ask as asker
    todo = []
    for i, (f, a) in enumerate(zip(raw, answers, strict=True)):
        if a.value is not None or f["type"] == "file" or not f["label"].strip() or _NEVER_ASK.search(f["label"]):
            continue
        hit = bank.lookup(session, cfg, job, f["label"], options=f["options"], ftype=f["type"], out_dir=out_dir)
        if hit["status"] == "known":
            a.value, a.source, a.note = hit["answer"], hit["source"], "from your saved answers"
            continue
        if hit["status"] == "pending":
            a.note = "waiting for your answer under 'Questions from application forms'"
            continue
        if hit["kind"] == "sensitive" and not f["required"]:
            continue                                   # optional sensitive questions stay blank
        todo.append((i, f))
    if not todo:
        return answers
    questions = [{"id": i, "question": f["label"][:400], "type": f["type"], "required": f["required"],
                  **({"options": f["options"][:30]} if f["options"] else {})} for i, f in todo]
    jobinfo = {"company": job.client_company or job.company, "title": job.title, "location": job.location,
               "description": (job.description or "")[:3000]}
    say(f"asking Claude (text only) about {len(todo)} new question(s)")
    try:
        res = asker(cfg, bank.approved_facts(session), jobinfo, questions)
    except Exception as e:  # noqa: BLE001 — the owner answers instead; the form waits
        say(f"could not ask Claude: {str(e)[:160]}")
        return answers
    u = res.get("usage") or {}
    log_event(session, "ai_answers", {"questions": len(todo), "model": cfg.targeting.agent.answer_model,
                                      "input_tokens": sum(int(u.get(k) or 0) for k in (
                                          "input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")),
                                      "output_tokens": int(u.get("output_tokens") or 0),
                                      "cost_usd": res.get("cost_usd")}, app_id)
    for i, f in todo:
        given = res["answers"].get(i)
        learned = bank.learn(session, job, f["label"], given, options=f["options"], source="claude-text")
        if learned["use_now"] and given:
            fit = bank._fits_options(given, f["options"])
            if fit is not None:
                answers[i].value, answers[i].source = fit, f"claude-text (saved as question #{learned['id']})"
                continue
        answers[i].note = ("waiting for your answer under 'Questions from application forms'"
                           if learned["status"] == "pending" else "Claude could not answer from your profile")
    session.commit()
    return answers


_GENERIC_LABEL = re.compile(r"^(search|select|choose|)$", re.I)


def _label_neighbours(raw: list[dict]) -> None:
    """A picker with no real label right next to the phone number is its country-code picker."""
    for i, f in enumerate(raw):
        if f["type"] in ("combobox", "select") and _GENERIC_LABEL.match(f["label"].strip()):
            for j in (i + 1, i - 1):
                if 0 <= j < len(raw) and re.search(r"phone|mobile", raw[j]["label"], re.I):
                    f["label"] = f"{raw[j]['label']} (country code)"
                    break


def _fill(page, f: dict, value: str) -> None:
    loc = page.locator(f'[data-je="{f["idx"]}"]')
    t = f["type"]
    if t == "file":
        loc.set_input_files(value)
    elif t == "select":
        loc.select_option(label=value)
    elif t == "radio":
        page.locator(f'[data-je="{f["option_idx"][value]}"]').check(force=True)
    elif t == "checkbox":
        if value.strip().lower() in ("yes", "true", "1"):
            loc.check(force=True)
    elif t == "combobox":
        from rapidfuzz import fuzz

        alts = value.split("|")          # "India|+91" — first is typed, any may match an option
        loc.click()
        loc.fill("")
        loc.type(alts[0].split(",")[0][:40], delay=40)      # "Trivandrum" finds "Trivandrum, Keralam, India"
        page.wait_for_timeout(1200)
        opts = [o for o in page.get_by_role("option").all() if o.is_visible()]
        score = lambda o: max(fuzz.WRatio(a, o.inner_text()) for a in alts)  # noqa: E731
        best = max(opts, key=score, default=None)
        if best is not None and score(best) >= 80:
            best.click()
        else:
            loc.press("Escape")
            loc.fill("")
            raise RuntimeError(f"no option matching {alts[0]!r}")
    else:
        loc.fill(value)


def _submit_button(page):
    cands = page.locator("button, input[type=submit]").filter(has_text=SUBMIT_TEXT).all() + \
        page.locator("input[type=submit]").all()
    for b in reversed(cands):
        try:
            if b.is_visible() and b.is_enabled():
                return b
        except Exception:  # noqa: BLE001
            continue
    return None


def _needs_human(session, app, page, out_dir, say) -> str:
    app.prefill_screenshot = _shot(page, out_dir, "human_check")
    set_status(session, app, Status.needs_human, detail="CAPTCHA / human check — finish this one yourself (R4)")
    session.commit()
    say("CAPTCHA or human check: left for you")
    return "needs_human"


def _confirm(session, app, page, out_dir, kind, url, say) -> str:
    deadline = time.time() + 30
    while time.time() < deadline:
        page.wait_for_timeout(1500)
        try:
            body = page.locator("body").inner_text(timeout=3000)[:30000]
        except Exception:  # noqa: BLE001
            body = ""
        if CONFIRM.search(body) or re.search(r"confirm|thank|success|submitted", page.url, re.I):
            app.confirm_screenshot = _shot(page, out_dir, "confirmation")
            app.applied_at = utcnow()
            app.follow_up_at = utcnow() + dt.timedelta(days=7)
            set_status(session, app, Status.applied, detail=f"submitted via {kind}")
            log_event(session, "submitted", {"ats": kind, "form_url": url}, app.id)
            session.commit()
            say("applied ✓ (confirmation seen)")
            return "applied"
        if human_check(page):
            return _needs_human(session, app, page, out_dir, say)
        errs = [e.inner_text()[:120] for e in page.locator('[role=alert], [aria-invalid=true], .error, .field-error')
                .all()[:6] if e.is_visible() and e.inner_text().strip()]
        if errs:
            app.prefill_screenshot = _shot(page, out_dir, "validation")
            app.flagged_questions_json = json.dumps(errs)
            set_status(session, app, Status.needs_input, detail=f"form rejected submit: {errs[:3]}")
            session.commit()
            say(f"form showed errors, not submitted: {errs[:2]}")
            return "needs_input"
    shot = _shot(page, out_dir / "errors", "no_confirmation")
    set_status(session, app, Status.failed, detail=f"clicked Submit but saw no confirmation; check your email "
                                                    f"before retrying · {shot}")
    session.commit()
    say("no confirmation seen: marked failed, NOT retried (check your email)")
    return "failed"
