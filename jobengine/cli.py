"""JobEngine command line. Stages not yet built refuse to run (phase gates, R10)."""

from __future__ import annotations

import typer
from rich.console import Console
from rich.table import Table
from sqlalchemy import func
from sqlmodel import Session, select

from . import __version__
from .config import load_config
from .db import Application, get_engine, migrate
from .phases import CURRENT_PHASE, PhaseLocked, require_phase

app = typer.Typer(
    help="JobEngine — find, score and prepare tailored job applications. Nothing is submitted without "
    "Vishnu's approval.",
    no_args_is_help=True,
)
console = Console()


def _locked(n: int, what: str) -> None:
    try:
        require_phase(n, what)
    except PhaseLocked as e:
        console.print(f"[yellow]{e}[/yellow]")
        raise typer.Exit(2) from e


@app.command()
def version() -> None:
    """Show version and current phase."""
    console.print(f"jobengine {__version__} — phase {CURRENT_PHASE}")


@app.command("check-config")
def check_config() -> None:
    """Load and validate every file in config/."""
    cfg = load_config()
    p = cfg.profile
    console.print(
        f"[green]OK[/green] profile: {p.name}, {len(p.experience)} roles, {len(p.proof_points)} proof points"
    )
    t = cfg.targeting
    console.print(f"[green]OK[/green] targeting: {len(t.sites)} sites, min score {t.min_fit_score}")
    console.print(f"[green]OK[/green] companies: {len(cfg.companies.companies)} boards")
    pending = []
    if not p.confirmations.email_confirmed:
        pending.append(f"email {p.email} not confirmed")
    if p.availability.notice_period_status != "confirmed":
        pending.append("notice period pending")
    if p.availability.earliest_start_date_status != "confirmed":
        pending.append(f"start date {p.availability.earliest_start_date} provisional")
    for item in pending:
        console.print(f"[yellow]PENDING[/yellow] {item} (blocks submit in Phase 4)")


@app.command("init-db")
def init_db() -> None:
    """Create / migrate data/jobengine.db."""
    v = migrate(get_engine())
    console.print(f"[green]Database ready[/green] (schema version {v})")


@app.command()
def status() -> None:
    """Application counts by status."""
    engine = get_engine()
    migrate(engine)
    with Session(engine) as s:
        rows = s.exec(select(Application.status, func.count()).group_by(Application.status)).all()
    t = Table("status", "count")
    for st, n in rows:
        t.add_row(st, str(n))
    console.print(t if rows else "No applications yet.")


# ---- Phase 1 ----
def _session() -> Session:
    engine = get_engine()
    migrate(engine)
    return Session(engine)


companies_app = typer.Typer(help="Company ATS database (config/companies.yaml).", no_args_is_help=True)
app.add_typer(companies_app, name="companies")


@companies_app.command("verify")
def companies_verify(fix: bool = typer.Option(False, "--fix", help="Try other ATS/slugs; write results back.")):
    """Check every company board against the live public API."""
    _locked(1, "companies verify")
    from .companies import verify, write_companies

    cfg = load_config()
    results = verify(cfg.companies.companies, fix)
    counts: dict[str, int] = {}
    for c, note in results:
        key = note.split(" ->")[0]
        counts[key] = counts.get(key, 0) + 1
        if note != "ok":
            console.print(f"  {c.name:28} {note}")
    console.print(counts)
    if fix:
        write_companies([c for c, _ in results])
        console.print("[green]config/companies.yaml updated[/green]")


@companies_app.command("list")
def companies_list():
    cfg = load_config()
    t = Table("name", "ats", "slug", "enabled", "categories")
    for c in cfg.companies.companies:
        t.add_row(c.name, c.ats, c.slug, str(c.enabled), ",".join(c.categories))
    console.print(t)
    console.print(f"{sum(c.enabled for c in cfg.companies.companies)} enabled / {len(cfg.companies.companies)}")


@companies_app.command("candidates")
def companies_candidates():
    """Companies seen in aggregator/import apply links that are not yet in companies.yaml."""
    from .companies import candidates

    with _session() as s:
        rows = candidates(s)
        t = Table("id", "name", "ats", "slug", "seen via")
        for c in rows:
            t.add_row(str(c.id), c.name, c.ats, c.slug, c.seen_via)
        console.print(t if rows else "No new candidates.")


