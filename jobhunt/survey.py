"""Look closely at one application form: `python -m jobhunt survey A063` (or double-click survey-form.bat).

It opens the job's form in the same browser window autofill uses, fills what it can, and never clicks
Submit or Next. It writes what it saw to the application's folder:

  form_report.md    every question on the form: its label, type, whether it's required, whether it
                    was filled and from where (answers.yaml, questions.yaml, your skills), the
                    choices of each dropdown; the buttons and what auto-apply would click; frames,
                    CAPTCHAs and sign-in boxes; and what stopped it. Short enough to paste into a
                    chat. What you typed into text boxes is shown only as its length, so the report
                    holds no contact details.
  form_report.json  the same, for a program to read
  form-1.png        a screenshot of each page

Click Next (or the board's Apply button) yourself to see the following pages: each new page is filled
and added to the report. Close the window when you're done. If you submit, the job is marked Applied.
"""

from __future__ import annotations

import json
import logging
import re
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse

from jobhunt.settings import JobhuntSettings

log = logging.getLogger(__name__)

# What each field shows now. Text you typed is reported as its length only.
_VALUES_JS = """() => Object.fromEntries([...document.querySelectorAll('[data-jh-idx]')].map(e => {
  const t = (e.type || '').toLowerCase();
  let v = '';
  if (e.tagName === 'SELECT') v = e.selectedIndex > 0 && e.selectedOptions[0] ? e.selectedOptions[0].text.trim() : '';
  else if (t === 'radio' || t === 'checkbox') v = e.checked ? 'checked' : '';
  else if (t === 'file') v = e.files && e.files.length ? '(file attached)' : '';
  else {
    const box = e.closest('[class*="control"], [class*="value-container"], [class*="ValueContainer"]');
    const shown = box && box.querySelector('[class*="single-value"], [class*="multi-value"], [class*="singleValue"]');
    const typed = (e.value || '').trim();
    v = shown && shown.innerText.trim() ? shown.innerText.trim() : (typed ? '(' + typed.length + ' characters)' : '');
  }
  return [e.dataset.jhIdx, v.slice(0, 80)];
}))"""

_FRAME_JS = """() => ({ fields: document.querySelectorAll('input:not([type=hidden]), select, textarea').length,
                     title: (document.title || '').slice(0, 80) })"""

_HEAD_JS = """() => ({ title: (document.title || '').slice(0, 120),
                    heading: ((document.querySelector('h1') || {}).innerText || '').replace(/\\s+/g, ' ').trim().slice(0, 120) })"""


def _where(url: str) -> str:
    u = urlparse(url or "")
    return f"{u.netloc}{u.path}" if u.netloc else (url or "")[:60]


def source_of(label: str, answers: dict, bank, company: str, role: str, ftype: str = "") -> str:
    """Where autofill's answer to a question comes from (the same order fill_page uses)."""
    from jobhunt.autofill import answer_for, skill_answer

    if ftype == "file":
        return "tailored resume" if re.search(r"resume|cv", label, re.I) and not re.search(r"cover", label, re.I) else "none"
    key, value = answer_for(label, answers)
    if value:
        return f"answers.yaml: {key}"
    if bank is not None and bank.answer(label, company, role):
        return "questions.yaml"
    if key is None and skill_answer(label, answers.get("_skills")):
        return "your skills (yes/no)"
    if key:
        return f"answers.yaml: {key} (empty there)"
    return "none"


