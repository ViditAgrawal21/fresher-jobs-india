"""`python -m jobhunt serve`: the dashboard on http://127.0.0.1:8765, wired to your files.

Unlike the static dashboard.html, this page:
- saves every board move straight into tracker.xlsx;
- opens each tailored resume, report and job description;
- checks every Ready job is still open on the company's own job board (on start, once a
  day, and from the "Check jobs are still open" button), and skips closed jobs;
- finds more jobs ("Find more jobs": company and remote job boards, ranked by how well the JD
  matches your profile and by your location preferences), and tailors a resume to any match or
  to a job you add by its link;
- runs autofill, either for one job (the Autofill button on a Ready card) or for the top N
  fresh ready jobs. A browser window opens with one tab per job and the form filled in. You check
  each form and click Submit yourself; a thank-you page marks the job Submitted.

The server listens on 127.0.0.1 only and refuses requests from other sites, so nothing on
your network or in another browser tab can read or change the tracker.
"""

from __future__ import annotations

import logging
import queue
import socket
import threading
from dataclasses import dataclass, field
from datetime import date

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from pydantic import BaseModel, Field

from jobhunt import autofill, verify
from jobhunt.dashboard import build_data, render
from jobhunt.prep import PREP_STAGES
from jobhunt.settings import JobhuntSettings
from jobhunt.tracker import Tracker

log = logging.getLogger(__name__)

DEFAULT_PORT = 8765
# Files the dashboard links to. Anything else in jobhunt/data (answers, browser profile) is never served.
_TYPES = {".pdf": "application/pdf", ".md": "text/plain; charset=utf-8", ".txt": "text/plain; charset=utf-8"}


class Move(BaseModel):
    id: str = Field(min_length=1, max_length=12)
    status: str = Field(min_length=1, max_length=20)
    note: str = Field("", max_length=300)


class TailorRequest(BaseModel):
    """A lead row from "New job matches", or a job you add: its link, and/or its pasted description."""

    row: int | None = Field(None, ge=2)
    url: str = Field("", max_length=2000)
    company: str = Field("", max_length=120)
    role: str = Field("", max_length=200)
    jd: str = Field("", max_length=60000)


@dataclass
class Task:
    """One background job the page shows: a search for more jobs, or tailoring one resume."""

    id: int
    kind: str                       # discover | tailor
    label: str
    state: str = "queued"           # queued | running | done | error
    message: str = ""
    app_id: str = ""

    def status(self) -> dict:
        return {"id": self.id, "kind": self.kind, "label": self.label, "state": self.state,
                "message": self.message, "app_id": self.app_id}


class DiscoverRequest(BaseModel):
    wider: bool = False  # also jobs up to STALE_JOB_DAYS old, and other Indian cities


class LinkMail(BaseModel):
    """An email from "Emails to check": which application it's about (or none, to dismiss)."""

    message_id: str = Field(min_length=1, max_length=500)
    app_id: str = Field("", max_length=12)
    remember: bool = True


class PilotSwitch(BaseModel):
    on: bool | None = None
    apply_on: bool | None = None


class MailSyncRequest(BaseModel):
    days: int = Field(0, ge=0, le=60)  # look back this many days, re-reading mail not yet in the Email Log


class AutofillRequest(BaseModel):
    ids: list[str] = Field(default_factory=list, max_length=60)
    all_ready: bool = False
    limit: int = Field(5, ge=0, le=60)      # 0: all of them
    fresh_only: bool = False                # only jobs posted in the last FRESH_JOB_DAYS
    submit: bool = False  # submit each form for you once every required question is answered