@companies_app.command("promote")
def companies_promote(ids: list[int]):
    """Add candidates (by id) to config/companies.yaml."""
    from .companies import promote

    cfg = load_config()
    with _session() as s:
        added = promote(s, ids, list(cfg.companies.companies))
    console.print(f"Added: {', '.join(added) or 'nothing'}")


@app.command()
def login(site: str) -> None:
    """Open the persistent browser so you can sign in yourself (no passwords are stored)."""
    _locked(1, "login")
    from .browser import open_for_login

    open_for_login(site)


@app.command()
def discover(source: list[str] = typer.Option(None, "--source", help="ats | himalayas | uxjobs (repeatable)")):
    """Fetch jobs from enabled public sources (read-only)."""
    _locked(1, "discover")
    from .pipeline import discover as run

    with _session() as s:
        stats = run(s, load_config(), source)
    _print_discovery(stats)


def _print_discovery(stats: dict) -> None:
    for name, st in stats["by_source"].items():
        console.print(f"{name:22} fetched {st['fetched']:4}  new {st['new']:4}  seen {st['updated']:4}")
    for e in stats["errors"]:
        console.print(f"[yellow]source error:[/yellow] {e[:200]}")


@app.command("import-url")
def import_url(url: str) -> None:
    """Import one public employer/ATS posting by URL. Account sites are import-only (see import-jd)."""
    _locked(1, "import-url")
    from .imports import import_url as run

    with _session() as s:
        msg, _ = run(s, url)
    console.print(msg)


@app.command("import-jd")
def import_jd(
    company: str = typer.Option(...), title: str = typer.Option(...),
    file: str = typer.Option(None, help="Text file with the job description (default: read stdin)"),
    url: str = typer.Option(None), location: str = typer.Option(None),
) -> None:
    """Import a job from a pasted description (LinkedIn, Naukri, Instahyre, Bayt, Wellfound, ...)."""
    _locked(1, "import-jd")
    import sys
    from pathlib import Path

    from .imports import import_jd as run

    text = Path(file).read_text(encoding="utf-8") if file else sys.stdin.read()
    with _session() as s:
        n = run(s, text, url=url, company=company, title=title, location=location)
    console.print("Imported." if n else "Already in the database.")


@app.command("import-email")
def import_email(path: str) -> None:
    """List job links in saved job-alert emails (.eml file or folder). Public ATS links are imported;
    account-site links are listed for you to paste with import-jd."""
    _locked(1, "import-email")
    from pathlib import Path

    from .imports import account_site, links_from_email
    from .imports import import_url as fetch

    p = Path(path)
    files = sorted(p.glob("*.eml")) if p.is_dir() else [p]
    with _session() as s:
        for f in files:
            for link in links_from_email(f):
                if account_site(link["url"]):
                    console.print(f"[cyan]import-only[/cyan] {link['site']}: {link['url']}  — {link['context']}")
                else:
                    msg, _ = fetch(s, link["url"])
                    console.print(f"{link['url']}: {msg}")


@app.command()
def normalize(all_: bool = typer.Option(False, "--all", help="Re-normalise every job (after a rule change)")) -> None:
    """Parse salary, location, agency for new jobs."""
    _locked(1, "normalize")
    from .pipeline import normalize as run

    with _session() as s:
        console.print(f"Normalised {run(s, load_config(), force=all_)} jobs")


@app.command()
def dedupe() -> None:
    """Mark duplicates across sites and agencies."""
    _locked(1, "dedupe")
    from .pipeline import dedupe as run

    with _session() as s:
        console.print(f"Marked {run(s)} duplicates")


@app.command()
def score(limit: int = typer.Option(None, help="Score at most N jobs (freshest first)"),
          rescore: bool = typer.Option(False, help="Re-score jobs that already have a score")) -> None:
    """Hard filters, then fit scoring."""
    _locked(1, "score")
    from .pipeline import filter_and_score

    with _session() as s:
        st = filter_and_score(s, load_config(), limit=limit, rescore=rescore)
    console.print(f"Scorer: {st['scorer']} | filtered {st['filtered']} | scored {st['scored']}")
    for e in st["score_errors"][:3]:
        console.print(f"[yellow]{e[:300]}[/yellow]")
    if st.get("llm_disabled"):
        console.print(f"[red]{st['llm_disabled']} — remaining jobs got the keyword score.[/red]")