def scan(page, answers: dict, bank, company: str, role: str) -> dict:
    """Everything about the page autofill and auto-apply care about."""
    from jobhunt.applylink import is_relay
    from jobhunt.autoapply import _PAGE_JS, NEXT_TEXT, NOT_OURS, SUBMIT_TEXT
    from jobhunt.autofill import _FIELDS_JS, missing_required

    fields = page.evaluate(_FIELDS_JS)
    values = page.evaluate(_VALUES_JS)
    info = page.evaluate(_PAGE_JS)
    head = page.evaluate(_HEAD_JS)
    rows, groups = [], {}
    for f in fields:
        if f["ghost"] or not f["visible"] or f["type"] in ("hidden", "submit", "button", "search"):
            continue
        if f["type"] in ("radio", "checkbox"):
            ask = f["question"] or f["label"]
            key = (f["type"], f["name"] or ask or f["i"])
            g = groups.get(key)
            if g is None:
                g = groups[key] = {"label": ask, "type": f["type"], "required": f["required"], "options": [],
                                   "value": "", "filled_by_jobhunt": False,
                                   "source": source_of(ask, answers, bank, company, role)}
                rows.append(g)
            g["options"].append(f["label"])
            g["required"] = g["required"] or f["required"]
            if f["checked"]:
                g["value"] = ", ".join(x for x in (g["value"], f["label"]) if x)
            g["filled_by_jobhunt"] = g["filled_by_jobhunt"] or f["touched"]
            continue
        kind = "dropdown" if f["tag"] == "select" or f["combobox"] else ("file" if f["type"] == "file" else
                                                                         "long text" if f["tag"] == "textarea" else
                                                                         f["type"] or "text")
        label = f["label"] or f["name"] or f["id"]
        rows.append({"label": label, "type": kind, "required": f["required"], "options": f["options"][:25],
                     "value": values.get(f["i"], ""), "filled_by_jobhunt": f["touched"],
                     "source": source_of(f"{label} {f['name']} {f['id']}" if f["type"] == "file" else label,
                                         answers, bank, company, role, f["type"])})
    for r in rows:
        if r["type"] == "checkbox" and len(r["options"]) == 1 and r["options"][0] == r["label"]:
            r["options"] = []  # a single tick box: its label is the question
    frames = []
    for fr in page.frames[1:]:
        try:
            got = fr.evaluate(_FRAME_JS)
        except Exception:
            continue
        if got["fields"]:
            frames.append({"url": _where(fr.url), "fields": got["fields"], "title": got["title"]})
    buttons = []
    for b in info["buttons"]:
        if not b["text"]:
            continue
        role_ = ("ignored (sign-in, upload, share…)" if NOT_OURS.search(b["text"]) else
                 "Submit" if SUBMIT_TEXT.match(b["text"]) else "Next" if NEXT_TEXT.match(b["text"]) else "")
        buttons.append({"text": b["text"], "role": role_})
    missing = missing_required(page)
    report = {"url": _where(page.url), "title": head["title"], "heading": head["heading"], "fields": rows,
              "missing_required": missing, "buttons": buttons[:40], "frames": frames, "captcha": info["captcha"],
              "sign_in": info["password"], "code_box": info["code"], "errors": info["errors"]}
    report["auto_apply_would"] = _verdict(report, is_relay(page.url))
    return report


def _verdict(r: dict, relay: bool) -> str:
    """What auto-apply would do on this page, in the order autoapply.step decides it."""
    if r["captcha"]:
        return "stop: a CAPTCHA is showing (you solve it)"
    if r["code_box"]:
        return "read the security code from your Gmail and type it"
    if r["sign_in"]:
        return "stop: the site wants you to sign in or create an account (once, in this window)"
    if r["missing_required"]:
        return f"stop: {len(r['missing_required'])} required question(s) have no answer"
    submit = next((b for b in r["buttons"] if b["role"] == "Submit"), None)
    nxt = next((b for b in r["buttons"] if b["role"] == "Next"), None)
    if submit:
        return f"click \"{submit['text']}\" (Submit)"
    if nxt:
        return f"click \"{nxt['text']}\" (next page)"
    if relay:
        return "stop: this is a job board's listing, not the company's form"
    if r["frames"]:
        f = max(r["frames"], key=lambda f: f["fields"])
        return (f"stop: the form is inside a frame from {f['url'].split('/')[0]} ({f['fields']} fields), which autofill "
                "doesn't reach into yet")
    if not r["fields"]:
        return "stop: no form on this page, and no Submit, Next or Apply button it recognises"
    return "stop: no Submit or Next button it recognises (see Buttons)"


