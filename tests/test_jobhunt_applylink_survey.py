"""Company links for job-board matches, tabs a job page opens, and the one-form survey."""

import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import quote

import httpx
import pytest

from jobhunt import applylink, autoapply, autofill
from jobhunt.settings import JobhuntSettings

pytestmark = pytest.mark.filterwarnings("ignore::UserWarning")


def _chromium() -> str:
    path = os.environ.get("CHROMIUM_PATH", "/opt/pw-browsers/chromium")
    return path if os.path.exists(path) else ""


@pytest.fixture
def page():
    sync_api = pytest.importorskip("playwright.sync_api")
    try:
        p = sync_api.sync_playwright().start()
        browser = p.chromium.launch(**({"executable_path": _chromium()} if _chromium() else {}))
    except Exception as exc:
        pytest.skip(str(exc))
    pg = browser.new_page()
    pg.set_default_timeout(3000)
    yield pg
    browser.close()
    p.stop()


def test_relay_hosts_and_slug_guesses():
    assert applylink.is_relay("https://remotive.com/remote-jobs/software-dev/backend-123")
    assert applylink.is_relay("https://www.weworkremotely.com/remote-jobs/acme-backend")
    assert not applylink.is_relay("https://job-boards.greenhouse.io/acme/jobs/1")
    assert not applylink.is_relay("https://notremotive.com/x")
    assert applylink.slugs("Acme Labs, Inc.") == ["acme", "acmelabsinc"]
    assert applylink.slugs("Blue Yonder") == ["blueyonder", "blue-yonder"]
    assert applylink.slugs("Fluence International, Inc.") == ["fluenceinternational", "fluence-international",
                                                             "fluenceinternationalinc"]
    assert applylink.slugs("") == []


def _boards(calls: list):
    def handler(req: httpx.Request) -> httpx.Response:
        calls.append(str(req.url))
        if req.url.host == "boards-api.greenhouse.io" and req.url.path == "/v1/boards/acme/jobs":
            return httpx.Response(200, json={"jobs": [{"id": 10, "title": "Backend Engineer II", "location": {"name": "Berlin"}},
                                                      {"id": 11, "title": "Backend Engineer II",
                                                       "location": {"name": "Remote - India"}},
                                                      {"id": 12, "title": "Staff Data Scientist"}]})
        if req.url.host == "api.ashbyhq.com" and req.url.path.endswith("/globex"):
            return httpx.Response(200, json={"jobs": [{"title": "Software Engineer, Platform",
                                                       "jobUrl": "https://jobs.ashbyhq.com/globex/abc"}]})
        return httpx.Response(404, json={})
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_job_board_matches_get_the_company_s_own_posting():
    calls: list = []
    rows = [{"company": "Acme Labs, Inc.", "title": "Backend Engineer II", "url": "https://remotive.com/remote-jobs/1",
             "location": "India"},
            {"company": "Acme Labs, Inc.", "title": "Backend Engineer - II", "url": "https://jobicy.com/jobs/2",
             "location": "Remote, India"},
            {"company": "Acme Labs, Inc.", "title": "Frontend Engineer", "url": "https://remotive.com/remote-jobs/3"},
            {"company": "Globex", "title": "Software Engineer (Platform)", "url": "https://remoteok.com/remote-jobs/4"},
            {"company": "Initech", "title": "Backend Engineer", "url": "https://job-boards.greenhouse.io/initech/jobs/5"}]
    assert applylink.direct_links(rows, _boards(calls)) == 3
    assert rows[0]["url"] == rows[1]["url"] == "https://job-boards.greenhouse.io/acme/jobs/11"
    assert rows[2]["url"] == "https://remotive.com/remote-jobs/3"       # no such job on their board: left alone
    assert rows[3]["url"] == "https://jobs.ashbyhq.com/globex/abc"
    assert rows[4]["url"].endswith("/initech/jobs/5")                   # already the company's own: not looked up
    assert sum("/boards/acme/jobs" in c for c in calls) == 1             # each board downloaded once
    assert not any("initech" in c for c in calls)