@app.command()
def run(limit: int = typer.Option(None, help="Max jobs to score this run"),
        source: list[str] = typer.Option(None, "--source")) -> None:
    """Phase 1 chain: discover -> normalize -> dedupe -> filter+score -> runs/<date>/discovery.csv."""
    _locked(1, "run")
    import json

    from .pipeline import dedupe as dd
    from .pipeline import discover as disc
    from .pipeline import export_csv, filter_and_score, run_dir
    from .pipeline import normalize as norm

    cfg = load_config()
    out = run_dir()
    with _session() as s:
        stats = disc(s, cfg, source)
        _print_discovery(stats)
        console.print(f"Normalised {norm(s, cfg)} | duplicates marked {dd(s)}")
        st = filter_and_score(s, cfg, limit=limit)
        console.print(f"Scorer: {st['scorer']} | filtered {st['filtered']} | scored {st['scored']}")
        rows = export_csv(s, cfg, out / "discovery.csv")
    (out / "run_log.json").write_text(json.dumps({"discovery": stats, "scoring": st}, indent=1, default=str),
                                      encoding="utf-8")
    console.print(f"[green]Wrote {out / 'discovery.csv'}[/green] ({len(rows)} rows)")
    _print_top(rows, 15)
    from .dashboard import build

    with _session() as s:
        console.print(f"[green]Dashboard:[/green] {build(s, cfg)}")


shortlist_app = typer.Typer(help="Score a shortlist in a Claude Code session (no API credit).",
                            no_args_is_help=True)
app.add_typer(shortlist_app, name="shortlist")


@shortlist_app.command("export")
def shortlist_export(n: int = typer.Option(25, help="How many top rules-scored jobs")) -> None:
    """Write runs/<date>/shortlist.json for Claude Code to score."""
    from .pipeline import run_dir
    from .shortlist import export

    path = run_dir() / "shortlist.json"
    with _session() as s:
        k = export(s, load_config(), path, n=n)
    console.print(f"Exported {k} jobs to {path}\nIn Claude Code, ask: \"score the JobEngine shortlist\". "
                  f"It writes shortlist_scores.json next to it; then run: jobengine shortlist import")


@shortlist_app.command("import")
def shortlist_import(file: str = typer.Option(None, help="Default: runs/<date>/shortlist_scores.json")) -> None:
    """Validate and store scores written in a Claude Code session."""
    from pathlib import Path

    from .pipeline import run_dir
    from .shortlist import import_scores

    path = Path(file) if file else run_dir() / "shortlist_scores.json"
    with _session() as s:
        ok, errors = import_scores(s, load_config(), path)
    console.print(f"Imported {ok} scores")
    for e in errors:
        console.print(f"[yellow]{e}[/yellow]")


@app.command()
def dashboard(open_: bool = typer.Option(False, "--open", help="Open in your browser")) -> None:
    """Build runs/dashboard.html: pipeline, recommended jobs, applications, activity, sources."""
    from .dashboard import build

    with _session() as s:
        path = build(s, load_config())
    console.print(f"[green]Dashboard:[/green] {path}")
    if open_:
        import webbrowser

        webbrowser.open(path.as_uri())


@app.command()
def top(n: int = typer.Argument(15)) -> None:
    """Show the top N recommended jobs from the database."""
    from .pipeline import export_csv, run_dir

    with _session() as s:
        rows = export_csv(s, load_config(), run_dir() / "discovery.csv")
    _print_top(rows, n)


def _print_top(rows: list[dict], n: int) -> None:
    t = Table("#", "score", "company", "title", "location", "salary", "why", show_lines=True)
    shown = [r for r in rows if r["list"] == "recommended"][:n]
    for r in shown:
        t.add_row(str(r["job_id"]), str(r["score"]), r["company"], r["title"], r["location_bucket"] or "",
                  r["salary"], r["why_match"][:160])
    console.print(t if shown else "No recommended jobs yet.")


# ---- Phase 2-5 ----
tailor_app = typer.Typer(help="Tailored resume + cover letter per job (verified against profile.yaml).",
                         no_args_is_help=True)
app.add_typer(tailor_app, name="tailor")


def _print_tailor(results: list[dict]) -> None:
    for r in results:
        colour = {"tailored": "green", "rejected": "yellow"}.get(r["status"], "red")
        console.print(f"[{colour}]job {r['job_id']}: {r['status']}[/{colour}]"
                      + (f"  resume {r.get('resume_pages')}p" if r.get("resume") else ""))
        for e in r.get("errors", [])[:12]:
            console.print(f"    - {e}")
        for n in r.get("notes", []):
            console.print(f"    note: {n}")


