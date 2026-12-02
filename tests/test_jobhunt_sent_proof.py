"""Nothing counts as submitted without evidence: thank-you checks, confirmation emails, proof badges."""

import os
from datetime import date, datetime, timezone

import pytest

from jobhunt import autofill
from jobhunt.dashboard import build_data, submission_proof
from jobhunt.mailsync import MailItem, application_from_email, classify, process
from jobhunt.settings import JobhuntSettings
from jobhunt.tracker import Tracker, create_workbook

pytestmark = pytest.mark.filterwarnings("ignore::UserWarning")
NOW = datetime(2026, 12, 1, 10, tzinfo=timezone.utc)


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


@pytest.mark.parametrize("html,sent", [
    ("<h1>Thank you for applying!</h1><p>We'll be in touch.</p>", True),
    ("<h2>Application submitted</h2><p>We have received your application.</p>", True),
    # a job page or a form that is still there: not sent
    ("<p>Thank you for your interest in Acme.</p><label for=n>Name</label><input id=n>"
     "<label for=e>Email</label><input id=e><label for=p>Phone</label><input id=p><button>Submit application</button>", False),
    ("<p>Thanks for applying! Before you submit, review your answers.</p><button>Submit application</button>", False),
    ("<p>Your application is incomplete. Please answer the required questions.</p>", False),
    ("<p>Thank you for applying. Your application has not yet been submitted.</p>", False),
    ("<p>Thank you for your interest in Acme. We'll keep your details on file.</p>", False),
])
def test_thank_you_page_check(page, html, sent):
    page.set_content(html)
    assert autofill.is_confirmation(page) is sent


def mail(sender, subject, body):
    return MailItem("<m@x>", NOW, sender, subject, body)


@pytest.mark.parametrize("m,signal,adds", [
    (mail("Siemens P&O Talent Acquisition <talentacquisition@siemens.com>", "Application draft reminder",
          "Hi, You started an application for Full Stack Developer, but it has not yet been submitted. "
          "Thank you for your interest in Siemens."), "Not sent", False),
    (mail("Naukri <info@naukri.com>", "Complete your application to Cyfuture",
          "Thank you for your interest in Cyfuture. You have not completed your application."), "Not sent", False),
    (mail("LinkedIn <jobs-listings@linkedin.com>", "Jobs similar to Backend Engineer at Acme",
          "Thank you for your interest in Acme. Easy apply to Acme."), None, False),
    (mail("Acme Talent <talent@acme.com>", "Life at Acme", "Thank you for your interest in Acme! Here's what's new."),
     "Interest", False),
    (mail("Naukri <naukri@naukri.com>", "Your application was sent to Data Eminence",
          "Your application was sent to Data Eminence."), "Acknowledged", True),
    (mail("Acme <no-reply@greenhouse.io>", "Thank you for applying to Acme",
          "We have received your application for Backend Engineer."), "Acknowledged", True),
])
def test_only_real_confirmations_count(m, signal, adds):
    assert classify(m) == signal
    assert bool(signal == "Acknowledged" and application_from_email(m)) is adds


def test_a_reminder_never_moves_a_ready_job_to_submitted(tmp_path):
    p = tmp_path / "t.xlsx"
    create_workbook(p)
    t = Tracker(p)
    t.add_application(company="Siemens", role="Full Stack Developer", status="Tailored")
    process(t, [mail("Siemens P&O Talent Acquisition <talentacquisition@siemens.com>", "Application draft reminder",
                     "Hi, You started an application for Full Stack Developer at Siemens, but it has not yet been submitted.")],
            auto_add=True)
    process(t, [mail("Siemens Careers <careers@siemens.com>", "Siemens newsletter",
                     "Thank you for your interest in Siemens!")], auto_add=True)
    assert t.find("A001")["status"] == "Tailored" and len(t.applications()) == 1


def _app(notes="", status="Applied"):
    return {"status": status, "notes": notes}


def test_proof_of_each_submission():
    log = lambda subject, signal: {"received": datetime(2026, 12, 1, 9), "subject": subject, "signal": signal}
    assert submission_proof(_app(), [log("Thank you for applying to Acme", "Acknowledged")])[0] == "email"
    assert submission_proof(_app("[01 Dec] dashboard: Tailored -> Applied"), [])[0] == "you"
    assert submission_proof(_app("[02 Dec] you: confirmed it was sent"), [])[0] == "you"
    assert submission_proof(_app(f"[02 Dec] {autofill.PAGE_PROOF}"), [])[0] == "page"
    old = submission_proof(_app("[30 Nov] submitted (confirmation page seen during autofill)"), [])
    assert old[0] == "unconfirmed" and "old thank-you check" in old[1]
    # ...unless the company's confirmation email came
    assert submission_proof(_app("[30 Nov] submitted (confirmation page seen during autofill)"),
                            [log("Your application to Acme", "Acknowledged")])[0] == "email"
    added = submission_proof(_app("[01 Dec] added from email: Complete your application to Cyfuture"), [])
    assert added[0] == "unconfirmed" and "Cyfuture" in added[1]
    assert submission_proof(_app("[01 Dec] added from email: Your application was sent to Data Eminence"), [])[0] == "email"
    assert submission_proof(_app("[30 Nov] submitted (confirmation page seen during autofill)"),
                            [log("Application draft reminder", "Acknowledged")])[0] == "unconfirmed"
    assert submission_proof(_app(status="Tailored"), []) == ("", "")
    assert submission_proof(_app(status="Interviewing"), [])[0] == "you"


def test_dashboard_flags_unconfirmed_and_not_sent_goes_back_to_ready(tmp_path):
    s = JobhuntSettings(_env_file=None, jobhunt_data_dir=str(tmp_path))
    create_workbook(s.tracker_path)
    t = Tracker(s.tracker_path)
    t.add_application(company="Cyfuture", role="(role not in email)", status="Applied", date_applied=date(2026, 12, 1),
                      notes="[01 Dec] added from email: Complete your application to Cyfuture")
    t.add_application(company="Acme", role="SDE", status="Applied", date_applied=date(2026, 12, 1))
    t.log_email(received=datetime(2026, 12, 1, 9), subject="Thank you for applying to Acme", app_id="A002",
                company="Acme", signal="Acknowledged")
    t.save()
    apps = {a["id"]: a for a in build_data(s, today=date(2026, 12, 2))["apps"]}
    assert apps["A001"]["proof"] == "unconfirmed" and apps["A002"]["proof"] == "email"
    t = Tracker(s.tracker_path)
    t.move("A001", "Tailored", note="not actually sent")
    t.save()
    a = Tracker(s.tracker_path).find("A001")
    assert a["status"] == "Tailored" and a["date_applied"] is None


def test_i_did_send_it_button(tmp_path):
    from fastapi.testclient import TestClient

    from jobhunt.server import create_app

    s = JobhuntSettings(_env_file=None, jobhunt_data_dir=str(tmp_path))
    create_workbook(s.tracker_path)
    t = Tracker(s.tracker_path)
    t.add_application(company="Cyfuture", role="SDE", status="Applied",
                      notes="[01 Dec] added from email: Complete your application to Cyfuture")
    t.save()
    client = TestClient(create_app(s, checker=lambda *a, **k: []))
    assert client.post("/api/sent/a001").status_code == 200
    assert client.post("/api/sent/A999").status_code == 404
    apps = {a["id"]: a for a in client.get("/api/data").json()["apps"]}
    assert apps["A001"]["proof"] == "you"
