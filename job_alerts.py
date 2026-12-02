#!/usr/bin/env python3
"""Poll job sources, keep Java + Spring Boot roles in Pune / Remote India /
Remote Global, and send new ones to Telegram and/or WhatsApp (CallMeBot).

Standard library only. Usage:
    python3 job_alerts.py --dry-run     # print matches, send nothing, save nothing
    python3 job_alerts.py               # send to WhatsApp and update state/seen.json

Environment:
    TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID   Telegram delivery
    CALLMEBOT_PHONE, CALLMEBOT_APIKEY      WhatsApp delivery (at least one pair is required to send)
    ADZUNA_APP_ID, ADZUNA_APP_KEY       optional, adds India-wide coverage
"""
import argparse
import concurrent.futures as cf
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

ROOT = os.path.dirname(os.path.abspath(__file__))
STATE_PATH = os.environ.get("JOB_ALERTS_STATE") or os.path.join(ROOT, "state", "seen.json")
UA = {"User-Agent": "Mozilla/5.0 (personal job-alert script)", "Accept": "*/*"}
NOW = time.time()
FACETS_PATH = os.path.join(ROOT, "workday_facets.json")
STATE_VERSION = 2
PARTIAL = []  # (source name, problem) for sources that returned some jobs but not all

with open(os.path.join(ROOT, "config.json"), encoding="utf-8") as fh:
    CFG = json.load(fh)

TITLE_OK = re.compile(CFG["title_must_match"], re.I)
TITLE_BAD = re.compile(CFG["title_must_not_match"], re.I)
TITLE_OTHER_STACK = re.compile(CFG["title_other_stack"], re.I)
TITLE_JAVA = re.compile(r"\bjava\b(?!\s*-?\s*script)|spring|j2ee", re.I)
SENIOR_TITLE =re.compile(r"senior|\bsr\b|lead|staff|principal|architect|\b(ii|iii|iv)\b|\b[2-4]\b", re.I)

JAVA = re.compile(r"\bjava\b(?!\s*-?\s*script)|\bj2ee\b", re.I)
SPRING = re.compile(
    r"spring[\s-]*boot|spring\s+(?:framework|mvc|cloud|data|security|webflux|batch)"
    r"|java\W{1,6}spring\b|\bspring\W{1,6}java\b",
    re.I,
)
EXTRAS = [
    ("React", re.compile(r"\breact(?:\.?js)?\b", re.I)),
    ("SQL", re.compile(r"\b(?:sql|mysql|postgres(?:ql)?|oracle)\b", re.I)),
    ("Microservices", re.compile(r"micro-?services", re.I)),
    ("AWS", re.compile(r"\baws\b", re.I)),
    ("Kafka", re.compile(r"\bkafka\b", re.I)),
]
YEARS = re.compile(
    r"(?<![\d.])(\d{1,2}(?:\.\d)?)\s*(?:\+|plus)?\s*(?:(?:-|–|—|to)\s*(\d{1,2}(?:\.\d)?)\s*\+?\s*)?"
    r"(?:years?|yrs?)\b", re.I
)
# Indian postings ask for "15 years full time education" (schooling); that is not experience.
EDUCATION_YEARS = re.compile(
    r"\b\d{1,2}\s*\+?\s*(?:years?|yrs?)(?:\(s\))?\s*(?:of\s+)?(?:regular\s+)?"
    r"(?:full[\s-]*time\s+)?(?:formal\s+)?education", re.I
)
BARE_SPRING = re.compile(r"\bSpring\b(?!\s*(?:['’]?\d|semester|intern))")
ONLY_ELSEWHERE = re.compile(
    r"\b(?:US|USA|U\.S\.|UK|EU|EMEA|LATAM|Canada)\b[\s-]*(?:remote|only|based)"
    r"|remote[\s,(:-]*(?:US|USA|U\.S\.|UK|EU|EMEA|LATAM|Canada)\b", re.I
)
REMOTE_WORD = re.compile(r"remote|anywhere|worldwide|global|work from home|\bwfh\b|distributed", re.I)
GLOBAL_WORD = re.compile(r"worldwide|anywhere|global|\bworld\b|international", re.I)
APAC_WORD = re.compile(r"\bapac\b|asia", re.I)
TAGS = re.compile(r"<[^>]+>")


# ---------------------------------------------------------------- helpers
def http_get(url, timeout=25):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def get_json(url, timeout=25):
    return json.loads(http_get(url, timeout))


def strip_html(text):
    if not text:
        return ""
    text = html.unescape(html.unescape(str(text)))
    return re.sub(r"\s+", " ", TAGS.sub(" ", text)).strip()


def to_epoch(value):
    """Accept epoch seconds, epoch millis, ISO-8601 or RFC-822; return seconds or None."""
    if value in (None, ""):
        return None
    if isinstance(value, (int, float)):
        return value / 1000 if value > 1e11 else float(value)
    text = str(value).strip()
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        try:
            dt = parsedate_to_datetime(text)
        except (TypeError, ValueError):
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def classify_location(text, remote=False):
    """Return 'Pune', 'Remote (India)', 'Remote (Global)', 'Remote (APAC)' or None."""
    low = (text or "").lower()
    if "pune" in low:
        return "Pune"
    if not (remote or REMOTE_WORD.search(low)):
        return None
    if "india" in low:
        return "Remote (India)"
    leftover = re.sub(r"remote|[\W_]+", "", low)
    if GLOBAL_WORD.search(low) or not leftover:
        return "Remote (Global)"
    if APAC_WORD.search(low):
        return "Remote (APAC)"
    return None