@tailor_app.command("export")
def tailor_export(ids: list[int]) -> None:
    """Write runs/<date>/tailor_request.json (profile, voice rules, full job posts) for Claude Code."""
    _locked(2, "tailor export")
    from .phase2 import export_request
    from .pipeline import run_dir

    path = run_dir() / "tailor_request.json"
    with _session() as s:
        n = export_request(s, load_config(), ids, path)
    console.print(f"Exported {n} jobs to {path}\nIn Claude Code ask: \"tailor the JobEngine request\"; "
                  "it writes tailored.json next to it; then: jobengine tailor import")


@tailor_app.command("import")
def tailor_import(file: str = typer.Option(None, help="Default: runs/<date>/tailored.json")) -> None:
    """Verify (verify_traceability + cover-letter checks), then render PDFs. Unverified content never renders."""
    _locked(2, "tailor import")
    from pathlib import Path

    from .phase2 import diff_view, import_tailoring
    from .pipeline import run_dir

    cfg = load_config()
    path = Path(file) if file else run_dir() / "tailored.json"
    with _session() as s:
        results = import_tailoring(s, cfg, path, run_dir())
        _print_tailor(results)
        console.print(f"Diff view: {diff_view(s, cfg, run_dir())}")


@tailor_app.command("rules")
def tailor_rules(ids: list[int]) -> None:
    """No-model tailoring: selects and reorders existing bullets verbatim (resume only, no cover letter)."""
    _locked(2, "tailor rules")
    from .phase2 import diff_view, rules
    from .pipeline import run_dir

    cfg = load_config()
    with _session() as s:
        _print_tailor(rules(s, cfg, ids, run_dir()))
        console.print(f"Diff view: {diff_view(s, cfg, run_dir())}")


@app.command()
def render() -> None:
    """Re-verify and re-render every tailoring.json in today's run folder (e.g. after a template change)."""
    _locked(2, "render")
    from .phase2 import apply_tailoring
    from .pipeline import run_dir
    from .tailor import Tailoring

    cfg = load_config()
    with _session() as s:
        res = [{"job_id": t.job_id, **apply_tailoring(s, cfg, t, run_dir(), "re-render")}
               for t in (Tailoring.model_validate_json(f.read_text(encoding="utf-8"))
                         for f in sorted(run_dir().glob("*/tailoring.json")))]
    _print_tailor(res)


@app.command()
def prefill() -> None:
    """How prefill works: plan -> fill in your browser -> mark ready. Never submits."""
    _locked(3, "prefill")
    console.print(
        "1. jobengine fill-plan <job_id> --fields fields.json --url <form url>\n"
        "   (fields.json: the form's questions, read from the page by Claude in Chrome)\n"
        "2. The form is filled in your own Chrome from fill_plan.json; flagged questions stay blank.\n"
        "3. jobengine mark-prefilled <job_id> --screenshot <png>   -> status 'ready' for your review.\n"
        "Submit stays yours: nothing in JobEngine clicks Submit.")


@app.command("fill-plan")
def fill_plan(job_id: int, fields: str = typer.Option(..., help="JSON list of {label,type,required,options}"),
              url: str = typer.Option(..., help="Application form URL")) -> None:
    """Map each form question to an answer from profile.yaml / form_answers.yaml; flag the rest (R6)."""
    _locked(3, "fill-plan")
    import json
    from pathlib import Path

    from sqlmodel import select

    from .db import Application
    from .prefill import FormField, save_plan

    cfg = load_config()
    raw = json.loads(Path(fields).read_text(encoding="utf-8"))
    with _session() as s:
        app_row = s.exec(select(Application).where(Application.job_id == job_id)).first()
        if not app_row or not app_row.resume_path:
            console.print("[red]Tailor this job first (no resume).[/red]")
            raise typer.Exit(1)
        out_dir = Path(app_row.resume_path).parent
        plan = save_plan(s, cfg, job_id, [FormField(**f) for f in raw], out_dir, url)
    t = Table(title=f"{plan['company']} — {plan['title']}")
    for c in ("Question", "Answer", "From", "Note"):
        t.add_column(c, overflow="fold")
    for a in plan["answers"]:
        val = "[red]— blank —[/red]" if a["value"] is None else str(a["value"])[:80]
        t.add_row(("* " if a["required"] else "") + a["label"], val, a["source"], a["note"])
    console.print(t)
    if plan["required_unanswered"]:
        console.print(f"[yellow]Required but unanswered → needs_input: {plan['required_unanswered']}[/yellow]")
    console.print(f"Saved {out_dir / 'fill_plan.json'}")


