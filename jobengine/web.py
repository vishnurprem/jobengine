"""Local dashboard app: `jobengine serve` -> http://127.0.0.1:8765

Read the pipeline, set your filters, pick jobs, tailor, approve-and-apply, update statuses. Bound to 127.0.0.1;
every POST needs the per-session token embedded in the page and a same-origin request (blocks other websites
and DNS-rebinding from driving it). Approving here is the owner's review step (R2)."""

from __future__ import annotations

import json
import secrets
import threading
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from sqlmodel import Session, select

from . import apply as worker
from .config import ROOT, RUNS_DIR, load_config
from .db import Application, Job, Status, get_engine, log_event, migrate, set_status, utcnow
from .filters import Filters
from .filters import load as load_filters
from .filters import save as save_filters

TOKEN = secrets.token_urlsafe(24)
ENGINE = None
JOBS_RUNNING = {"discover": False, "message": ""}

# Statuses from which the owner can approve-and-apply. failed is excluded: an uncertain submit is never
# re-sent automatically (R7) — the owner checks and marks it.
APPLYABLE = {Status.scored, Status.tailored, Status.ready, Status.needs_input, Status.needs_human, Status.approved}
MANUAL = {"applied", "response", "interview", "offer", "closed", "rejected_by_company"}


def _session() -> Session:
    return Session(ENGINE)


def page_html() -> str:
    from jinja2 import Environment, FileSystemLoader, select_autoescape

    from .dashboard import collect

    cfg = load_config()
    with _session() as s:
        data = collect(s, cfg, live=True)
    env = Environment(loader=FileSystemLoader(ROOT / "templates"), autoescape=select_autoescape(["html", "j2"]))
    return env.get_template("dashboard.html.j2").render(
        data_json=json.dumps(data, default=str).replace("</", "<\\/"), d=data, live=True, token=TOKEN)


# ---------------- actions ----------------
def act_apply(ids: list[int], dry_run: bool = False) -> dict:
    """Apply = approve the selected jobs and hand them to Claude in your Chrome. Test fill = the old Playwright
    filler, without submitting (supported ATS forms only)."""
    from . import agent, agent_runner

    if not dry_run:
        if agent_runner.running():
            raise ValueError("Claude is still working on the previous batch; wait for it or stop it")
        if not agent_runner.find_claude():
            raise ValueError(agent_runner.INSTALL_HINT)
    ok, skipped, jobs = [], [], []
    with _session() as s:
        for jid in ids:
            app = s.exec(select(Application).where(Application.job_id == jid)).first()
            job = s.get(Job, jid)
            if not app or not job:
                skipped.append([jid, "not found"])
                continue
            if app.status not in APPLYABLE:
                skipped.append([jid, f"status is {app.status}"])
                continue
            if dry_run:
                kind, why = worker.form_url(job)
                if not kind:
                    skipped.append([jid, "test fill works on Greenhouse/Lever/Ashby/Rippling/Workable forms only"])
                    continue
            else:
                r = agent.route(job)
                if r["mode"] == "none":
                    skipped.append([jid, r["label"]])
                    continue
                if app.status != Status.approved:
                    set_status(s, app, Status.approved, by_owner=True, detail="approved in dashboard (Apply)")
                jobs.append({"id": jid, "company": job.client_company or job.company, "title": job.title,
                             "route": r["label"]})
            ok.append(jid)
        s.commit()
    if ok and dry_run:
        worker.enqueue(ok, dry_run=True, engine=ENGINE)
    elif ok:
        agent_runner.start("apply", agent_runner.apply_prompt(jobs), ok)
    return {"queued": ok, "skipped": skipped}


def act_scan() -> dict:
    from . import agent_runner

    return agent_runner.start("scan", agent_runner.scan_prompt())


def act_answer(qid: int, answer: str) -> dict:
    from .answers import owner_answer

    with _session() as s:
        row = owner_answer(s, qid, answer)
        return {"ok": True, "id": row.id}


def act_forget(qid: int) -> dict:
    from .answers import forget

    with _session() as s:
        forget(s, qid)
    return {"ok": True}


def act_reject(ids: list[int], reason: str) -> dict:
    with _session() as s:
        for jid in ids:
            app = s.exec(select(Application).where(Application.job_id == jid)).first()
            if app and app.status not in (Status.applied, Status.response, Status.interview, Status.offer):
                set_status(s, app, Status.rejected, by_owner=True, detail=reason or "rejected in dashboard")
        s.commit()
    return {"ok": True}


def act_tailor(ids: list[int]) -> dict:
    from .phase2 import rules
    from .pipeline import run_dir

    with _session() as s:
        res = rules(s, load_config(), ids, run_dir())
    return {"results": [{"job_id": r["job_id"], "status": r["status"], "errors": r.get("errors", [])[:3]}
                        for r in res]}