def best_location(candidates, remote=False):
    labels = [classify_location(c, remote) for c in candidates if c is not None]
    labels = [label for label in labels if label]
    for wanted in ("Pune", "Remote (India)", "Remote (Global)", "Remote (APAC)"):
        if wanted in labels:
            return wanted
    return None


def title_ok(title):
    return bool(TITLE_OK.search(title)) and not TITLE_BAD.search(title)


def job(source, jid, title, company, where, url, text, posted, trusted_stack=False):
    return {
        "id": f"{source}:{jid}",
        "source": source,
        "title": " ".join((title or "").split()),
        "company": " ".join((company or "").split()),
        "where": where,
        "url": url,
        "text": text or "",
        "posted": posted,
        "trusted_stack": trusted_stack,
    }


# ---------------------------------------------------------------- remote boards
def src_remoteok():
    out = []
    for item in get_json("https://remoteok.com/api?tag=java"):
        if "position" not in item:
            continue
        loc = item.get("location") or ""
        where = classify_location(loc, remote=True)
        text = " ".join(item.get("tags") or []) + " " + strip_html(item.get("description"))
        out.append(job("RemoteOK", item["id"], item["position"], item.get("company"), where,
                       item.get("url"), text, to_epoch(item.get("epoch"))))
    return out


def src_remotive():
    out = []
    data = get_json("https://remotive.com/api/remote-jobs?search=java")
    for item in data.get("jobs", []):
        where = classify_location(item.get("candidate_required_location"), remote=True)
        text = " ".join(item.get("tags") or []) + " " + strip_html(item.get("description"))
        out.append(job("Remotive", item["id"], item["title"], item.get("company_name"), where,
                       item.get("url"), text, to_epoch(item.get("publication_date"))))
    return out


def src_jobicy():
    out = []
    data = get_json("https://jobicy.com/api/v2/remote-jobs?count=50&tag=java")
    for item in data.get("jobs", []):
        where = classify_location(item.get("jobGeo"), remote=True)
        text = strip_html(item.get("jobDescription"))
        out.append(job("Jobicy", item["id"], item["jobTitle"], item.get("companyName"), where,
                       item.get("url"), text, to_epoch(item.get("pubDate"))))
    return out


def src_himalayas():
    out, seen_ids = [], set()
    urls = [
        "https://himalayas.app/jobs/api/search?q=java%20spring%20boot&page=1",
        "https://himalayas.app/jobs/api/search?q=java%20spring%20boot&page=2",
        "https://himalayas.app/jobs/api?limit=20",
    ]
    for url in urls:
        try:
            data = get_json(url)
        except Exception as exc:  # one page failing should not lose the others
            print(f"  himalayas page failed: {exc}", file=sys.stderr)
            continue
        for item in data.get("jobs", []):
            jid = item.get("guid") or item.get("applicationLink")
            if not jid or jid in seen_ids:
                continue
            seen_ids.add(jid)
            restrictions = item.get("locationRestrictions") or []
            where = classify_location(", ".join(restrictions) or "Worldwide", remote=True)
            text = strip_html(item.get("description"))
            out.append(job("Himalayas", jid, item["title"], item.get("companyName"), where,
                           item.get("applicationLink") or jid, text, to_epoch(item.get("pubDate"))))
    return out


def src_wwr():
    out = []
    feeds = [
        "https://weworkremotely.com/categories/remote-back-end-programming-jobs.rss",
        "https://weworkremotely.com/categories/remote-full-stack-programming-jobs.rss",
    ]
    for feed in feeds:
        root = ET.fromstring(http_get(feed))
        for item in root.iter("item"):
            def field(name):
                node = item.find(name)
                return (node.text or "").strip() if node is not None else ""
            raw_title = field("title")
            company, _, title = raw_title.partition(": ")
            if not title:
                company, title = "", raw_title
            country, region = field("country"), field("region")
            where = classify_location(country or region, remote=True)
            text = field("skills") + " " + strip_html(field("description"))
            link = field("link") or field("guid")
            out.append(job("WeWorkRemotely", field("guid") or link, title, company, where,
                           link, text, to_epoch(field("pubDate"))))
    return out