@app.command("mark-prefilled")
def mark_prefilled_cmd(job_id: int, screenshot: str = typer.Option(None)) -> None:
    """Record that the form is filled in the browser (not submitted); queue it for your review."""
    _locked(3, "mark-prefilled")
    from .prefill import mark_prefilled

    with _session() as s:
        try:
            a = mark_prefilled(s, load_config(), job_id, screenshot)
        except ValueError as e:
            console.print(f"[red]{e}[/red]")
            raise typer.Exit(1) from e
        console.print(f"job {job_id}: {a.status}")


@app.command()
def review() -> None:
    """List applications waiting for you: documents, fill plan, flagged questions, screenshot."""
    _locked(3, "review")
    import json

    from sqlmodel import select

    from .db import Application, Job, Status

    with _session() as s:
        rows = s.exec(select(Application).where(Application.status.in_(
            [Status.tailored, Status.ready, Status.needs_input]))).all()
        if not rows:
            console.print("Nothing waiting for review.")
            return
        t = Table(title="Waiting for you")
        for c in ("Job", "Company / role", "Status", "Flagged", "Files"):
            t.add_column(c, overflow="fold")
        for a in sorted(rows, key=lambda r: (r.status != Status.ready, r.job_id)):
            j = s.get(Job, a.job_id)
            flagged = json.loads(a.flagged_questions_json or "[]")
            files = "\n".join(x for x in (a.resume_path, a.cover_path, a.prefill_screenshot) if x)
            t.add_row(str(a.job_id), f"{j.client_company or j.company}\n{j.title}", str(a.status),
                      "\n".join(str(f)[:60] for f in flagged[:5]) or "-", files)
        console.print(t)


def _owner_terminal() -> None:
    """Approval is the owner's act (R2): require an interactive terminal, so no script or agent can pipe a yes."""
    import sys

    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        console.print("[red]Approve/reject only from your own terminal or the dashboard (jobengine serve).[/red]")
        raise typer.Exit(2)


@app.command()
def approve(ids: list[int]) -> None:
    """Approve applications (owner only, interactive). Then `jobengine submit` or the dashboard applies them."""
    _locked(4, "approve")
    _owner_terminal()
    from .db import Status, set_status

    with _session() as s:
        for jid in ids:
            a = s.exec(select(Application).where(Application.job_id == jid)).first()
            if not a:
                console.print(f"job {jid}: not found")
                continue
            if not typer.confirm(f"Approve job {jid} ({a.status}) for automatic submission?"):
                continue
            set_status(s, a, Status.approved, by_owner=True, detail="approved in terminal")
        s.commit()


@app.command()
def reject(ids: list[int], reason: str = typer.Option(..., "--reason")) -> None:
    """Mark jobs as not interested (owner only, interactive)."""
    _locked(4, "reject")
    _owner_terminal()
    from .db import Status, set_status

    with _session() as s:
        for jid in ids:
            a = s.exec(select(Application).where(Application.job_id == jid)).first()
            if a:
                set_status(s, a, Status.rejected, by_owner=True, detail=reason)
        s.commit()


@app.command()
def submit(ids: list[int] = typer.Argument(None),
           dry_run: bool = typer.Option(False, "--dry-run",
                                        help="Fill the forms in a visible window; never submit")) -> None:
    """Apply to approved jobs (all approved if no ids). --dry-run fills without submitting, any status."""
    _locked(4, "submit")
    import time

    from . import apply as worker
    from .db import Status

    with _session() as s:
        if not ids:
            ids = [a.job_id for a in s.exec(select(Application).where(Application.status == Status.approved)).all()]
    if not ids:
        console.print("Nothing approved.")
        return
    worker.enqueue(ids, dry_run=dry_run)
    shown = 0
    while worker.STATE.running:
        time.sleep(2)
        log = list(worker.STATE.log)[::-1]
        for line in log[shown:]:
            console.print(f"{line['ts']} #{line['job']} {line['msg']}")
        shown = len(log)
    for line in list(worker.STATE.log)[::-1][shown:]:
        console.print(f"{line['ts']} #{line['job']} {line['msg']}")