def act_claude_queue(ids: list[int]) -> dict:
    path = ROOT / "data" / "claude_queue.json"
    q = json.loads(path.read_text(encoding="utf-8")) if path.exists() else []
    q = sorted(set(q) | set(ids))
    path.write_text(json.dumps(q), encoding="utf-8")
    with _session() as s:
        for jid in ids:
            app = s.exec(select(Application).where(Application.job_id == jid)).first()
            if app:
                log_event(s, "queued_for_claude", {"job_id": jid}, app.id)
        s.commit()
    return {"queue": q}


def act_status(jid: int, status: str, note: str = "") -> dict:
    if status not in MANUAL:
        raise ValueError(f"status must be one of {sorted(MANUAL)}")
    with _session() as s:
        app = s.exec(select(Application).where(Application.job_id == jid)).first()
        st = Status.closed if status == "rejected_by_company" else Status(status)
        if st == Status.applied and not app.applied_at:
            app.applied_at = utcnow()
        set_status(s, app, st, detail=(note or "updated in dashboard") + (" · company said no"
                                                                          if status == "rejected_by_company" else ""))
        s.commit()
    return {"ok": True}


def act_form_url(jid: int, url: str) -> dict:
    if not url.startswith("https://"):
        raise ValueError("application link must start with https://")
    with _session() as s:
        job = s.get(Job, jid)
        d = json.loads(job.flags_json or "{}") if job.flags_json else {}
        d = d if isinstance(d, dict) else {}
        d["form_url"] = url
        job.flags_json = json.dumps(d)
        s.add(job)
        app = s.exec(select(Application).where(Application.job_id == jid)).first()
        log_event(s, "form_url_set", {"url": url}, app.id if app else None)
        s.commit()
    return {"ok": True, "check": worker.form_url(job)}


def act_import(url: str, text: str, company: str, title: str, location: str) -> dict:
    """Add one job: a public employer/ATS link is fetched; LinkedIn/Naukri/Indeed etc. are never fetched, so
    their description is pasted by you. The job is then normalised, de-duplicated and scored."""
    from .imports import account_site, import_jd, import_url
    from .pipeline import dedupe, filter_and_score, normalize

    url = url.strip()
    if url and not url.startswith("http"):
        raise ValueError("the link must start with http")
    cfg = load_config()
    with _session() as s:
        if text.strip():
            if not (company.strip() and title.strip()):
                raise ValueError("company and job title are needed with a pasted description")
            if len(text.strip()) < 200:
                raise ValueError("paste the full job description (at least a few paragraphs)")
            new = import_jd(s, text, url=url or None, company=company.strip(), title=title.strip(),
                            location=location.strip() or None)
            msg = f"Added {title.strip()} — {company.strip()}" if new else "Already in the database"
        elif url:
            if account_site(url) == "LinkedIn":
                from .discover.linkedin import fetch_one
                from .pipeline import store_raw_jobs

                raw = fetch_one(url)
                if not raw:
                    raise ValueError("couldn't read that LinkedIn job publicly: paste its description, company "
                                     "and title")
                new, _ = store_raw_jobs(s, [raw])
                s.commit()
                msg = f"Added {raw.title} — {raw.company}" if new else "Already in the database"
            elif account_site(url):
                raise ValueError(f"{account_site(url)} needs you signed in: paste the job description, company and "
                                 "title too (or use “Scan job boards in Chrome”)")
            else:
                msg, new = import_url(s, url)
        else:
            raise ValueError("paste a link or a job description")
        normalize(s, cfg)
        dedupe(s)
        filter_and_score(s, cfg)
    return {"message": msg, "new": new}


def act_discover() -> dict:
    if JOBS_RUNNING["discover"]:
        return {"ok": False, "message": "already running"}

    def run():
        from .dashboard import build
        from .pipeline import dedupe, discover, export_csv, filter_and_score, normalize, run_dir

        JOBS_RUNNING.update(discover=True, message="finding new jobs…")
        try:
            cfg = load_config()
            with _session() as s:
                stats = discover(s, cfg)
                normalize(s, cfg)
                dedupe(s)
                st = filter_and_score(s, cfg)
                export_csv(s, cfg, run_dir() / "discovery.csv")
                (run_dir() / "run_log.json").write_text(json.dumps({"discovery": stats, "scoring": st}, indent=1,
                                                                   default=str), encoding="utf-8")
                build(s, cfg)
            JOBS_RUNNING["message"] = f"done: {sum(v.get('new', 0) for v in stats.get('by_source', {}).values())} " \
                                      f"new jobs, {st.get('scored', 0)} scored"
        except Exception as e:  # noqa: BLE001
            JOBS_RUNNING["message"] = f"run failed: {e}"
        finally:
            JOBS_RUNNING["discover"] = False

    threading.Thread(target=run, daemon=True).start()
    return {"ok": True}