# ---------------------------------------------------------------- Adzuna (optional)
def src_adzuna(state):
    app_id, app_key = os.environ.get("ADZUNA_APP_ID"), os.environ.get("ADZUNA_APP_KEY")
    if not (app_id and app_key):
        return []
    gap = CFG["adzuna"]["min_minutes_between_runs"] * 60
    if NOW - state["meta"].get("adzuna_last", 0) < gap:
        return []
    state["meta"]["adzuna_last"] = NOW
    out = []
    for query in CFG["adzuna"]["queries"]:
        params = {
            "app_id": app_id, "app_key": app_key, "results_per_page": 50,
            "what": query["what"], "sort_by": "date", "max_days_old": CFG["max_age_days"],
        }
        if query.get("where"):
            params["where"] = query["where"]
        url = "https://api.adzuna.com/v1/api/jobs/in/search/1?" + urllib.parse.urlencode(params)
        for item in get_json(url).get("results", []):
            title = strip_html(item.get("title"))
            text = strip_html(item.get("description"))
            loc = (item.get("location") or {}).get("display_name", "")
            remote = bool(REMOTE_WORD.search(title + " " + text))
            where = classify_location(loc, remote=remote)
            # Adzuna only returns a short snippet, so the search query stands in for the stack check.
            out.append(job("Adzuna", item["id"], title, (item.get("company") or {}).get("display_name"),
                           where, item.get("redirect_url"), title + " " + text,
                           to_epoch(item.get("created")), trusted_stack=True))
    return out