def test_auto_apply_leaves_out_job_board_links(monkeypatch):
    apps = [{"id": "A1", "status": "Tailored", "flag": 0, "fresh": "fresh", "posting": "Open", "rank": 1, "fit": 80,
             "url": "https://remotive.com/remote-jobs/software-dev/x-1"},
            {"id": "A2", "status": "Tailored", "flag": 0, "fresh": "fresh", "posting": "Open", "rank": 2, "fit": 80,
             "url": "https://job-boards.greenhouse.io/acme/jobs/1"}]
    monkeypatch.setattr("jobhunt.dashboard.build_data", lambda s: {"apps": apps})
    assert autofill.ready_ids(JobhuntSettings(_env_file=None), 0) == ["A2"]


def test_which_new_tabs_get_filled():
    assert autofill.adoptable("https://jobs.lever.co/acme/123/apply")
    assert autofill.adoptable("https://careers.acme.com/apply?gh_jid=5")
    assert not autofill.adoptable("https://accounts.google.com/o/oauth2/auth?x=1")
    assert not autofill.adoptable("https://www.linkedin.com/jobs/view/1")
    assert not autofill.adoptable("https://remotive.com/job-copilot")
    assert not autofill.adoptable("https://acme.com/benefits.pdf")
    assert not autofill.adoptable("about:blank")


def test_a_job_board_page_says_so_instead_of_missing_submit(page):
    page.route("https://remotive.com/**", lambda r: r.fulfill(body="<h1>Backend Engineer</h1><p>Sign up to apply</p>",
                                                              content_type="text/html"))
    page.goto("https://remotive.com/remote-jobs/software-dev/backend-1")
    tab = autoapply.step(page, autoapply.TabState(), settings=JobhuntSettings(_env_file=None), missing=[],
                         is_done=False, auto=True)
    assert tab.state == "needs_you" and "job board" in tab.note
    page.goto("about:blank")
    page.set_content("<h1>Backend Engineer</h1>")
    tab = autoapply.step(page, autoapply.TabState(), settings=JobhuntSettings(_env_file=None), missing=[],
                         is_done=False, auto=True)
    assert "Couldn't find the Submit button" in tab.note


class _Site(BaseHTTPRequestHandler):
    pages: dict = {}

    def do_GET(self):  # noqa: N802
        body = self.pages.get(self.path.split("?")[0], "<h1>Not found</h1>").encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


@pytest.fixture
def site():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Site)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}", _Site.pages
    srv.shutdown()


def test_a_form_that_opens_in_a_new_tab_is_filled_and_submitted(tmp_path, monkeypatch, site):
    if not _chromium():
        pytest.skip("no Chromium")
    base, pages = site
    pages["/job"] = "<h1>Backend Engineer</h1><button onclick=\"window.open('/form')\">Apply now</button>"
    pages["/form"] = ("<form onsubmit=\"event.preventDefault(); document.body.innerHTML='<h1>Thank you for applying!</h1>'\">"
                      '<label for="fn">First Name *</label><input id="fn" required>'
                      "<button type=\"submit\">Submit application</button></form>")
    jobs = [{"id": "A001", "company": "Acme", "role": "SDE", "url": base + "/job", "resume": None, "note": "",
             "source": ""}]
    monkeypatch.setattr(autofill, "plan", lambda s, ids: jobs)
    monkeypatch.setattr(autofill, "adoptable", lambda url: url.startswith(base))  # the test site is plain http
    s = JobhuntSettings(_env_file=None, jobhunt_data_dir=str(tmp_path), chromium_path=_chromium())
    (tmp_path / "answers.yaml").write_text("first_name: Vidit\n", encoding="utf-8")
    session = autofill.run(s, ["A001"], headless=True, auto=True, poll_s=0.2, stall_s=5, minutes=0.3)
    assert session.submitted == ["A001"]
    assert session.jobs["A001"]["state"] == "submitted"