def create_app(settings: JobhuntSettings, *, runner=None, port: int = DEFAULT_PORT, checker=None,
               check_on_start: bool = False, finder=None, tailorer=None, mailer=None,
               autopilot_loop: bool = False) -> FastAPI:
    """`runner`, `checker`, `finder` and `tailorer` replace autofill.run, verify.verify_applications,
    discover.run_discover and tailor_job in tests."""
    app = FastAPI(title="jobhunt", docs_url=None, redoc_url=None, openapi_url=None)
    lock = threading.Lock()  # one reader/writer of tracker.xlsx at a time
    job: dict = {"session": None, "thread": None}
    runner = runner or autofill.run
    checker = checker or verify.verify_applications
    vjob = {"job": verify.VerifyJob(), "thread": None}
    mail = {"state": "idle", "message": "", "changes": 0, "added": 0, "thread": None}
    tasks: list[Task] = []
    work: queue.Queue = queue.Queue()  # tailoring runs one at a time, in the order you click
    worker: dict = {"thread": None}

    def finder_default(progress, wider=False):
        from jobhunt.discover import run_discover
        return run_discover(settings, lock=lock, progress=progress, wider=wider)

    finder = finder or finder_default
    tailorer = tailorer or (lambda req, task: tailor_job(settings, req, task, lock))
    files_root = (settings.data_dir / "applications").resolve()
    hosts = {f"127.0.0.1:{port}", f"localhost:{port}", "testserver"}

    @app.middleware("http")
    async def same_origin_only(request: Request, call_next):
        # A web page you visit can send requests to localhost. A Host check stops DNS-rebinding
        # reads; an Origin check stops other sites' forms and scripts from changing anything.
        if request.headers.get("host", "") not in hosts:
            return JSONResponse({"detail": "Unknown host"}, status_code=403)
        origin = request.headers.get("origin")
        if request.method != "GET" and origin and origin.split("://", 1)[-1] not in hosts:
            return JSONResponse({"detail": "Cross-site request refused"}, status_code=403)
        return await call_next(request)

    def data() -> dict:
        with lock:
            d = build_data(settings)
        d["mode"] = "server"
        return d

    @app.get("/", response_class=HTMLResponse)
    def index():
        return HTMLResponse(render(data()), headers={"Cache-Control": "no-store"})

    @app.get("/favicon.ico")
    def favicon():
        return Response(status_code=204)

    @app.get("/api/data")
    def api_data():
        return JSONResponse(data(), headers={"Cache-Control": "no-store"})

    @app.post("/api/status")
    def api_status(m: Move):
        with lock:
            t = Tracker(settings.tracker_path)
            try:
                changed = t.move(m.id, m.status, note=m.note)
            except KeyError as exc:
                raise HTTPException(404, str(exc).strip("'\"")) from exc
            if changed:
                try:
                    t.save()
                except RuntimeError as exc:  # tracker.xlsx is open in Excel (Windows locks it)
                    raise HTTPException(423, str(exc)) from exc
        if changed and m.status in PREP_STAGES:
            start_prep(m.id.upper())
        return {"ok": True, "changed": changed}

    @app.post("/api/sent/{app_id}")
    def api_sent(app_id: str):
        """You checked that an application marked "not confirmed" really went in."""
        with lock:
            t = Tracker(settings.tracker_path)
            if t.find(app_id) is None:
                raise HTTPException(404, f"No application {app_id}")
            t.append_note(app_id.upper(), f"[{date.today():%d %b}] you: confirmed it was sent")
            try:
                t.save()
            except RuntimeError as exc:
                raise HTTPException(423, str(exc)) from exc
        return {"ok": True}

    def start_check() -> verify.VerifyJob:
        if vjob["thread"] is not None and vjob["thread"].is_alive():
            return vjob["job"]
        job_ = verify.VerifyJob(state="running")

        def progress(n, total, company):
            job_.done, job_.total = n - 1, total

        def work():
            try:
                results = checker(settings, lock=lock, progress=progress)
                job_.done = job_.total = len(results)
                job_.closed = [r.id for r in results if r.withdrawn]
                job_.message = verify.summary(results, date.today(), settings.fresh_job_days, settings.stale_job_days)
                if job_.closed:
                    job_.message += f" Moved to Withdrawn: {', '.join(job_.closed)}."
                job_.state = "done"
            except Exception as exc:  # offline, or the tracker is open in Excel
                job_.state, job_.message = "error", str(exc).splitlines()[0] if str(exc) else type(exc).__name__
                log.warning("posting check failed: %s", exc)

        vjob.update(job=job_, thread=threading.Thread(target=work, daemon=True, name="verify"))
        vjob["thread"].start()
        return job_

    @app.get("/api/verify")
    def verify_status():
        return vjob["job"].status()

    @app.post("/api/verify")
    def verify_start():
        return start_check().status()

    # ---------- replies from companies (Gmail) ----------
    def mail_default(days: int = 0):
        from jobhunt.mailsync import run_sync

        def progress(done, total):
            mail["message"] = f"Reading job-related emails: {done} of {total}…"
        return run_sync(settings, lock=lock, progress=progress, look_back_days=days)

    mailer_fn = mailer or mail_default

    def start_mail(days: int = 0) -> dict:
        if mail["thread"] is not None and mail["thread"].is_alive():
            return mail_status()

        def work():
            mail.update(state="running", message=f"Reading your Gmail{f' (last {days} days)' if days else ''} for replies…")
            try:
                out = mailer_fn(days) if days else mailer_fn()
                rep_ = out["report"]
                for ch in rep_.changes:
                    if ch.new_status in PREP_STAGES:
                        start_prep(str(ch.app_id))
                mail.update(state="done", changes=len(rep_.changes), added=len(rep_.added),
                            message=(f"Checked job emails since {out['since']:%d %b}: {len(out['mails'])} new, "
                                     f"{len(rep_.changes)} matched your applications"
                                     + (f", {len(rep_.added)} new applications found in confirmation emails" if rep_.added else "")
                                     + "."))
            except Exception as exc:  # wrong App Password, IMAP off, offline: say which
                mail.update(state="error", message=str(exc).splitlines()[0] if str(exc) else type(exc).__name__)

        mail["thread"] = threading.Thread(target=work, daemon=True, name="mail")
        mail["thread"].start()
        return mail_status()

    def mail_status() -> dict:
        return {k: mail[k] for k in ("state", "message", "changes", "added")} | {"configured": all(settings.gmail_login)}

    @app.get("/api/mail-review")
    def mail_review():
        from jobhunt.mailsync import review_items
        return {"items": review_items(settings)}

    @app.post("/api/mail-review/link")
    def mail_review_link(req: LinkMail):
        from jobhunt.mailsync import link_review
        try:
            return link_review(settings, req.message_id, req.app_id, remember=req.remember, lock=lock)
        except KeyError as exc:
            raise HTTPException(404, str(exc).strip("'\"")) from exc
        except RuntimeError as exc:
            raise HTTPException(423, str(exc)) from exc

    @app.post("/api/mail-review/dismiss")
    def mail_review_dismiss(req: LinkMail):
        from jobhunt.mailsync import dismiss_review
        dismiss_review(settings, req.message_id)
        return {"ok": True}

    # ---------- interview prep sheets ----------
    def start_prep(app_id: str, force: bool = False) -> Task | None:
        from jobhunt.prep import make_prep, prep_path

        with lock:
            row = Tracker(settings.tracker_path).find(app_id)
        if row is None:
            return None
        if not force and prep_path(settings, row.values):
            return None  # already has one
        if any(t.kind == "prep" and t.label.startswith(f"{row['id']} ") and t.state in ("queued", "running") for t in tasks):
            return None
        task = new_task("prep", f"{row['id']} {row['company']}: interview prep sheet")

        def run():
            task.state, task.message = "running", ("Writing it with Claude…" if settings.anthropic_api_key
                                                   else "Building it from the question bank…")
            try:
                make_prep(settings, row["id"], lock=lock)
                task.state, task.message = "done", "Ready: open Prep sheet on its card."
            except Exception as exc:
                task.state, task.message = "error", str(exc).splitlines()[0] if str(exc) else type(exc).__name__
                log.warning("prep failed: %s", exc)

        threading.Thread(target=run, daemon=True, name="prep").start()
        return task

    @app.post("/api/prep/{app_id}")
    def prep_make(app_id: str):
        task = start_prep(app_id.upper(), force=True)
        if task is None:
            raise HTTPException(404, "No such application, or its prep sheet is already being written.")
        return task.status()

    @app.get("/prep/{app_id}", response_class=HTMLResponse)
    def prep_page(app_id: str):
        from jobhunt.prep import markdown_to_html, prep_path

        row = Tracker(settings.tracker_path).find(app_id)
        path = prep_path(settings, row.values) if row else None
        if path is None:
            raise HTTPException(404, "No prep sheet yet")
        return HTMLResponse(markdown_to_html(path.read_text(encoding="utf-8"), f"Prep: {row['company']}"),
                            headers={"Cache-Control": "no-store"})

    # ---------- follow-up drafts in Gmail ----------
    fup = {"state": "idle", "message": "", "thread": None}

    def start_followups():
        from jobhunt.followup import create_drafts

        if not all(settings.gmail_login):
            return False
        if fup["thread"] is not None and fup["thread"].is_alive():
            return None

        def run():
            fup.update(state="running", message="Writing follow-up drafts in Gmail…")
            try:
                done = create_drafts(settings, lock=lock)
                fup.update(state="done", message=(f"{len(done)} follow-up draft(s) are in your Gmail Drafts: "
                                                  + ", ".join(f"{d['id']} {d['company']}" for d in done) + ". Read and send them."
                                                  if done else "No follow-ups due."))
            except Exception as exc:
                fup.update(state="error", message=str(exc).splitlines()[0] if str(exc) else type(exc).__name__)

        fup["thread"] = threading.Thread(target=run, daemon=True, name="followups")
        fup["thread"].start()
        return None

    @app.get("/api/followups")
    def followups_status():
        from jobhunt.followup import due

        return {"state": fup["state"], "message": fup["message"], "due": len(due(settings)),
                "configured": all(settings.gmail_login)}

    @app.post("/api/followups")
    def followups_start():
        if start_followups() is False:
            raise HTTPException(400, "Add GMAIL_APP_PASSWORD to .env (and restart) to draft follow-ups in Gmail.")
        return followups_status()

    @app.get("/api/report.xlsx")
    def report_download():
        from jobhunt.report import build_report

        with lock:
            body = build_report(settings)
        name = f"job-search-report-{date.today().isoformat()}.xlsx"
        return Response(body, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        headers={"Content-Disposition": f'attachment; filename="{name}"', "Cache-Control": "no-store"})

    @app.get("/api/sync-mail")
    def sync_mail_status():
        return mail_status()

    @app.post("/api/sync-mail")
    def sync_mail_start(req: MailSyncRequest | None = None):
        if not all(settings.gmail_login):
            raise HTTPException(400, "Add GMAIL_APP_PASSWORD (a 16-letter Google App Password) and CANDIDATE_EMAIL to .env, "
                                     "then restart the dashboard.")
        return start_mail(req.days if req else 0)

    # ---------- autopilot ----------
    from jobhunt.autopilot import Autopilot

    def pilot_tailor(row: int) -> None:
        with lock:
            lead = Tracker(settings.tracker_path).lead(row)
        queue_tailor(TailorRequest(row=row), f"{lead['company']}: {lead['title']} (autopilot)")

    pilot = Autopilot(settings, start_mail=lambda: start_mail() if all(settings.gmail_login) else False,
                      start_check=start_check, start_discover=lambda: start_discover(label="Find more jobs (autopilot)"),
                      queue_tailor=pilot_tailor, start_followups=start_followups,
                      start_apply=lambda: start_auto_apply())  # defined further down; looked up when it runs

    @app.get("/api/autopilot")
    def autopilot_status():
        return pilot.status()

    @app.post("/api/autopilot")
    def autopilot_set(req: PilotSwitch):
        pilot.set_on(req.on, req.apply_on)
        if req.on or req.apply_on:
            threading.Thread(target=pilot.tick, daemon=True).start()
        return pilot.status()

    if autopilot_loop:
        threading.Thread(target=pilot.run_forever, daemon=True, name="autopilot").start()
    if check_on_start and not (autopilot_loop and pilot.state.get("on")):
        if _needs_check(settings):
            start_check()
        if all(settings.gmail_login):
            start_mail()

    # ---------- find more jobs / tailor a resume ----------
    def new_task(kind: str, label: str) -> Task:
        t = Task(id=len(tasks) + 1, kind=kind, label=label)
        tasks.append(t)
        del tasks[:-30]
        return t

    @app.post("/api/discover")
    def discover_start(req: DiscoverRequest | None = None):
        return start_discover(bool(req and req.wider)).status()

    def start_discover(wider: bool = False, label: str = "") -> Task:
        running = next((t for t in tasks if t.kind == "discover" and t.state in ("queued", "running")), None)
        if running:
            return running
        task = new_task("discover", label or ("Find more jobs (wider search)" if wider else "Find more jobs"))

        def run():
            from jobhunt.discover import SOURCE_LABELS

            task.state, task.message = "running", "Starting the search…"
            try:
                out = finder(lambda name, i, n: setattr(task, "message",
                                                         f"Searching {SOURCE_LABELS.get(name, name)} ({i + 1} of {n})…"),
                             wider=wider)
                task.message = (f"Checked {out['posts']} jobs: {len(out['rows'])} match your profile and locations, "
                                f"{out['added']} new below.")
                if pilot is not None:  # tailor the best new matches (within today's limit)
                    queued = pilot.after_discover(build_data(settings)["leads"])
                    if queued:
                        task.message += f" Autopilot is tailoring resumes for the best {len(queued)}."
                task.state = "done"
            except Exception as exc:
                task.state, task.message = "error", f"The search stopped: {str(exc).splitlines()[0] if str(exc) else type(exc).__name__}"
                log.exception("discover failed")

        threading.Thread(target=run, daemon=True, name="discover").start()
        return task

    def tailor_worker():
        while True:
            req, task = work.get()
            task.state, task.message = "running", "Reading the job description…"
            try:
                tailorer(req, task)
                task.state = "done"
            except Exception as exc:
                task.state = "error"
                task.message = str(exc).splitlines()[0] if str(exc) else type(exc).__name__
                log.warning("tailoring failed: %s", exc)
            finally:
                work.task_done()

    @app.post("/api/tailor")
    def tailor_start(req: TailorRequest):
        if req.row is None and not req.url.strip() and len(req.jd.strip()) < 200:
            raise HTTPException(400, "Paste the job's link, or its full description.")
        if req.row is not None:
            with lock:
                try:
                    lead = Tracker(settings.tracker_path).lead(req.row)
                except KeyError as exc:
                    raise HTTPException(404, "That match isn't on the Leads sheet any more.") from exc
            label = f"{lead['company']}: {lead['title']}"
        else:
            label = " ".join(x for x in (req.company, req.role) if x) or req.url.strip()[:80] or "Pasted job"
        return queue_tailor(req, label).status()

    def queue_tailor(req: TailorRequest, label: str) -> Task:
        task = new_task("tailor", label)
        work.put((req, task))
        if worker["thread"] is None or not worker["thread"].is_alive():
            worker["thread"] = threading.Thread(target=tailor_worker, daemon=True, name="tailor")
            worker["thread"].start()
        return task

    @app.get("/api/tasks")
    def tasks_status():
        return {"tasks": [t.status() for t in tasks]}

    @app.post("/api/leads/{row}/skip")
    def lead_skip(row: int):
        with lock:
            t = Tracker(settings.tracker_path)
            try:
                t.lead(row)
            except KeyError as exc:
                raise HTTPException(404, "No such match") from exc
            t.set_lead_decision(row, "Skip")
            try:
                t.save()
            except RuntimeError as exc:
                raise HTTPException(423, str(exc)) from exc
        return {"ok": True}

    @app.get("/leads/{row}/jd")
    def lead_jd(row: int):
        from jobhunt.discover import lead_description

        try:
            lead = Tracker(settings.tracker_path).lead(row)
        except KeyError as exc:
            raise HTTPException(404, "Not found") from exc
        text = lead_description(settings.data_dir / "leads", str(lead["key"]))
        if not text:
            raise HTTPException(404, "No saved description for this job")
        head = f"{lead['company']}: {lead['title']}\n{lead['location'] or ''}\n{lead['url'] or ''}\n\n"
        return Response(head + text, media_type="text/plain; charset=utf-8", headers={"Cache-Control": "no-store"})

    @app.get("/api/autofill")
    def autofill_status():
        s = job["session"]
        return s.status() if s else {"ids": [], "state": "idle", "message": "", "submitted": [], "filled": {}}

    def start_auto_apply():
        """Autopilot: submit fresh Ready jobs whose questions are all answered."""
        if job["thread"] is not None and job["thread"].is_alive():
            return False  # a run is going: try again on the next tick
        with lock:
            ids = autofill.ready_ids(settings, settings.auto_apply_per_run, fresh_only=True)
        if not ids:
            return None
        try:
            autofill_start(AutofillRequest(ids=ids, submit=True))
        except HTTPException:
            pass
        return None

    @app.post("/api/autofill")
    def autofill_start(req: AutofillRequest):
        if job["thread"] is not None and job["thread"].is_alive():
            raise HTTPException(409, "Autofill is already running. Finish those tabs or close the browser window first.")
        if req.all_ready:
            with lock:
                ids = autofill.ready_ids(settings, req.limit, req.fresh_only)
        else:
            ids = [i.strip().upper() for i in req.ids if i.strip()]
        jobs = autofill.plan(settings, ids)
        if not jobs:
            raise HTTPException(400, "Nothing to autofill: these jobs have no company apply link "
                                     "(LinkedIn and Naukri jobs are applied to by hand).")
        session = autofill.Session(ids=[j["id"] for j in jobs], auto=req.submit)
        session.message = "Checking these jobs are still open…"

        def submitted(app_id: str) -> None:
            try:
                autofill.mark_submitted(settings, app_id)
            except RuntimeError as exc:
                session.message = f"{app_id} was submitted but not saved: {exc}"

        def work() -> None:
            # A job can close between the daily check and now: ask its board once more first.
            try:
                results = checker(settings, session.ids, lock=lock)
                closed = [r.id for r in results if r.check.state == "Closed"]
            except Exception as exc:
                log.warning("pre-autofill check failed: %s", exc)
                closed = []
            if closed:
                session.ids = [i for i in session.ids if i not in closed]
            if not session.ids:
                session.state = "done"
                session.message = f"Not opened: {', '.join(closed)} closed on the company's job board (moved to Withdrawn)."
                return
            runner(settings, session.ids, session, on_submitted=submitted, lock=lock, auto=req.submit)
            if closed:
                session.message += f" Skipped {', '.join(closed)}: the job closed."

        thread = threading.Thread(target=work, daemon=True, name="autofill")
        job.update(session=session, thread=thread)
        thread.start()
        return session.status()

    @app.get("/applications/{path:path}")
    def application_file(path: str):
        target = (files_root / path).resolve()
        if not target.is_relative_to(files_root) or not target.is_file() or target.suffix.lower() not in _TYPES:
            raise HTTPException(404, "Not found")
        return FileResponse(target, media_type=_TYPES[target.suffix.lower()], filename=target.name,
                            content_disposition_type="inline", headers={"Cache-Control": "no-store"})

    return app