@app.command()
def serve(port: int = typer.Option(8765), no_open: bool = typer.Option(False, "--no-open")) -> None:
    """Open the dashboard app: filter, pick, tailor, approve & apply, track status."""
    from .web import serve as run_server

    run_server(port, open_browser=not no_open)


@app.command()
def picks(n: int = typer.Option(30)) -> None:
    """Jobs matching the filters saved in the dashboard (data/filters.json)."""
    from .dashboard import collect

    with _session() as s:
        data = collect(s, load_config())
    rows = sorted([j for j in data["jobs"] if j["match"]], key=lambda j: -(j["score"] or 0))[:n]
    t = Table("#", "score", "company", "title", "location", "status")
    for j in rows:
        t.add_row(str(j["id"]), str(j["score"]), j["company"], j["title"], j["location"][:30], j["status"])
    console.print(t)
    console.print(f"Filters: {data['filters']}")


@app.command("mark-applied")
def mark_applied(job_id: int) -> None:
    """Record an application you submitted yourself."""
    _locked(4, "mark-applied")
    from .db import Status, set_status, utcnow

    with _session() as s:
        a = s.exec(select(Application).where(Application.job_id == job_id)).first()
        a.applied_at = a.applied_at or utcnow()
        set_status(s, a, Status.applied, detail="applied by owner (manual)")
        s.commit()
    console.print(f"job {job_id}: applied")


@app.command("run-daily")
def run_daily() -> None:
    _locked(5, "run-daily")


# ---- Claude in Chrome agent (see jobengine/agent.py and .claude/skills/) ----
agent_app = typer.Typer(help="Commands Claude Code calls while applying in Chrome. Output is JSON.",
                        no_args_is_help=True)
app.add_typer(agent_app, name="agent")


def _out(obj) -> None:
    import json
    import sys

    sys.stdout.reconfigure(encoding="utf-8")
    print(json.dumps(obj, ensure_ascii=False, indent=1, default=str))


def _opts(options: str | None) -> list[str]:
    return [o.strip() for o in (options or "").split("|") if o.strip()]


@agent_app.command("brief")
def agent_brief(job_id: int, no_wait: bool = typer.Option(False, "--no-wait")) -> None:
    """Everything Claude needs to apply to one approved job."""
    _locked(4, "agent brief")
    from .agent import brief

    with _session() as s:
        _out(brief(s, load_config(), job_id, wait=not no_wait))


@agent_app.command("answer")
def agent_answer(job_id: int, question: str = typer.Option(..., "--question"),
                 options: str = typer.Option(None, "--options", help="Choices separated by |"),
                 type_: str = typer.Option("text", "--type",
                                           help="text | textarea | select | radio | checkbox | file")):
    """Answer one form question from your profile, form_answers.yaml and the learned question bank."""
    from pathlib import Path

    from .answers import lookup
    from .db import Job

    with _session() as s:
        job = s.get(Job, job_id)
        app_ = s.exec(select(Application).where(Application.job_id == job_id)).first()
        out_dir = Path(app_.resume_path).parent if app_ and app_.resume_path else None
        _out(lookup(s, load_config(), job, question, options=_opts(options), ftype=type_, out_dir=out_dir))


@agent_app.command("learn")
def agent_learn(job_id: int, question: str = typer.Option(..., "--question"),
                answer: str = typer.Option("", "--answer"), options: str = typer.Option(None, "--options")):
    """Save a question JobEngine had no answer for, with your best truthful answer."""
    from .answers import learn
    from .db import Job

    with _session() as s:
        _out(learn(s, s.get(Job, job_id), question, answer or None, options=_opts(options)))


@agent_app.command("result")
def agent_result(job_id: int,
                 status: str = typer.Option(..., "--status",
                                            help="applied | needs_input | needs_human | failed | skipped"),
                 note: str = typer.Option("", "--note", help="confirmation text or what went wrong"),
                 questions: str = typer.Option(None, "--questions", help="Unanswered questions separated by ||"),
                 via: str = typer.Option(None, "--via", help="e.g. linkedin when applied with Easy Apply"),
                 hold: bool = typer.Option(False, "--hold", help="the form stays open in Chrome for the owner"),
                 url: str = typer.Option(None, "--url", help="with --hold: the URL of the form tab left open"),
                 tab: int = typer.Option(None, "--tab", help="with --hold: the Chrome tab id of that form")):
    """Record how the application ended (or that it is held open for the owner)."""
    _locked(4, "agent result")
    from .agent import record_result

    qs = [q.strip() for q in (questions or "").split("||") if q.strip()]
    with _session() as s:
        _out(record_result(s, load_config(), job_id, status, note=note, questions=qs, via=via, hold=hold,
                           url=url, tab=tab))