# ---------------- HTTP ----------------
class Handler(BaseHTTPRequestHandler):
    server_version = "JobEngine"

    def log_message(self, *a):  # quiet
        pass

    def _host_ok(self) -> bool:
        host = (self.headers.get("Host") or "").split(":")[0]
        return host in ("127.0.0.1", "localhost")

    def _send(self, code: int, body: bytes, ctype: str = "application/json") -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", "DENY")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj, default=str).encode())

    def do_GET(self):  # noqa: N802
        if not self._host_ok():
            return self._send(HTTPStatus.FORBIDDEN, b"bad host", "text/plain")
        u = urlparse(self.path)
        if u.path == "/":
            return self._send(200, page_html().encode(), "text/html; charset=utf-8")
        if u.path == "/api/data":
            from .dashboard import collect

            with _session() as s:
                return self._json(collect(s, load_config(), live=True))
        if u.path == "/api/worker":
            from . import agent_runner

            return self._json({**worker.STATE.view(), "discover": JOBS_RUNNING,
                               "agent": {**agent_runner.STATE.view(), "running": agent_runner.running()}})
        if u.path == "/files":
            p = (RUNS_DIR / parse_qs(u.query).get("p", [""])[0]).resolve()
            if RUNS_DIR.resolve() not in p.parents or not p.is_file():
                return self._send(404, b"not found", "text/plain")
            ctype = {".pdf": "application/pdf", ".png": "image/png", ".jpg": "image/jpeg",
                     ".txt": "text/plain; charset=utf-8", ".html": "text/html; charset=utf-8"}.get(p.suffix,
                                                                                               "application/octet-stream")
            return self._send(200, p.read_bytes(), ctype)
        self._send(404, b"not found", "text/plain")

    def do_POST(self):  # noqa: N802
        n = min(int(self.headers.get("Content-Length") or 0), 2_000_000)
        raw_body = self.rfile.read(n) if n else b""      # always read the body, so refusals don't reset the socket
        if not self._host_ok() or self.headers.get("X-JobEngine-Token") != TOKEN:
            return self._send(HTTPStatus.FORBIDDEN, b'{"error":"forbidden"}')
        origin = self.headers.get("Origin", "")
        if origin and urlparse(origin).hostname not in ("127.0.0.1", "localhost"):
            return self._send(HTTPStatus.FORBIDDEN, b'{"error":"bad origin"}')
        try:
            body = json.loads(raw_body or b"{}")
            ids = [int(i) for i in body.get("ids", [])]
            path = urlparse(self.path).path
            if path == "/api/apply":
                return self._json(act_apply(ids, dry_run=bool(body.get("dry_run"))))
            if path == "/api/stop":
                from . import agent_runner

                worker.STATE.stop = True
                with worker._LOCK:
                    worker.STATE.queue.clear()
                agent_runner.stop()
                return self._json({"ok": True})
            if path == "/api/scan":
                return self._json(act_scan())
            if path == "/api/answer":
                return self._json(act_answer(int(body["id"]), str(body.get("answer", ""))))
            if path == "/api/forget":
                return self._json(act_forget(int(body["id"])))
            if path == "/api/reject":
                return self._json(act_reject(ids, body.get("reason", "")))
            if path == "/api/tailor":
                return self._json(act_tailor(ids))
            if path == "/api/claude":
                return self._json(act_claude_queue(ids))
            if path == "/api/status":
                return self._json(act_status(int(body["id"]), body["status"], body.get("note", "")))
            if path == "/api/form_url":
                return self._json(act_form_url(int(body["id"]), body["url"].strip()))
            if path == "/api/filters":
                f = Filters.model_validate(body)
                save_filters(f)
                return self._json(f.model_dump())
            if path == "/api/import":
                return self._json(act_import(body.get("url", ""), body.get("text", ""), body.get("company", ""),
                                             body.get("title", ""), body.get("location", "")))
            if path == "/api/discover":
                return self._json(act_discover())
            return self._json({"error": "unknown action"}, 404)
        except (ValueError, KeyError, PermissionError) as e:
            return self._json({"error": str(e)}, 400)


def serve(port: int = 8765, open_browser: bool = True) -> None:
    global ENGINE
    ENGINE = get_engine()
    migrate(ENGINE)
    load_filters()
    httpd = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    url = f"http://127.0.0.1:{port}/"
    print(f"JobEngine dashboard: {url}  (Ctrl+C to stop)")
    if open_browser:
        webbrowser.open(url)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()


def rel(path: str | None) -> str | None:
    """Path under runs/ for the /files endpoint, or None."""
    if not path:
        return None
    try:
        return Path(path).resolve().relative_to(RUNS_DIR.resolve()).as_posix()
    except ValueError:
        return None