def tailor_job(settings: JobhuntSettings, req: TailorRequest, task: Task, lock: threading.Lock) -> None:
    """Get the JD (saved with the lead, fetched from the link, or pasted), tailor a resume to it and
    add it to Ready to apply. Claude does the tailoring when ANTHROPIC_API_KEY is set; otherwise it's
    keyword-based."""
    from jobhunt.apply import prepare_application
    from jobhunt.discover import lead_description
    from jobhunt.fetch_jd import fetch_job
    from jobhunt.locations import classify

    job = {"company": req.company.strip(), "role": req.role.strip(), "location": "", "jd": req.jd.strip(),
           "posted": None, "url": req.url.strip(), "source": "Company site"}
    if req.row is not None:
        with lock:
            lead = Tracker(settings.tracker_path).lead(req.row)
        job.update(company=lead["company"], role=lead["title"], location=lead["location"] or "", url=lead["url"] or "",
                   jd=lead_description(settings.data_dir / "leads", str(lead["key"])), source=str(lead["source"] or "").title(),
                   posted=lead["posted"].date() if hasattr(lead["posted"], "date") else lead["posted"])
        if not job["jd"]:
            got = fetch_job(job["url"], str(lead["key"] or ""))
            job["jd"] = got["jd"]
    elif job["url"] and len(job["jd"]) < 200:
        got = fetch_job(job["url"])
        job.update(jd=got["jd"], posted=got["posted"], location=got["location"],
                   company=job["company"] or got["company"], role=job["role"] or got["role"])
    if not job["company"] or not job["role"]:
        raise ValueError("Add the company name and the job title, then try again.")
    where = classify(job["location"], job["jd"], settings.preferred_cities, settings.remote_abroad) if job["location"] else None
    task.label = f"{job['company']}: {job['role']}"
    task.message = ("Tailoring your resume to the JD with Claude…" if settings.anthropic_api_key
                    else "Tailoring your resume to the JD (keyword matching; add ANTHROPIC_API_KEY for Claude)…")
    out = prepare_application(settings, jd=job["jd"], company=job["company"], role=job["role"], url=job["url"],
                              location=job["location"], source=job["source"], offline=not settings.anthropic_api_key,
                              lock=lock)
    with lock:
        t = Tracker(settings.tracker_path)
        values = {"posting": "Open", "checked": date.today()}
        if job["posted"]:
            values["posted"] = job["posted"]
        t.update(out["id"], **values)
        if req.row is not None:
            t.set_lead_decision(req.row, "Apply")
        t.save()
    fit = out["result"].tailoring.fit
    task.app_id = out["id"]
    task.message = (f"{out['id']} is in Ready to apply: fit {fit.score}/100, JD keyword match "
                    f"{out['result'].keyword_coverage['coverage_pct']}%"
                    + (f", {where.label}" if where and where.ok else "") + ".")