@agent_app.command("wait")
def agent_wait(job_id: int, seconds: int = typer.Option(30, "--seconds", help="1-60")) -> None:
    """Pause while a held form waits for the owner; reports answers they gave meanwhile."""
    from .agent import wait_for_owner

    with _session() as s:
        _out(wait_for_owner(s, load_config(), job_id, seconds))


@agent_app.command("known")
def agent_known(urls: list[str]) -> None:
    """Which of these job URLs are already in JobEngine (skip opening them)."""
    from .agent import known_urls

    with _session() as s:
        _out({"known": known_urls(s, urls)})


def _inbox():
    import datetime as dt

    from .config import DATA_DIR

    d = DATA_DIR / "inbox"
    d.mkdir(parents=True, exist_ok=True)
    return d / f"chrome_{dt.date.today():%Y%m%d}.json"


@agent_app.command("stage")
def agent_stage(url: str = typer.Option(None, "--url"), title: str = typer.Option(None, "--title"),
                company: str = typer.Option(None, "--company"), site: str = typer.Option(None, "--site",
                                                                                     help="linkedin|indeed|naukri"),
                location: str = typer.Option(None, "--location"), posted: str = typer.Option(None, "--posted"),
                salary: str = typer.Option(None, "--salary"),
                easy_apply: str = typer.Option(None, "--easy-apply", help="yes | no"),
                employer_url: str = typer.Option(None, "--employer-url"),
                description: str = typer.Option(None, "--description", help="full job description text")) -> None:
    """Add one job read in Chrome to today's inbox. Give it with options (preferred):
    agent stage --site naukri --url URL --title T --company C --location L --description TEXT
    (or pipe JSON on stdin)."""
    import json
    import sys

    if url:
        ea = {"yes": True, "true": True, "no": False, "false": False}.get((easy_apply or "").lower())
        items = [{"site": site, "url": url, "title": title, "company": company, "location": location,
                  "posted": posted, "salary": salary, "easy_apply": ea, "employer_url": employer_url,
                  "description": description}]
    else:
        sys.stdin.reconfigure(encoding="utf-8")
        data = json.loads(sys.stdin.read())
        items = data if isinstance(data, list) else [data]
    path = _inbox()
    have = json.loads(path.read_text(encoding="utf-8")) if path.exists() else []
    urls = {h.get("url") for h in have}
    new = [i for i in items if i.get("url") not in urls]
    path.write_text(json.dumps(have + new, ensure_ascii=False, indent=1), encoding="utf-8")
    _out({"staged": len(new), "duplicates_skipped": len(items) - len(new), "inbox_total": len(have) + len(new),
          "file": str(path)})


@agent_app.command("ingest")
def agent_ingest(file: str = typer.Argument(None, help="Default: today's inbox from `agent stage`")) -> None:
    """Add jobs read from LinkedIn / Indeed / Naukri in Chrome (JSON list), then score them."""
    import json
    from pathlib import Path

    from .agent import ingest

    items = json.loads(Path(file or _inbox()).read_text(encoding="utf-8"))
    with _session() as s:
        _out(ingest(s, load_config(), items if isinstance(items, list) else items.get("jobs", [])))


@agent_app.command("cards")
def agent_cards(cards: str = typer.Option(..., "--cards",
                                          help="one card per line: url ;; title ;; card text (lines joined by ' | ')")
                ) -> None:
    """Save every job card read from one search page in a single step (they land in 'Saved from lists')."""
    from .clip import save_cards

    with _session() as s:
        _out(save_cards(s, load_config(), cards))


@agent_app.command("searches")
def agent_searches() -> None:
    """The LinkedIn / Indeed / Naukri searches to read in Chrome (config/targeting.yaml, boards)."""
    b = load_config().targeting.boards
    _out({"searches": [{"site": c.site, "url": str(c.url)} for c in b.chrome_searches],
          "pages_per_search": b.chrome_pages_per_search, "max_new_jobs": b.chrome_max_new_jobs_per_run})


if __name__ == "__main__":
    app()