def to_markdown(job: dict, pages: list[dict], outcome: str) -> str:
    out = [f"# Form survey: {job['id']} {job['company']}: {job.get('role', '')}".rstrip(": "),
           f"Opened {_where(job['url'])} on {datetime.now():%d %b %Y %H:%M}. Outcome: {outcome}", ""]
    for n, p in enumerate(pages, 1):
        filled = sum(1 for f in p["fields"] if f["value"])
        out += [f"## Page {n}: {p['heading'] or p['title'] or p['url']}",
                f"URL: {p['url']}  ",
                f"Fields: {len(p['fields'])}, answered {filled}, required still empty {len(p['missing_required'])}  ",
                f"Auto-apply would: {p['auto_apply_would']}", ""]
        flags = [x for x, on in (("CAPTCHA showing", p["captcha"]), ("sign-in box", p["sign_in"]),
                                 ("security-code box", p["code_box"])) if on]
        if flags:
            out += ["Also on the page: " + ", ".join(flags), ""]
        if p["fields"]:
            out += ["| # | Question | Type | Req | Now | Answer from |", "|---|---|---|---|---|---|"]
            for i, f in enumerate(p["fields"], 1):
                q = f["label"].replace("|", "/")[:120] or "(no label)"
                if f["options"]:
                    q += " <br>choices: " + "; ".join(o.replace("|", "/")[:40] for o in f["options"][:12]) + \
                         (" …" if len(f["options"]) > 12 else "")
                src = f["source"]
                if src == "none" and f["required"] and not f["value"]:
                    src = "none yet: answer it in questions.yaml"
                out.append(f"| {i} | {q} | {f['type']} | {'yes' if f['required'] else ''} | "
                           f"{(f['value'] or '—').replace('|', '/')} | {src} |")
            out.append("")
        if p["missing_required"]:
            out += ["Required and still empty: " + "; ".join(p["missing_required"]), ""]
        if p["errors"]:
            out += ["Errors shown: " + "; ".join(p["errors"]), ""]
        if p["buttons"]:
            out += ["Buttons: " + "; ".join(f"\"{b['text']}\"" + (f" ({b['role']})" if b["role"] else "")
                                            for b in p["buttons"][:20]), ""]
        if p["frames"]:
            out += ["Frames with fields: " + "; ".join(f"{f['url']} ({f['fields']} fields)" for f in p["frames"]), ""]
    return "\n".join(out).rstrip() + "\n"