def _needs_check(settings: JobhuntSettings) -> bool:
    """True when a Ready job hasn't been checked today."""
    try:
        today = date.today()
        for a in Tracker(settings.tracker_path).applications():
            if a["status"] in verify.READY:
                checked = a["checked"].date() if hasattr(a["checked"], "date") else a["checked"]
                if checked != today:
                    return True
    except Exception as exc:
        log.warning("couldn't read the tracker: %s", exc)
    return False


def _free_port(start: int) -> int:
    for port in range(start, start + 20):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("127.0.0.1", port))
                return port
            except OSError:
                continue
    raise RuntimeError(f"no free port between {start} and {start + 19}")


def serve(settings: JobhuntSettings, port: int = DEFAULT_PORT, open_browser: bool = True) -> None:
    import webbrowser

    import uvicorn

    if not settings.tracker_path.exists():
        print(f"No tracker at {settings.tracker_path} yet: starting with an empty one. "
              "If your data is in a zip, unzip it into jobhunt/data/ and restart.")
    port = _free_port(port)
    url = f"http://127.0.0.1:{port}/"
    print(f"Dashboard: {url}\nKeep this window open while you use it. Ctrl+C stops it.")
    if open_browser:
        threading.Timer(1.0, webbrowser.open, args=(url,)).start()
    uvicorn.run(create_app(settings, port=port, check_on_start=True, autopilot_loop=True), host="127.0.0.1", port=port,
                log_level="warning")