# ---------------------------------------------------------------- company career boards
def src_greenhouse(board, state, budget):
    out = []
    data = get_json(f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs")
    max_age = CFG["max_age_days"] * 86400
    for item in data.get("jobs", []):
        jid = f"Greenhouse:{board}/{item['id']}"
        title = item.get("title", "")
        where = classify_location((item.get("location") or {}).get("name", ""))
        if not where or not title_ok(title):
            continue
        posted = to_epoch(item.get("first_published")) or to_epoch(item.get("updated_at"))
        if jid in state["seen"] or (posted and NOW - posted > max_age):
            continue
        if budget["left"] <= 0:
            continue
        budget["left"] -= 1
        try:
            detail = get_json(f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs/{item['id']}")
        except Exception:
            continue
        company = detail.get("company_name") or board.title()
        out.append(job("Greenhouse", f"{board}/{item['id']}", title, company, where,
                       item.get("absolute_url"), strip_html(detail.get("content")), posted))
    return out


def src_lever(board, state, budget):
    out = []
    for item in get_json(f"https://api.lever.co/v0/postings/{board}?mode=json"):
        cats = item.get("categories") or {}
        locations = [cats.get("location")] + list(cats.get("allLocations") or [])
        where = best_location(locations, remote=item.get("workplaceType") == "remote")
        title = item.get("text", "")
        if not where or not title_ok(title):
            continue
        lists = " ".join(strip_html(part.get("content")) for part in item.get("lists") or [])
        text = " ".join([item.get("descriptionPlain") or "", lists, item.get("additionalPlain") or ""])
        out.append(job("Lever", f"{board}/{item['id']}", title, board.title(), where,
                       item.get("hostedUrl"), text, to_epoch(item.get("createdAt"))))
    return out


def src_ashby(board, state, budget):
    out = []
    data = get_json(f"https://api.ashbyhq.com/posting-api/job-board/{board}")
    for item in data.get("jobs", []):
        if item.get("isListed") is False:
            continue
        locations = [item.get("location")] + [
            sec.get("location") for sec in item.get("secondaryLocations") or []
        ]
        where = best_location(locations, remote=bool(item.get("isRemote")))
        title = item.get("title", "")
        if not where or not title_ok(title):
            continue
        text = item.get("descriptionPlain") or strip_html(item.get("descriptionHtml"))
        out.append(job("Ashby", f"{board}/{item['id']}", title, board.title(), where,
                       item.get("jobUrl"), text, to_epoch(item.get("publishedAt"))))
    return out


# ---------------------------------------------------------------- big-company career sites
def post_json(url, body, timeout=25):
    headers = dict(UA, **{"Content-Type": "application/json", "Accept": "application/json"})
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.load(resp)


def workday_days(label):
    """'Posted Today' -> 0, 'Posted Yesterday' -> 1, 'Posted 3 Days Ago' -> 3, '30+' -> 30."""
    low = (label or "").lower()
    if "today" in low:
        return 0
    if "yesterday" in low:
        return 1
    match = re.search(r"(\d+)", low)
    return int(match.group(1)) if match else None


class WorkdayTimeUp(Exception):
    """The time set aside for Workday in this run is used up."""


_workday_last = [0.0]
WORKDAY_STATS = {"requests": 0, "blocked": 0, "stopped": False}


def workday_call(fn, deadline, *args):
    """One paced Workday request. Workday rate-limits by caller across all companies."""
    cfg = CFG["workday_pacing"]
    for attempt in range(cfg["retries"] + 1):
        wait = max(0.0, _workday_last[0] + cfg["seconds_between_requests"] - time.time())
        if deadline and time.time() + wait >= deadline:
            raise WorkdayTimeUp("no time left this run, will be tried next run")
        time.sleep(wait)
        _workday_last[0] = time.time()
        WORKDAY_STATS["requests"] += 1
        try:
            return fn(*args)
        except urllib.error.HTTPError as exc:
            if exc.code == 429:
                WORKDAY_STATS["blocked"] += 1
            if exc.code != 429 or attempt == cfg["retries"]:
                raise
            try:
                pause = float(exc.headers.get("Retry-After") or 0)
            except ValueError:
                pause = 0
            exc.close()
            pause = min(30, max(pause, 4 * 2 ** attempt))
            if deadline and time.time() + pause >= deadline:
                raise WorkdayTimeUp("rate limited until time ran out") from None
            time.sleep(pause)


def workday_paused(state):
    until = state["meta"].get("workday_pause", {}).get("until", 0)
    if NOW >= until:
        return False
    print(f"workday: paused for another {int((until - NOW) / 60) + 1} min after being rate-limited")
    return True


def update_workday_pause(state):
    """After a rate-limited run, wait 30 min, then 1 h, 2 h ... up to 6 h. A clean run resets it."""
    if not WORKDAY_STATS["stopped"]:
        state["meta"].pop("workday_pause", None)
        return
    last = state["meta"].get("workday_pause", {}).get("minutes", 0)
    minutes = min(360, last * 2 or 30)
    state["meta"]["workday_pause"] = {"until": int(NOW + minutes * 60), "minutes": minutes}


def run_workday(state, budget):
    """Visit Workday companies one at a time, starting from a different one each run.
    Returns (jobs, {name: problem})."""
    specs = list(CFG.get("workday", []))
    if not specs:
        return [], {}
    step = int(NOW // 600) * 5 % len(specs)
    out, failed = [], {}
    deadline = time.time() + CFG["workday_pacing"]["max_seconds"]
    blocked_in_a_row = 0
    for spec in specs[step:] + specs[:step]:
        name = f"workday/{spec}"
        if blocked_in_a_row >= CFG["workday_pacing"]["stop_after_blocked"]:
            # Asking more while blocked only prolongs it; the next run starts elsewhere.
            failed[name] = "skipped, Workday is rate-limiting this run"
            continue
        partial_before = len(PARTIAL)
        blocked = False
        try:
            out.extend(src_workday(spec, state, budget, deadline))
            blocked = len(PARTIAL) > partial_before
        except Exception as exc:
            failed[name] = str(exc)
            blocked = isinstance(exc, WorkdayTimeUp) or getattr(exc, "code", None) == 429
        blocked_in_a_row = blocked_in_a_row + 1 if blocked else 0
        if blocked_in_a_row >= CFG["workday_pacing"]["stop_after_blocked"]:
            WORKDAY_STATS["stopped"] = True
    print(f"workday: {WORKDAY_STATS['requests']} requests, {WORKDAY_STATS['blocked']} rate-limited, "
          f"{len(specs) - len(failed)}/{len(specs)} companies reached, started at {specs[step].rpartition('|')[2]}")
    return out, failed


def workday_facets(api_base, deadline):
    """Find the location filter IDs this company uses for Pune."""
    first = workday_call(post_json, deadline, f"{api_base}/jobs", {"appliedFacets": {}, "limit": 20, "offset": 0, "searchText": "java"})

    # Find this tenant's facet IDs for Pune (facet names differ between tenants).
    facets = {}
    stack = list(first.get("facets", []))
    while stack:
        facet = stack.pop()
        for value in facet.get("values", []):
            if "pune" in (value.get("descriptor") or "").lower() and value.get("id"):
                facets.setdefault(facet.get("facetParameter"), []).append(value["id"])
            if value.get("values"):
                # A nested group carries its own facetParameter (e.g. locationMainGroup -> locations).
                stack.append(dict(value, facetParameter=value.get("facetParameter") or facet.get("facetParameter")))
    return facets


def src_workday(spec, state, budget, deadline=None):
    """spec: 'tenant/wdN/site|Display Name', e.g. 'mastercard/1/CorporateCareers|Mastercard'. Pune roles only."""
    spec, _, display = spec.partition("|")
    full_spec = spec + (f"|{display}" if display else "")
    tenant, num, site = spec.split("/")
    host = f"https://{tenant}.wd{num}.myworkdayjobs.com"
    api_base = f"{host}/wday/cxs/{tenant}/{site}"
    with open(FACETS_PATH, encoding="utf-8") as fh:
        facets = json.load(fh).get(f"{tenant}/{num}/{site}")
    cached = bool(facets)
    if not cached:
        facets = workday_facets(api_base, deadline)
    if not facets:
        return []

    out, max_days = [], CFG["max_age_days"]
    for offset in range(0, 100, 20):
        try:
            page = workday_call(post_json, deadline, f"{api_base}/jobs",
                                {"appliedFacets": facets, "limit": 20, "offset": offset, "searchText": "java"})
        except Exception as exc:
            if not out:
                raise
            PARTIAL.append((f"workday/{full_spec}", str(exc)))  # keep the jobs already read
            return out
        postings = page.get("jobPostings", [])
        if cached and offset == 0 and not postings:
            # No results can also mean the saved location IDs went stale, so look them up again.
            fresh = workday_facets(api_base, deadline)
            if fresh and fresh != facets:
                facets = fresh
                page = workday_call(post_json, deadline, f"{api_base}/jobs",
                                    {"appliedFacets": facets, "limit": 20, "offset": 0, "searchText": "java"})
                postings = page.get("jobPostings", [])
        for item in postings:
            path, title = item.get("externalPath", ""), item.get("title", "")
            jid = f"Workday:{tenant}{path}"
            days = workday_days(item.get("postedOn"))
            if not path or not title_ok(title) or jid in state["seen"]:
                continue
            if days is not None and days > max_days:
                continue
            if budget["left"] <= 0:
                continue
            budget["left"] -= 1
            try:
                info = workday_call(get_json, deadline, f"{api_base}{path}").get("jobPostingInfo", {})
            except urllib.error.HTTPError as exc:
                if exc.code != 429:
                    continue  # this one posting is gone
                PARTIAL.append((f"workday/{full_spec}", str(exc)))
                return out
            except WorkdayTimeUp as exc:
                PARTIAL.append((f"workday/{full_spec}", str(exc)))
                return out
            except Exception:
                continue
            posted = to_epoch(info.get("startDate")) or (NOW - (days or 0) * 86400)
            entry = job("Workday", f"{tenant}{path}", title, display or tenant.title(),
                        "Pune", info.get("externalUrl") or f"{host}/{site}{path}",
                        strip_html(info.get("jobDescription")), posted)
            entry["age_label"] = (item.get("postedOn") or "").replace("Posted ", "").lower()
            out.append(entry)
        if len(postings) < 20:
            break
    return out


def src_smartrecruiters(company, state, budget):
    out = []
    base = f"https://api.smartrecruiters.com/v1/companies/{company}/postings"
    data = get_json(f"{base}?q=java&limit=100")
    for item in data.get("content", []):
        loc = item.get("location") or {}
        text_loc = ", ".join(str(loc.get(k) or "") for k in ("city", "region", "country", "fullLocation"))
        where = classify_location(text_loc, remote=bool(loc.get("remote")))
        title = item.get("name", "")
        jid = f"SmartRecruiters:{company}/{item.get('id')}"
        if not where or not title_ok(title) or jid in state["seen"] or budget["left"] <= 0:
            continue
        budget["left"] -= 1
        try:
            detail = get_json(f"{base}/{item['id']}")
        except Exception:
            continue
        sections = (detail.get("jobAd") or {}).get("sections") or {}
        text = " ".join(strip_html(sec.get("text")) for sec in sections.values() if isinstance(sec, dict))
        company_name = (item.get("company") or {}).get("name") or company
        out.append(job("SmartRecruiters", f"{company}/{item['id']}", title, company_name, where,
                       f"https://jobs.smartrecruiters.com/{company}/{item['id']}", text,
                       to_epoch(item.get("releasedDate"))))
    return out


# ---------------------------------------------------------------- matching
def required_years(text):
    """Highest 'N years' figure in the posting, with the top of its range if given."""
    best = None
    for match in YEARS.finditer(EDUCATION_YEARS.sub(" ", text)):
        low = float(match.group(1))
        high = float(match.group(2)) if match.group(2) else None
        if low > 15 or (high is not None and high < low):
            continue
        if best is None or low > best[0]:
            best = (low, high)
    return best


def evaluate(item):
    """Return (True, details) for a match, else (False, reason)."""
    if not item["where"]:
        return False, "location"
    if not title_ok(item["title"]):
        return False, "title"
    if item["where"].startswith("Remote") and ONLY_ELSEWHERE.search(item["title"]):
        return False, "location"
    # A title that names another primary stack (and not Java) is not a Java role,
    # even if the description lists Java somewhere.
    if TITLE_OTHER_STACK.search(item["title"]) and not TITLE_JAVA.search(item["title"]):
        return False, "other-stack title"
    blob =item["title"] + " " + item["text"]
    has_spring = bool(SPRING.search(blob) or BARE_SPRING.search(blob))
    java_title = bool(TITLE_JAVA.search(item["title"])) and not TITLE_OTHER_STACK.search(item["title"])
    spring_ok = has_spring or (CFG.get("java_title_without_spring") and java_title)
    if not item["trusted_stack"] and not (JAVA.search(blob) and spring_ok):
        return False, "stack"

    exp = CFG["experience"]
    years = required_years(blob)
    if years:
        low, high = years
        # Send any job your experience fits: its minimum is at most job_min_at_most (5.5,
        # a little above your 5.1) and any stated maximum is at least my_years.
        # 3+, 5-10, 4-12, 5.5+ pass; 6+, 6-10, 2-4 do not.
        label = f"{low:g}-{high:g}" if high is not None else f"{low:g}+"
        if low > exp["job_min_at_most"]:
            return False, f"asks {label} years (minimum above {exp['job_min_at_most']:g})"
        if high is not None and high < exp["my_years"]:
            return False, f"asks {label} years (maximum below your {exp['my_years']:g})"
    elif not exp["send_if_not_stated"]:
        return False, "experience not stated"
    elif re.search(r"\blead\b|manager", item["title"], re.I):
        # Lead/manager titles with no stated range usually want more than 5 years.
        return False, "lead/manager title, experience not stated"

    spring_label = "Spring Boot" if has_spring or item["trusted_stack"] else "Spring not stated"
    stack = ["Java", spring_label] + [name for name, rx in EXTRAS if rx.search(blob)]
    exp_label = ""
    if years:
        exp_label = f"{years[0]:g}-{years[1]:g} yrs" if years[1] else f"{years[0]:g}+ yrs"
    else:
        exp_label = "exp. not stated"
    return True, {"stack": stack, "experience": exp_label}


# Company career sites give every opening its own ID, so two openings there with the same
# title are different jobs. Aggregators repost one job under many IDs, so they are not listed.
OWN_IDS = {"Workday", "SmartRecruiters", "Greenhouse", "Lever", "Ashby"}


def dedupe_key(item):
    norm = lambda s: re.sub(r"[^a-z0-9]+", "", s.lower())
    return f"key:{norm(item['company'])}|{norm(item['title'])}|{item['where']}"


def opening(item):
    """Identity of the opening. Workday lists one requisition several times as X, X-1, X-2."""
    if item["source"] in OWN_IDS:
        return re.sub(r"-\d{1,2}$", "", item["id"]) if item["source"] == "Workday" else item["id"]
    return item["source"]


def sent_key(item):
    return f"{dedupe_key(item)}|{opening(item)}"


def is_duplicate(item, sent_keys):
    """True if this opening was sent before, or the same job was sent from another source."""
    base = dedupe_key(item) + "|"
    own = item["source"] in OWN_IDS
    for key in sent_keys:
        if not key.startswith(base):
            continue
        other = key[len(base):]
        if other == opening(item) or not (own and other.startswith(item["source"] + ":")):
            return True
    return False


def ago(posted):
    if not posted:
        return ""
    minutes = max(0, int((NOW - posted) / 60))
    if minutes < 60:
        return f"{minutes}m ago"
    if minutes < 1440:
        return f"{minutes // 60}h ago"
    return f"{minutes // 1440}d ago"


def format_message(item, details):
    lines = [f"🆕 *{item['title']}*"]
    if item["company"]:
        lines.append(f"🏢 {item['company']}")
    lines.append(f"📍 {item['where']} · via {item['source']}")
    lines.append("🧩 " + ", ".join(details["stack"]))
    when = item.get("age_label") or ago(item["posted"])
    meta = " · ".join(part for part in (details["experience"], when) if part)
    if meta:
        lines.append(f"🕒 {meta}")
    lines.append(f"🔗 {item['url']}")
    return "\n".join(lines)


# ---------------------------------------------------------------- delivery
def telegram_html(text):
    """Turn the WhatsApp-style *bold* message into Telegram HTML."""
    escaped = html.escape(text, quote=False)
    return re.sub(r"\*([^*\n]+)\*", r"<b>\1</b>", escaped)


def send_telegram(text):
    token, chat = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
    body = urllib.parse.urlencode({
        "chat_id": chat, "text": telegram_html(text), "parse_mode": "HTML",
        "disable_web_page_preview": "true",
    }).encode()
    req = urllib.request.Request(f"https://api.telegram.org/bot{token}/sendMessage", data=body, headers=UA)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            reply = json.load(resp)
    except urllib.error.HTTPError as exc:
        reply = json.loads(exc.read() or b"{}")
    if not reply.get("ok"):
        raise RuntimeError(f"Telegram rejected the message: {reply.get('description', reply)}")


def send_callmebot(text):
    phone, key = os.environ.get("CALLMEBOT_PHONE"), os.environ.get("CALLMEBOT_APIKEY")
    query = urllib.parse.urlencode({"phone": phone, "text": text, "apikey": key})
    try:
        body = http_get("https://api.callmebot.com/whatsapp.php?" + query, timeout=40)
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"CallMeBot HTTP {exc.code}: {exc.read()[:200]!r}") from None
    reply = body.decode("utf-8", "replace")
    if re.search(r"apikey is invalid|error|not (?:found|valid|registered)", reply, re.I) and \
            "queued" not in reply.lower():
        raise RuntimeError(f"CallMeBot rejected the message: {strip_html(reply)[:200]}")


def channels():
    found = []
    if os.environ.get("TELEGRAM_BOT_TOKEN") and os.environ.get("TELEGRAM_CHAT_ID"):
        found.append(("Telegram", send_telegram))
    if os.environ.get("CALLMEBOT_PHONE") and os.environ.get("CALLMEBOT_APIKEY"):
        found.append(("WhatsApp", send_callmebot))
    return found


def send_alert(text):
    """Send to every configured channel; succeed if at least one delivers."""
    found = channels()
    if not found:
        raise RuntimeError("No delivery channel configured: set TELEGRAM_BOT_TOKEN + TELEGRAM_CHAT_ID "
                           "and/or CALLMEBOT_PHONE + CALLMEBOT_APIKEY")
    errors = []
    for name, fn in found:
        try:
            fn(text)
        except Exception as exc:
            errors.append(f"{name}: {exc}")
    if len(errors) == len(found):
        raise RuntimeError("; ".join(errors))
    for err in errors:
        print(f"channel failed: {err}", file=sys.stderr)


# ---------------------------------------------------------------- state
def load_state():
    try:
        with open(STATE_PATH, encoding="utf-8") as fh:
            state = json.load(fh)
    except (FileNotFoundError, json.JSONDecodeError):
        state = {}
    state.setdefault("seen", {})
    state.setdefault("meta", {})
    if state["seen"] and state["meta"].get("version", 1) < STATE_VERSION:
        # Version 1 hid jobs rejected by since-fixed filter bugs. Forget the rejections so they
        # are checked again, and keep anything recorded in the same run as a sent alert.
        sent_times = {v for k, v in state["seen"].items() if k.startswith("key:")}
        state["seen"] = {k: v for k, v in state["seen"].items()
                         if not k.startswith("key:") and v in sent_times}
    state["meta"]["version"] = STATE_VERSION
    return state


def save_state(state):
    cutoff = NOW - 45 * 86400
    state["seen"] = {k: v for k, v in sorted(state["seen"].items()) if v >= cutoff}
    os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
    temp = STATE_PATH + ".tmp"  # a Mac going to sleep mid-write must not corrupt the file
    with open(temp, "w", encoding="utf-8") as fh:
        json.dump(state, fh, indent=0, sort_keys=True)
        fh.write("\n")
    os.replace(temp, STATE_PATH)


def mark(state, key):
    # Refresh at most once a day so the state file does not change on every run.
    if NOW - state["seen"].get(key, 0) > 86400:
        state["seen"][key] = int(NOW)


# ---------------------------------------------------------------- main
def collect(state, use_workday=True, use_others=True):
    budget = {"left": CFG["max_detail_fetches_per_run"]}
    tasks = [
        ("RemoteOK", src_remoteok), ("Remotive", src_remotive), ("Jobicy", src_jobicy),
        ("Himalayas", src_himalayas), ("WeWorkRemotely", src_wwr),
        ("Adzuna", lambda: src_adzuna(state)),
    ]
    for kind, fn in (("greenhouse", src_greenhouse), ("lever", src_lever), ("ashby", src_ashby),
                     ("smartrecruiters", src_smartrecruiters)):
        for board in CFG.get(kind, []):
            tasks.append((f"{kind}/{board}", lambda fn=fn, board=board: fn(board, state, budget)))

    if not use_others:
        tasks = []
    specs = CFG.get("workday", []) if use_workday and not workday_paused(state) else []
    jobs, failed = [], {}
    PARTIAL.clear()
    with cf.ThreadPoolExecutor(max_workers=12) as pool:
        workday = pool.submit(run_workday, state, budget) if specs else None
        futures = {pool.submit(fn): name for name, fn in tasks}
        for future in cf.as_completed(futures):
            name = futures[future]
            try:
                jobs.extend(future.result())
            except Exception as exc:
                failed[name] = str(exc)
        workday_jobs, workday_failed = workday.result() if workday else ([], {})
    jobs.extend(workday_jobs)
    failed.update(workday_failed)
    if specs:
        update_workday_pause(state)
    names = [name for name, _ in tasks] + [f"workday/{spec}" for spec in specs]
    for name, problem in PARTIAL:
        print(f"source incomplete: {name}: {problem}", file=sys.stderr)
    return jobs, failed, names


def known_sources():
    boards = {f"{kind}/{b}" for kind in ("greenhouse", "lever", "ashby", "smartrecruiters", "workday")
              for b in CFG.get(kind, [])}
    return boards | {"RemoteOK", "Remotive", "Jobicy", "Himalayas", "WeWorkRemotely", "Adzuna"}


def update_health(state, failed, names):
    """Track how long each source has failed without a break; return a warning when due."""
    cfg, old, health, due = CFG["health"], dict(state["meta"].get("health", {})), {}, []
    for name in names:
        if name not in failed:
            old.pop(name, None)
            continue
        entry = dict(old.get(name) or {"since": int(NOW), "runs": 0, "warned": 0})
        # Stop counting once the threshold is reached so the state file settles.
        entry["runs"] = min(entry["runs"] + 1, cfg["min_failed_runs"])
        if (NOW - entry["since"] >= cfg["warn_after_hours"] * 3600
                and entry["runs"] >= cfg["min_failed_runs"]
                and NOW - entry["warned"] >= cfg["repeat_days"] * 86400):
            due.append(name)
        health[name] = entry
    unchecked = {k: v for k, v in old.items() if k not in names and k in known_sources()}
    state["meta"]["health"] = {**unchecked, **health}
    if not due:
        return None, []
    lines = [f"⚠️ *{len(due)} job source(s) keep failing*"]
    for name in due[:15]:
        hours = int((NOW - health[name]["since"]) / 3600)
        lines.append(f"• {name.rpartition('|')[2]}: {failed[name][:80]} ({hours}h)")
    return "\n".join(lines), due


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dry-run", action="store_true", help="print matches; send and save nothing")
    parser.add_argument("--test-message", action="store_true", help="send one test WhatsApp message and exit")
    parser.add_argument("--verbose", action="store_true", help="show why each new job was rejected")
    parser.add_argument("--max-age-days", type=float, help="override max_age_days from config.json")
    which = parser.add_mutually_exclusive_group()
    which.add_argument("--only-workday", action="store_true", help="check only Workday (the Mac job)")
    which.add_argument("--skip-workday", action="store_true", help="check everything else (the GitHub job)")
    args = parser.parse_args()
    if args.max_age_days:
        CFG["max_age_days"] = args.max_age_days

    if args.test_message:
        send_alert("✅ *Job alerts are connected.* New Java + Spring Boot roles will arrive here.")
        print("Test message sent via: " + ", ".join(name for name, _ in channels()))
        return 0

    state = load_state()
    jobs, failed, names = collect(state, not args.skip_workday, not args.only_workday)
    source_count = len(names)
    max_age = CFG["max_age_days"] * 86400

    queue, reasons = [], {}
    sent_keys = {k for k in state["seen"] if k.startswith("key:")}
    for item in jobs:
        if item["id"] in state["seen"] or is_duplicate(item, sent_keys):
            mark(state, item["id"])
            continue
        ok, info = evaluate(item)
        if ok and item["posted"] and NOW - item["posted"] > max_age:
            ok, info = False, "too old"
        if not ok:
            reasons[info.split(" ")[0]] = reasons.get(info.split(" ")[0], 0) + 1
            if args.verbose:
                print(f"  skip [{info}] {item['source']}: {item['title']} @ {item['company']}")
            mark(state, item["id"])
            continue
        if is_duplicate(item, {sent_key(q[0]) for q in queue}):
            mark(state, item["id"])
            continue
        queue.append((item, info))

    # Pune first (newest first), then remote: India before Global before APAC.
    remote_rank = {"Remote (India)": 0, "Remote (Global)": 1, "Remote (APAC)": 2}
    pune = sorted((p for p in queue if p[0]["where"] == "Pune"),
                  key=lambda p: p[0]["posted"] or 0, reverse=True)
    remote = sorted((p for p in queue if p[0]["where"] != "Pune"),
                    key=lambda p: (remote_rank.get(p[0]["where"], 9), -(p[0]["posted"] or 0)))

    mix = CFG["mix"]
    window = mix["window_days"] * 86400
    log = [entry for entry in state["meta"].get("sent_log", []) if NOW - entry[0] < window]
    counts = {"pune": sum(1 for e in log if e[1] == "pune"), "remote": sum(1 for e in log if e[1] == "remote")}
    remote_today = sum(1 for e in log if e[1] == "remote" and NOW - e[0] < 86400)

    def remote_allowed():
        """Keep remote at or under (1 - pune_share) of alerts over the window,
        but let a few through each day so remote never goes completely silent."""
        if mix.get("pune_share") is None:  # no Pune/remote quota
            return True
        if remote_today < mix["remote_min_per_day"]:
            return True
        total = counts["pune"] + counts["remote"] + 1
        return (counts["remote"] + 1) / total <= 1 - mix["pune_share"]

    cap = CFG["max_messages_per_run"]
    plan, held_remote = list(pune[:cap]), 0
    for pair in remote:
        if len(plan) >= cap:
            break
        if remote_allowed():
            plan.append(pair)
            counts["remote"] += 1
            remote_today += 1
        else:
            held_remote += 1  # not marked seen, so it is reconsidered next run while still fresh
    counts["pune"] += sum(1 for p in plan if p[0]["where"] == "Pune")

    sent, send_failed = 0, False
    for item, info in plan:
        message = format_message(item, info)
        if args.dry_run:
            print("\n" + message)
        else:
            try:
                send_alert(message)
            except Exception as exc:
                print(f"send failed, will retry next run: {exc}", file=sys.stderr)
                send_failed = True
                break
            time.sleep(2)
        state["seen"][item["id"]] = int(NOW)
        state["seen"][sent_key(item)] = int(NOW)
        log.append([int(NOW), "pune" if item["where"] == "Pune" else "remote"])
        sent += 1
    state["meta"]["sent_log"] = log

    print(f"\nsources: {source_count - len(failed)}/{source_count} ok | fetched: {len(jobs)} | "
          f"new matches: {len(queue)} | {'would send' if args.dry_run else 'sent'}: {sent} | "
          f"held for next run: {max(0, len(queue) - sent)} (remote over quota: {held_remote})\n"
          f"matches by place: Pune={len(pune)} remote={len(remote)} | "
          f"last {mix['window_days']}d sent: Pune={counts['pune'] - sum(1 for p in plan[sent:] if p[0]['where'] == 'Pune')} "
          f"remote={sum(1 for e in log if e[1] == 'remote')}")
    if reasons:
        print("rejected (new only): " + ", ".join(f"{k}={v}" for k, v in sorted(reasons.items())))
    for name, problem in failed.items():
        print(f"source failed: {name}: {problem}", file=sys.stderr)

    warning, due = update_health(state, {**dict(PARTIAL), **failed}, names)
    if warning and args.dry_run:
        print("\n" + warning)
    elif warning:
        try:
            send_alert(warning)
            for name in due:
                state["meta"]["health"][name]["warned"] = int(NOW)
        except Exception as exc:
            print(f"warning not sent: {exc}", file=sys.stderr)
            send_failed = True

    if not args.dry_run:
        save_state(state)
    # A red run makes GitHub email you when nothing can be delivered.
    return 1 if send_failed else 0


if __name__ == "__main__":
    sys.exit(main())
