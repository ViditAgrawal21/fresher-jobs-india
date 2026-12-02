"""Apply on the employer's own site, not through a job board.

Remote job boards (Remotive, Jobicy, Remote OK, Himalayas, We Work Remotely, Working Nomads) link to
their own listing page. Their Apply button now sits behind the board's sign-up page, a paid
"copilot" or a bot check (checked 2 Dec 2026), so a form can't be reached through them
automatically. Instead, when a search finds a job on one of them, the same job is looked up on
the company's own Greenhouse, Ashby or Lever board (by the company's name and the job title), and
the lead gets that direct link. Leads still on a board's link are left out of auto-apply.

A company careers page with "?gh_jid=" carries a Greenhouse form; it is opened directly when the
company's Greenhouse board can be found from its domain.
"""

from __future__ import annotations

import logging
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import parse_qs, urlparse

import httpx
from rapidfuzz import fuzz

log = logging.getLogger(__name__)

RELAY_HOSTS = ("remotive.com", "jobicy.com", "remoteok.com", "remoteok.io", "himalayas.app", "weworkremotely.com",
               "workingnomads.com")
RELAY_NOTE = ("This is a job board's listing, not the company's form, and the board hides the company's link behind "
              "its own sign-up. Click its Apply button here (sign in to the board if it asks); when the company's "
              "form opens in a new tab, it is filled for you.")
_SUFFIX = re.compile(r"\b(inc|llc|ltd|limited|gmbh|pvt|private|technologies|technology|labs|hq|corp|corporation|co|"
                     r"software|solutions|group|the)\b\.?", re.I)
MATCH = 92  # title similarity (0-100) needed to call it the same job


def is_relay(url: str) -> bool:
    host = urlparse(str(url or "")).netloc.lower()
    return any(host == h or host.endswith("." + h) for h in RELAY_HOSTS)


def greenhouse_embed(url: str, client: httpx.Client | None = None) -> str | None:
    """https://company.com/careers/123?gh_jid=123 -> the Greenhouse form, when the board slug is the domain's name."""
    u = urlparse(url)
    job = (parse_qs(u.query).get("gh_jid") or [""])[0]
    if not job.isdigit() or "greenhouse.io" in u.netloc:
        return None
    labels = [p for p in u.netloc.lower().split(".") if p not in ("www", "careers", "jobs", "boards", "com", "io", "ai",
                                                                     "co", "in", "net", "org", "app", "dev", "tech")]
    own = client is None
    client = client or httpx.Client(timeout=20, follow_redirects=True)
    try:
        for slug in dict.fromkeys(labels[:2] + ["".join(labels[:2])]):
            if not slug:
                continue
            try:
                r = client.get(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs/{job}")
            except httpx.HTTPError:
                return None
            if r.status_code == 200:
                return f"https://job-boards.greenhouse.io/embed/job_app?for={slug}&token={job}"
        return None
    finally:
        if own:
            client.close()


def slugs(company: str) -> list[str]:
    """Board names a company is likely to use: "Acme Labs, Inc." -> acme, acmelabsinc. Only whole names: the first
    word alone ("Fluence" for "Fluence International") can be another company's board."""
    words = re.findall(r"[a-z0-9]+", _SUFFIX.sub(" ", (company or "").lower()))
    every = re.findall(r"[a-z0-9]+", (company or "").lower())
    if not words:
        words = every
    if not words:
        return []
    out = ["".join(words), "-".join(words), "".join(every)]
    return [s for s in dict.fromkeys(out) if len(s) >= 3]


def _norm(title: str) -> str:
    return " ".join(re.findall(r"[a-z0-9+#]+", (title or "").lower()))


class BoardCache:
    """Each company board is downloaded once per search, however many of its jobs are looked up."""

    def __init__(self, client: httpx.Client):
        self.client = client
        self.boards: dict[str, list | None] = {}
        self.locks: dict[str, threading.Lock] = {}
        self.guard = threading.Lock()

    def jobs(self, ats: str, slug: str) -> list[tuple[str, str, str]] | None:
        """(title, link, location) of every job on the board, or None when the board doesn't exist."""
        key = f"{ats}:{slug}"
        with self.guard:
            lock = self.locks.setdefault(key, threading.Lock())
        with lock:
            if key not in self.boards:
                self.boards[key] = self._fetch(ats, slug)
            return self.boards[key]

    def _fetch(self, ats: str, slug: str) -> list[tuple[str, str, str]] | None:
        try:
            if ats == "greenhouse":
                r = self.client.get(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs")
                return [(j["title"], f"https://job-boards.greenhouse.io/{slug}/jobs/{j['id']}",
                         (j.get("location") or {}).get("name") or "") for j in r.json()["jobs"]] \
                    if r.status_code == 200 else None
            if ats == "ashby":
                r = self.client.get(f"https://api.ashbyhq.com/posting-api/job-board/{slug}")
                return [(j["title"], j["jobUrl"], " ".join(filter(None, [j.get("location") or ""] + [
                    a.get("location") or "" for a in j.get("secondaryLocations") or []])))
                        for j in r.json().get("jobs", [])] if r.status_code == 200 else None
            if ats == "lever":
                r = self.client.get(f"https://api.lever.co/v0/postings/{slug}", params={"mode": "json"}, timeout=60)
                return [(j["text"], j["hostedUrl"], " ".join((j.get("categories") or {}).get("allLocations") or
                                                             [(j.get("categories") or {}).get("location") or ""]))
                        for j in r.json()] if r.status_code == 200 else None
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
            log.debug("board %s/%s: %s", ats, slug, exc)
        return None


def employer_posting(company: str, title: str, cache: BoardCache, location: str = "") -> str | None:
    """The same job on the company's own Greenhouse, Ashby or Lever board, or None. When the company
    posts the same title in several places, the one whose location is closest to `location` wins."""
    want = _norm(title)
    if not want:
        return None
    for slug in slugs(company):
        for ats in ("greenhouse", "ashby", "lever"):
            jobs = cache.jobs(ats, slug)
            if not jobs:
                continue
            scored = [(fuzz.token_sort_ratio(want, _norm(t)), u, where) for t, u, where in jobs]
            best = max((sc for sc, _, _ in scored), default=0)
            if best < MATCH:
                continue
            same = [(u, where) for sc, u, where in scored if sc == best]
            if len(same) > 1 and location:
                same.sort(key=lambda x: -fuzz.token_set_ratio(location.lower(), (x[1] or "").lower()))
            return same[0][0]
    return None


def direct_links(rows: list[dict], client: httpx.Client | None = None, workers: int = 8) -> int:
    """Swap job-board links in `rows` (leads from `discover`) for the company's own posting where it
    can be found. Returns how many were swapped."""
    todo = [r for r in rows if is_relay(r.get("url"))]
    if not todo:
        return 0
    own = client is None
    client = client or httpx.Client(timeout=30, follow_redirects=True, headers={"Accept": "application/json"})
    cache = BoardCache(client)
    try:
        with ThreadPoolExecutor(workers) as pool:
            found = list(pool.map(lambda r: employer_posting(r.get("company", ""), r.get("title", ""), cache,
                                                             str(r.get("location") or "")), todo))
    finally:
        if own:
            client.close()
    for row, url in zip(todo, found):
        if url:
            row["url"] = url
    return sum(1 for u in found if u)