SURVEY_FORM = """<!doctype html><html><head><title>Apply: Backend Engineer</title></head><body>
<h1>Backend Engineer at Acme</h1>
<form onsubmit="event.preventDefault(); document.body.innerHTML='<h1>Thank you for applying!</h1>'">
<label for="fn">First Name *</label><input id="fn" required>
<label for="em">Email *</label><input id="em" type="email" required>
<label for="np">Notice period *</label><select id="np" required><option></option><option>Immediate</option>
  <option>30 days</option><option>60 days</option></select>
<fieldset><legend>Are you willing to relocate? *</legend>
  <label><input type="radio" name="reloc" value="y" required> Yes</label><label><input type="radio" name="reloc"> No</label></fieldset>
<label for="iam">Describe your experience with OIDC and OAuth 2.0 *</label><textarea id="iam" required></textarea>
<label for="cv">Resume/CV *</label><input id="cv" type="file" required>
<button type="submit">Submit application</button>
</form></body></html>"""


def test_survey_reports_every_question_and_never_submits(tmp_path, monkeypatch):
    if not _chromium():
        pytest.skip("no Chromium")
    from jobhunt import survey

    folder = tmp_path / "applications" / "A063"
    folder.mkdir(parents=True)
    resume = folder / "resume.pdf"
    resume.write_bytes(b"%PDF-1.4\n%%EOF\n")
    job = {"id": "A063", "company": "Acme", "role": "Backend Engineer", "url": "data:text/html," + quote(SURVEY_FORM),
           "resume": resume, "note": "", "source": ""}
    monkeypatch.setattr(autofill, "plan", lambda s, ids: [job])
    (tmp_path / "answers.yaml").write_text("first_name: Vidit\nemail: someone@example.com\nnotice_period_days: '30'\n"
                                           "willing_to_relocate: 'Yes'\n", encoding="utf-8")
    s = JobhuntSettings(_env_file=None, jobhunt_data_dir=str(tmp_path), chromium_path=_chromium())
    got = survey.survey(s, "a063", headless=True)
    md = (folder / "form_report.md").read_text(encoding="utf-8")
    data = json.loads((folder / "form_report.json").read_text(encoding="utf-8"))
    assert got["pages"] == 1 and (folder / "form-1.png").exists()
    fields = {f["label"]: f for f in data["pages"][0]["fields"]}
    assert fields["First Name"]["source"] == "answers.yaml: first_name" and fields["First Name"]["value"] == "(5 characters)"
    assert fields["Notice period"]["value"] == "30 days" and fields["Notice period"]["type"] == "dropdown"
    assert fields["Are you willing to relocate?"]["value"] == "Yes"
    assert fields["Resume/CV"]["value"] == "(file attached)"
    assert fields["Describe your experience with OIDC and OAuth 2.0"]["source"] == "none"
    assert data["pages"][0]["missing_required"] == ["Describe your experience with OIDC and OAuth 2.0"]
    assert "stop: 1 required question(s) have no answer" in md
    assert '"Submit application" (Submit)' in md
    assert "someone@example.com" not in md and "Vidit" not in md        # safe to paste into a chat
    assert "Thank you" not in md and data["outcome"] == "looked at the first page"
    assert "Describe your experience with OIDC" in (tmp_path / "questions.yaml").read_text(encoding="utf-8")


def test_survey_spots_a_form_inside_a_frame(tmp_path, monkeypatch):
    if not _chromium():
        pytest.skip("no Chromium")
    from jobhunt import survey

    inner = '<label for="a">Full name</label><input id="a"><label for="b">Phone</label><input id="b"><button>Apply</button>'
    outer = f"<h1>Careers</h1><iframe srcdoc='{inner}' width=600 height=400></iframe>"
    job = {"id": "A070", "company": "Acme", "role": "SDE", "url": "data:text/html," + quote(outer), "resume": None,
           "note": "", "source": ""}
    monkeypatch.setattr(autofill, "plan", lambda s, ids: [job])
    s = JobhuntSettings(_env_file=None, jobhunt_data_dir=str(tmp_path), chromium_path=_chromium())
    got = survey.survey(s, "A070", headless=True)
    md = got["report"].read_text(encoding="utf-8")
    assert got["report"].parent == tmp_path / "surveys" / "A070"
    assert "the form is inside a frame" in md and "(2 fields)" in md