def survey(settings: JobhuntSettings, app_id: str, *, headless: bool = False, minutes: int = 20,
           on_submitted=None, poll_s: float = 2.0) -> dict:
    """Open one application's form, fill it without submitting, and write form_report.md next to its resume.
    Returns {"report": path, "pages": n, "outcome": text}. Headless: one look at the first page, then stop."""
    from playwright.sync_api import sync_playwright

    from jobhunt.autofill import (ACTION_MS, _closed, adoptable, apply_url, fill_page, is_confirmation,
                                  job_answers, load_answers, plan)
    from jobhunt.questions import QuestionBank

    jobs = plan(settings, [app_id.upper()])
    if not jobs:
        raise ValueError(f"{app_id}: no such application, or it has no company apply link (LinkedIn and Naukri "
                         "jobs are applied to by hand)")
    job = jobs[0]
    folder = job["resume"].parent if job["resume"] else settings.data_dir / "surveys" / job["id"]
    folder.mkdir(parents=True, exist_ok=True)
    ans = job_answers(load_answers(settings), job)
    bank = QuestionBank(settings.data_dir / "questions.yaml")
    pages: list[dict] = []
    outcome = "looking…"

    def save() -> Path:
        md = folder / "form_report.md"
        md.write_text(to_markdown(job, pages, outcome), encoding="utf-8")
        (folder / "form_report.json").write_text(json.dumps({"id": job["id"], "company": job["company"],
                                                             "url": _where(job["url"]), "outcome": outcome,
                                                             "pages": pages}, indent=1), encoding="utf-8")
        return md

    with sync_playwright() as p:
        kwargs = {"executable_path": settings.chromium_path} if settings.chromium_path else {}
        ctx = p.chromium.launch_persistent_context(str(settings.data_dir / "browser-profile"), headless=headless,
                                                   viewport=None if not headless else {"width": 1280, "height": 900},
                                                   **kwargs)
        closed = {"yes": False}
        ctx.on("close", lambda *_: closed.update(yes=True))
        page = ctx.new_page()
        page.set_default_timeout(ACTION_MS)
        watched = [page]
        ctx.on("page", lambda new: watched.append(new))  # the board's Apply button, or "Apply now", opens a tab
        for blank in [pg for pg in ctx.pages if pg is not page and pg.url in ("about:blank", "")]:
            blank.close()
        try:
            page.goto(job["url"], wait_until="domcontentloaded", timeout=45000)
        except Exception as exc:
            if _closed(exc):
                raise
            log.warning("couldn't open %s: %s", job["url"], exc)
        done: set = set()
        moved: set = set()  # tabs already sent from a job page to its form
        last = None
        deadline = time.time() + minutes * 60
        try:
            while time.time() < deadline and not closed["yes"]:
                live = [pg for pg in watched if not pg.is_closed() and (pg is page or adoptable(pg.url))]
                if not live:
                    break
                pg = live[-1]
                try:
                    pg.wait_for_load_state("domcontentloaded", timeout=15000)
                    if pg is not page and pg not in moved:
                        moved.add(pg)
                        form = apply_url(pg.url, resolve_gh=True)
                        if form != pg.url:
                            pg.goto(form, wait_until="domcontentloaded", timeout=45000)
                    for _ in range(2):  # forms add questions as earlier answers come in
                        fill_page(pg, ans, job["resume"], done, bank=bank, company=job["company"],
                                  role=job.get("role", ""))
                        pg.wait_for_timeout(1500)
                    rep = scan(pg, ans, bank, job["company"], job.get("role", ""))
                except Exception as exc:
                    if _closed(exc):
                        break
                    log.debug("survey pass: %s", exc)  # the page navigated mid-scan: look again
                    time.sleep(poll_s)
                    continue
                shape = (rep["url"], tuple(f["label"] for f in rep["fields"]))
                if shape != last:  # a new page of the form
                    pages.append(rep)
                    last = shape
                    try:
                        pg.screenshot(path=str(folder / f"form-{len(pages)}.png"), full_page=True)
                    except Exception as exc:
                        log.debug("screenshot: %s", exc)
                elif rep != pages[-1]:
                    pages[-1] = rep  # you answered something since: keep the latest view
                if is_confirmation(pg):
                    outcome = "you submitted it (the confirmation page showed)"
                    save()
                    if on_submitted:
                        on_submitted(job["id"])
                    break
                outcome = _outcome(pages, headless)
                save()
                bank.save()
                if headless:
                    break
                time.sleep(poll_s)
        except Exception as exc:
            if not _closed(exc):
                raise
        finally:
            bank.save()
            if not closed["yes"]:
                ctx.close()
    if not outcome.startswith("you submitted"):
        outcome = _outcome(pages, headless)
    path = save()
    return {"report": path, "pages": len(pages), "outcome": outcome}


def _outcome(pages: list[dict], headless: bool) -> str:
    from jobhunt.applylink import is_relay

    if not pages:
        return "the page didn't load"
    if all(is_relay("https://" + p["url"]) for p in pages):
        return "only the job board's listing was seen: click its Apply button to reach the company's form"
    return "looked at the first page" if headless else f"not submitted; {len(pages)} page(s) seen"
