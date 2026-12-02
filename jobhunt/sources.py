"""Job sources for your own search: India and remote roles, with remote/hybrid/office and country.

The Fresher Jobs India pipeline's fetchers keep only India locations. These keep remote roles
too, and put the board's own remote/hybrid/office field and country into the location line,
so `locations.classify` can rank them (remote India, remote open to India, hybrid, office).

Remote job boards (each asks to be credited and linked to; every lead keeps the board's name as
its source and links to the board's listing):
- Remotive: at most 4 requests a day, so it's fetched at most every 6 hours.
- Jobicy, Remote OK, Himalayas, We Work Remotely (RSS), Working Nomads: one request per feed,
  cached for a few hours; Himalayas' search is rate-limited, and is skipped (not retried) when busy.
"""

from __future__ import annotations

import html
import json
import logging
import re
import time
from email.utils import parsedate_to_datetime
from datetime import datetime, timezone
from pathlib import Path

import httpx

from core.models import RawPost
from jobhunt.locations import _REMOTE
from pipeline.filters import is_india, looks_senior
from pipeline.sources.base import Source
from pipeline.sources.company_boards import AshbySource, GreenhouseSource, LeverSource, SmartRecruitersSource, _ts

log = logging.getLogger(__name__)

COUNTRY = {"IN": "India", "US": "United States", "GB": "United Kingdom", "CA": "Canada", "DE": "Germany",
           "SG": "Singapore", "AU": "Australia", "NL": "Netherlands", "FR": "France", "IE": "Ireland", "ES": "Spain"}


def _keep(title: str, location: str) -> bool:
    """Worth scoring: India or remote, and not a senior title. `discover` does the fine filtering."""
    return not looks_senior(title) and (is_india(location) or bool(_REMOTE.search(location)))


def _join(*parts: str) -> str:
    return " · ".join(p for p in (x.strip() for x in parts if x) if p)


class _Parallel:
    """Fetch the company boards a few at a time instead of one after another: with 100+ boards
    (Lever alone can take 20-80 s a board), one by one would make "Find more jobs" take many minutes."""

    workers = 8

    def fetch(self) -> list[RawPost]:
        from concurrent.futures import ThreadPoolExecutor

        self.failed: list[str] = []

        def one(item):
            slug, company = item
            try:
                return self.fetch_company(slug, company)
            except Exception as exc:  # one dead board shouldn't sink the rest
                log.warning("%s/%s failed: %s", self.name, slug, exc)
                self.failed.append(f"{slug}: {type(exc).__name__}")
                return []

        with ThreadPoolExecutor(self.workers) as pool:
            return [p for got in pool.map(one, self.companies.items()) for p in got]


class Greenhouse(_Parallel, GreenhouseSource):
    def fetch_company(self, slug, company):
        data = self.get_json(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs", params={"content": "true"})
        out = []
        for j in data.get("jobs", []):
            location = (j.get("location") or {}).get("name", "")
            offices = ", ".join(o.get("name", "") for o in j.get("offices") or [] if o.get("name"))
            if offices and offices.lower() not in location.lower():
                location = _join(location, offices)
            if not _keep(j["title"], location):
                continue
            out.append(RawPost(source=self.name, source_id=f"{slug}:{j['id']}", url=j["absolute_url"], title=j["title"],
                               company=company, location=location, description=html.unescape(j.get("content") or ""),
                               posted_at=_ts(j.get("first_published") or j.get("updated_at"))))
        return out


class Lever(_Parallel, LeverSource):
    def fetch_company(self, slug, company):
        data = self.get_json(f"https://api.lever.co/v0/postings/{slug}", params={"mode": "json"})
        out = []
        for j in data:
            cats = j.get("categories") or {}
            location = _join(", ".join(cats.get("allLocations") or [cats.get("location") or ""]),
                             j.get("workplaceType") or "", COUNTRY.get(j.get("country") or "", j.get("country") or ""))
            if not _keep(j["text"], location):
                continue
            # Some postings only fill the HTML fields; discover turns HTML into text.
            parts = [j.get("descriptionPlain") or j.get("description") or ""]
            for block in j.get("lists") or []:
                parts.append(f"{block.get('text', '')}\n{block.get('content', '')}")
            parts.append(j.get("additionalPlain") or j.get("additional") or "")
            out.append(RawPost(source=self.name, source_id=f"{slug}:{j['id']}", url=j["hostedUrl"], title=j["text"],
                               company=company, location=location, description="\n".join(parts),
                               posted_at=_ts(j.get("createdAt"))))
        return out


class Ashby(_Parallel, AshbySource):
    def fetch_company(self, slug, company):
        data = self.get_json(f"https://api.ashbyhq.com/posting-api/job-board/{slug}")
        out = []
        for j in data.get("jobs", []):
            places = [j.get("location") or ""] + [s.get("location", "") for s in j.get("secondaryLocations") or []]
            country = ((j.get("address") or {}).get("postalAddress") or {}).get("addressCountry") or ""
            mode = j.get("workplaceType") or ("Remote" if j.get("isRemote") else "")
            location = _join(", ".join(p for p in places if p), mode, country)
            if not _keep(j["title"], location):
                continue
            out.append(RawPost(source=self.name, source_id=f"{slug}:{j['id']}", url=j["jobUrl"], title=j["title"],
                               company=company, location=location,
                               description=j.get("descriptionPlain") or j.get("descriptionHtml") or "",
                               posted_at=_ts(j.get("publishedAt"))))
        return out


class SmartRecruiters(_Parallel, SmartRecruitersSource):
    """India postings only (the API filters by country); the pipeline version already adds
    ", Remote" for remote India roles. The fresher site skips "mid-senior level" postings, but
    that is the level most 2-5 year roles carry (PhonePe's "3-5 years" backend roles, for one),
    so here only director and executive postings are skipped."""

    skip_levels = {"director", "executive"}


# ---------- company careers sites on Workday ----------

class WorkdayBlocked(Exception):
    """Workday answered with its "Security Check" page instead of jobs."""


_WD_TITLE = re.compile(r"engineer|developer|\bsde\b|programmer|full[- ]?stack|back[- ]?end|front[- ]?end|software|\bai\b|"
                       r"\bml\b|machine learning|\bllm\b|genai|platform|devops|cloud|mobile|android|\bios\b|react|node|python|"
                       r"java\b|typescript|web", re.I)
_WD_CITY = re.compile(r"\b(pune|mumbai|bengaluru|bangalore)\b", re.I)


def _wd_days(posted_on: str) -> int | None:
    """Workday's "Posted Today" / "Posted Yesterday" / "Posted 3 Days Ago" / "Posted 30+ Days Ago"."""
    t = (posted_on or "").lower()
    if "today" in t:
        return 0
    if "yesterday" in t:
        return 1
    m = re.search(r"(\d+)(\+?)\s*days?", t)
    return int(m[1]) + (1 if m[2] else 0) if m else None


def _wd_india_facets(facets: list) -> dict[str, list[str]]:
    """The search filters that mean "in India": the India country filter if the site has one, else
    filters for Pune, Mumbai and Bengaluru. Facet names and ids differ from site to site, and some
    sites nest them in groups, so they're found by their labels."""
    country: dict[str, list[str]] = {}
    cities: dict[str, list[str]] = {}

    def walk(facet: dict) -> None:
        param = facet.get("facetParameter") or ""
        for v in facet.get("values") or []:
            if v.get("values"):  # a nested group of filters
                walk(v)
                continue
            label, fid = str(v.get("descriptor") or ""), v.get("id")
            if not fid:
                continue
            if "country" in param.lower() and label.strip().lower() == "india":
                country.setdefault(param, []).append(fid)
            elif "location" in param.lower() and _WD_CITY.search(label):
                cities.setdefault(param, []).append(fid)

    for f in facets or []:
        walk(f)
    return country or cities


class Workday(_Parallel, Source):
    """Company careers sites on Workday (*.myworkdayjobs.com), through the same JSON search their
    careers page uses: India openings for "software engineer" and "developer", newest first.
    Descriptions are downloaded only for engineering titles posted in the last `max_age_days`,
    and kept in a cache so the next search doesn't download them again.

    Workday sometimes answers automated requests with a "Security Check" page (always from cloud
    servers; rarely from a home connection). That site is then skipped for this search and listed
    as skipped: it is never worked around."""

    name = "workday"
    workers = 6
    delay = 0.7            # between requests to the same site
    companies: dict[str, str] = {}   # "tenant.wdN.myworkdayjobs.com/Site" -> company name
    queries = ("software engineer", "developer")
    max_pages = 4          # of 20 postings, per query
    max_details = 40       # descriptions downloaded per site per search
    max_age_days = 30
    cache_days = 14

    def __init__(self, client: httpx.Client, cache_dir: Path | None = None):
        super().__init__(client)
        self.cache_path = cache_dir / "workday_details.json" if cache_dir else None
        self._cache: dict = {}
        if self.cache_path and self.cache_path.exists():
            try:
                self._cache = json.loads(self.cache_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                self._cache = {}

    def fetch(self) -> list[RawPost]:
        posts = super().fetch()
        if self.cache_path:
            cutoff = time.time() - self.cache_days * 86400
            keep = {k: v for k, v in self._cache.items() if v.get("t", 0) >= cutoff}
            self.cache_path.parent.mkdir(parents=True, exist_ok=True)
            self.cache_path.write_text(json.dumps(keep), encoding="utf-8")
        return posts

    def _call(self, state: dict, method: str, url: str, body: dict | None = None) -> dict:
        wait = self.delay - (time.monotonic() - state.get("last", 0.0))
        if wait > 0:
            time.sleep(wait)
        state["last"] = time.monotonic()
        headers = {"Accept": "application/json", "Content-Type": "application/json", "Accept-Language": "en-US"}
        for attempt in range(3):
            r = self.client.request(method, url, json=body, headers=headers,
                                    timeout=httpx.Timeout(self.read_timeout, connect=10.0))
            if r.status_code >= 500 and attempt < 2:
                time.sleep(2 * (attempt + 1))
                continue
            break
        if r.status_code in (403, 429) or "json" not in r.headers.get("content-type", ""):
            raise WorkdayBlocked("security check")
        r.raise_for_status()
        return r.json()

    def fetch_company(self, slug: str, company: str) -> list[RawPost]:
        from datetime import timedelta

        host, site = slug.split("/", 1)
        tenant = host.split(".")[0]
        base = f"https://{host}/wday/cxs/{tenant}/{site}"
        state: dict = {}
        try:
            listing: dict[str, dict] = {}
            for q in self.queries:
                first = self._call(state, "POST", f"{base}/jobs", {"appliedFacets": {}, "limit": 20, "offset": 0, "searchText": q})
                facets = _wd_india_facets(first.get("facets") or [])
                for page in range(self.max_pages):
                    data = first if (page == 0 and not facets) else self._call(
                        state, "POST", f"{base}/jobs", {"appliedFacets": facets, "limit": 20, "offset": page * 20, "searchText": q})
                    jobs = data.get("jobPostings") or []
                    for j in jobs:
                        if j.get("externalPath"):
                            listing.setdefault(j["externalPath"], {**j, "_india": bool(facets)})
                    old = [d for d in (_wd_days(j.get("postedOn", "")) for j in jobs) if d is not None]
                    if len(jobs) < 20 or (old and min(old) > self.max_age_days):
                        break
        except WorkdayBlocked:
            self.failed.append(f"{slug}: Workday asked for a security check; skipped this time")
            return []

        out, downloaded = [], 0
        today = datetime.now(timezone.utc)
        for path, j in listing.items():
            title, where = j.get("title") or "", j.get("locationsText") or ""
            days = _wd_days(j.get("postedOn", ""))
            if days is not None and days > self.max_age_days:
                continue
            if not _WD_TITLE.search(title) or looks_senior(title):
                continue
            # With the India filter every result is in India; without one, "2 Locations" needs the details.
            if not j["_india"] and not (is_india(where) or _REMOTE.search(where) or "location" in where.lower()):
                continue
            key = f"{host}{path}"
            info = (self._cache.get(key) or {}).get("info")
            if info is None:
                if downloaded >= self.max_details:
                    continue
                try:
                    info = (self._call(state, "GET", f"{base}{path}") or {}).get("jobPostingInfo") or {}
                except WorkdayBlocked:
                    self.failed.append(f"{slug}: Workday asked for a security check; skipped this time")
                    break
                except httpx.HTTPError:
                    continue
                downloaded += 1
                self._cache[key] = {"t": time.time(), "info": {k: info.get(k) for k in (
                    "title", "jobDescription", "location", "additionalLocations", "startDate", "externalUrl",
                    "jobReqId", "remoteType", "timeType")}}
            places = [info.get("location") or where] + list(info.get("additionalLocations") or [])
            location = ", ".join(p for p in places if p)
            if j["_india"] and not is_india(location):
                location += ", India"
            if info.get("remoteType"):
                location += f" · {info['remoteType']}"
            if not _keep(title, location):
                continue
            posted = _ts(info.get("startDate")) if info.get("startDate") else (
                today - timedelta(days=days) if days is not None else None)
            req = info.get("jobReqId") or (j.get("bulletFields") or [path.rsplit("_", 1)[-1]])[0]
            out.append(RawPost(source=self.name, source_id=f"{tenant}:{req}", title=info.get("title") or title,
                               url=info.get("externalUrl") or f"https://{host}/en-US/{site}{path}", company=company,
                               location=location, description=info.get("jobDescription") or "", posted_at=posted))
        return out


# ---------- remote job boards ----------

class _RemoteBoard(Source):
    min_interval_hours = 0.0  # boards that ask for few requests a day set this

    def __init__(self, client: httpx.Client, cache_dir: Path | None = None):
        super().__init__(client)
        self.cache_dir = cache_dir
        self.failed: list[str] = []

    def fetch(self) -> list[RawPost]:
        cache = self.cache_dir / f"board_{self.name}.json" if self.cache_dir else None
        if cache and cache.exists() and time.time() - cache.stat().st_mtime < self.min_interval_hours * 3600:
            return [RawPost.model_validate(x) for x in json.loads(cache.read_text(encoding="utf-8"))]
        posts = [p for p in self.fetch_board() if _keep(p.title, p.location)]
        if cache:
            cache.parent.mkdir(parents=True, exist_ok=True)
            cache.write_text(json.dumps([json.loads(p.model_dump_json()) for p in posts]), encoding="utf-8")
        return posts

    def fetch_board(self) -> list[RawPost]:
        raise NotImplementedError


class Remotive(_RemoteBoard):
    name = "remotive"
    min_interval_hours = 6.0  # Remotive asks for at most 4 requests a day

    def fetch_board(self):
        data = self.get_json("https://remotive.com/api/remote-jobs", params={"category": "software-dev"})
        return [RawPost(source=self.name, source_id=f"remotive:{j['id']}", url=j["url"], title=j["title"],
                        company=j.get("company_name") or "", location=_join("Remote", j.get("candidate_required_location") or ""),
                        description=j.get("description") or "", posted_at=_ts(j.get("publication_date")))
                for j in data.get("jobs", [])]


class Jobicy(_RemoteBoard):
    name = "jobicy"
    min_interval_hours = 3.0

    def fetch_board(self):
        data = self.get_json("https://jobicy.com/api/v2/remote-jobs", params={"count": 100, "industry": "dev"})
        return [RawPost(source=self.name, source_id=f"jobicy:{j['id']}", url=j["url"], title=html.unescape(j["jobTitle"]),
                        company=j.get("companyName") or "", location=_join("Remote", j.get("jobGeo") or ""),
                        description=j.get("jobDescription") or "", posted_at=_ts(j.get("pubDate")))
                for j in data.get("jobs", [])]


class RemoteOK(_RemoteBoard):
    name = "remoteok"
    min_interval_hours = 3.0

    def fetch_board(self):
        data = self.get_json("https://remoteok.com/api")
        out = []
        for j in data[1:] if isinstance(data, list) else []:  # item 0 is the terms of use
            if not j.get("position"):
                continue
            out.append(RawPost(source=self.name, source_id=f"remoteok:{j['id']}", url=j.get("url") or "",
                               title=html.unescape(j["position"]), company=j.get("company") or "",
                               location=_join("Remote", j.get("location") or "Worldwide"),
                               description=j.get("description") or "", posted_at=_ts(j.get("date"))))
        return out


class Himalayas(_RemoteBoard):
    name = "himalayas"
    min_interval_hours = 6.0
    queries = ("software engineer", "backend engineer", "full stack engineer", "ai engineer")

    def fetch_board(self):
        out = []
        for q in self.queries:
            self._throttle()
            r = self.client.get("https://himalayas.app/jobs/api/search", params={"q": q, "country": "India"})
            if r.status_code == 429:  # busy: skip rather than hammer it
                self.failed.append("rate-limited, try later")
                break
            r.raise_for_status()
            for j in r.json().get("jobs", []):
                restr = ", ".join(j.get("locationRestrictions") or []) or "Worldwide"
                posted = j.get("pubDate")
                out.append(RawPost(source=self.name, source_id=f"himalayas:{j.get('guid') or j['applicationLink']}",
                                   url=j.get("applicationLink") or "", title=j["title"], company=j.get("companyName") or "",
                                   location=_join("Remote", restr), description=j.get("description") or "",
                                   posted_at=datetime.fromtimestamp(posted, tz=timezone.utc) if isinstance(posted, (int, float))
                                   else _ts(posted)))
            time.sleep(2)
        return out


class WeWorkRemotely(_RemoteBoard):
    name = "weworkremotely"
    min_interval_hours = 3.0
    feeds = ("remote-back-end-programming-jobs", "remote-full-stack-programming-jobs", "remote-programming-jobs")

    def fetch_board(self):
        out = []
        for feed in self.feeds:
            self._throttle()
            r = self.client.get(f"https://weworkremotely.com/categories/{feed}.rss")
            r.raise_for_status()
            for item in re.findall(r"<item>(.*?)</item>", r.text, re.S):
                field = lambda tag: html.unescape(re.sub(r"<!\[CDATA\[|\]\]>", "", (re.search(rf"<{tag}>(.*?)</{tag}>", item, re.S)
                                                                                    or [None, ""])[1])).strip()
                company, _, title = field("title").partition(": ")
                if not title:
                    company, title = "", company
                try:
                    posted = parsedate_to_datetime(field("pubDate"))
                except (TypeError, ValueError):
                    posted = None
                out.append(RawPost(source=self.name, source_id=f"wwr:{field('guid') or field('link')}", url=field("link"),
                                   title=title, company=company, location=_join("Remote", field("region") or "Worldwide"),
                                   description=field("description"), posted_at=posted))
        return out


class WorkingNomads(_RemoteBoard):
    name = "workingnomads"
    min_interval_hours = 3.0

    def fetch_board(self):
        data = self.get_json("https://www.workingnomads.com/api/exposed_jobs/")
        return [RawPost(source=self.name, source_id=f"wn:{j.get('url')}", url=j.get("url") or "", title=j.get("title") or "",
                        company=j.get("company_name") or "", location=_join("Remote", j.get("location") or "Worldwide"),
                        description=j.get("description") or "", posted_at=_ts(j.get("pub_date")))
                for j in data if (j.get("category_name") or "").lower() == "development"]
