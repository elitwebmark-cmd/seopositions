"""DataForSEO — Google Ads Search Volume API + SERP (Google Organic) API."""
import os, base64, json, httpx, asyncio
from urllib.parse import urlparse
from db import tx, query, one

LOGIN = os.environ.get("DATAFORSEO_LOGIN", "")
PASSWORD = os.environ.get("DATAFORSEO_PASSWORD", "")
API = "https://api.dataforseo.com/v3/keywords_data/google_ads/search_volume/live"
SERP_API = "https://api.dataforseo.com/v3/serp/google/organic/live/advanced"
LOCATIONS_API = "https://api.dataforseo.com/v3/serp/google/locations"

# Ukraine location
LOCATION_CODE = int(os.environ.get("DATAFORSEO_LOCATION", "2804"))

# Map our project.hl → DataForSEO language_code
LANG_MAP = {"uk": "uk", "ru": "ru", "en": "en", "pl": "pl", "de": "de"}

# Map common UA_LOCATIONS → DataForSEO location_code (Google Geo Targets)
# Codes checked against DataForSEO /v3/serp/google/locations
UA_LOCATION_CODES = {
    "Ukraine": 2804,
    "Kyiv, Kyiv city, Ukraine": 1012852,
    "Kharkiv, Kharkiv Oblast, Ukraine": 1012809,
    "Odesa, Odesa Oblast, Ukraine": 1012903,
    "Dnipro, Dnipropetrovsk Oblast, Ukraine": 1012707,
    "Lviv, Lviv Oblast, Ukraine": 1012875,
    "Zaporizhzhia, Zaporizhzhia Oblast, Ukraine": 1012946,
    "Kryvyi Rih, Dnipropetrovsk Oblast, Ukraine": 1012870,
    "Mykolaiv, Mykolaiv Oblast, Ukraine": 1012885,
    "Mariupol, Donetsk Oblast, Ukraine": 1012879,
    "Vinnytsia, Vinnytsia Oblast, Ukraine": 1012934,
    "Kherson, Kherson Oblast, Ukraine": 1012810,
    "Chernihiv, Chernihiv Oblast, Ukraine": 1012697,
    "Poltava, Poltava Oblast, Ukraine": 1012910,
    "Cherkasy, Cherkasy Oblast, Ukraine": 1012696,
    "Khmelnytskyi, Khmelnytskyi Oblast, Ukraine": 1012813,
    "Chernivtsi, Chernivtsi Oblast, Ukraine": 1012698,
    "Zhytomyr, Zhytomyr Oblast, Ukraine": 1012950,
    "Sumy, Sumy Oblast, Ukraine": 1012921,
    "Rivne, Rivne Oblast, Ukraine": 1012915,
    "Ivano-Frankivsk, Ivano-Frankivsk Oblast, Ukraine": 1012783,
    "Kropyvnytskyi, Kirovohrad Oblast, Ukraine": 1012869,
    "Ternopil, Ternopil Oblast, Ukraine": 1012928,
    "Lutsk, Volyn Oblast, Ukraine": 1012876,
    "Uzhhorod, Zakarpattia Oblast, Ukraine": 1012932,
    "Donetsk, Donetsk Oblast, Ukraine": 1012715,
    "Luhansk, Luhansk Oblast, Ukraine": 1012874,
    "Sevastopol, Sevastopol city, Ukraine": 1012916,
    "Simferopol, Autonomous Republic of Crimea, Ukraine": 1012917,
}

def location_to_code(location: str) -> int:
    """Translate our human-readable location → DataForSEO location_code."""
    if not location:
        return LOCATION_CODE
    # Exact match in map
    if location in UA_LOCATION_CODES:
        return UA_LOCATION_CODES[location]
    # Fallback: country-wide Ukraine
    return LOCATION_CODE

def _auth_header():
    tok = base64.b64encode(f"{LOGIN}:{PASSWORD}".encode()).decode()
    return {"Authorization": f"Basic {tok}", "Content-Type": "application/json"}


async def fetch_volumes(keywords, language="uk", location_code=None):
    """Return dict keyword -> volume (int or None)."""
    if not LOGIN or not PASSWORD:
        raise RuntimeError("DATAFORSEO_LOGIN / DATAFORSEO_PASSWORD not set")
    if not keywords:
        return {}
    loc = location_code or LOCATION_CODE
    out = {}
    # DataForSEO limit: 1000 keywords per task
    async with httpx.AsyncClient(timeout=120) as client:
        for i in range(0, len(keywords), 700):
            chunk = keywords[i:i+700]
            body = [{"keywords": chunk, "location_code": loc, "language_code": language}]
            r = await client.post(API, headers=_auth_header(), json=body)
            r.raise_for_status()
            data = r.json()
            tasks = data.get("tasks", []) or []
            for t in tasks:
                for row in (t.get("result") or []):
                    kw = (row.get("keyword") or "").strip().lower()
                    vol = row.get("search_volume")
                    if kw:
                        out[kw] = vol
    return out


async def refresh_project_volumes(project_id):
    """Fetch volume for all keywords in project, update db."""
    proj = one("SELECT * FROM projects WHERE id=?", (project_id,))
    if not proj:
        raise ValueError("project not found")
    kws = query("SELECT id, keyword FROM keywords WHERE project_id=? AND active=1", (project_id,))
    if not kws:
        return 0
    keywords = [k["keyword"] for k in kws]
    # Use project's hl for language
    lang = proj["hl"] or "uk"
    volumes = await fetch_volumes(keywords, language=lang)
    updated = 0
    with tx() as c:
        for k in kws:
            v = volumes.get(k["keyword"].lower())
            if v is not None:
                c.execute("UPDATE keywords SET volume=? WHERE id=?", (v, k["id"]))
                updated += 1
    return updated


async def refresh_keyword_volume(keyword_id):
    """Refresh volume for a single keyword."""
    k = one("SELECT k.id, k.keyword, p.hl FROM keywords k JOIN projects p ON p.id=k.project_id WHERE k.id=?", (keyword_id,))
    if not k:
        return None
    volumes = await fetch_volumes([k["keyword"]], language=k["hl"] or "uk")
    v = volumes.get(k["keyword"].lower())
    if v is not None:
        with tx() as c:
            c.execute("UPDATE keywords SET volume=? WHERE id=?", (v, keyword_id))
    return v


# ================= SERP tracking =================

def _domain_of(url: str) -> str:
    try:
        d = urlparse(url).netloc.lower()
        return d[4:] if d.startswith("www.") else d
    except Exception:
        return ""


def _norm_domain(d: str) -> str:
    d = (d or "").lower().strip()
    if d.startswith("http"):
        try: d = urlparse(d).netloc
        except Exception: pass
    return d[4:] if d.startswith("www.") else d


def _matches(result_url: str, target_domain: str) -> bool:
    td = _norm_domain(target_domain)
    rd = _domain_of(result_url)
    return rd == td or rd.endswith("." + td)


def _item_real_domain(it: dict) -> str:
    """Extract the real target domain from a DataForSEO organic item.
    When the SERP is scraped through Google's redirect, `domain` and `url` point to
    google.com — but `breadcrumb` (e.g. 'https://elit-web.ua › katalog') and
    `website_name` (e.g. 'Elit-Web.ua') keep the real destination."""
    # 1. breadcrumb: "https://elit-web.ua › katalog-shin" — first space-separated token
    br = (it.get("breadcrumb") or "").strip()
    if br:
        first = br.split()[0]  # "https://elit-web.ua"
        d = _norm_domain(first)
        if d and d != "google.com" and "." in d:
            return d
    # 2. website_name: often already a domain like "Elit-Web.ua"
    wn = (it.get("website_name") or "").strip().lower()
    if wn and "." in wn and " " not in wn:
        return _norm_domain(wn)
    # 3. domain field — only trust it if it's not the google wrapper
    d = _norm_domain(it.get("domain") or "")
    if d and d != "google.com":
        return d
    # 4. url — only if not google-wrapped
    u = it.get("url") or ""
    if "google.com/goto" not in u:
        return _domain_of(u)
    return ""


def _matches_item(it: dict, target_domain: str) -> bool:
    td = _norm_domain(target_domain)
    if not td:
        return False
    rd = _item_real_domain(it)
    return rd == td or (rd and rd.endswith("." + td))


async def _serp_one(client: httpx.AsyncClient, keyword: str, project: dict):
    """One live SERP request. Returns (parsed response dict, debug dict)."""
    language = LANG_MAP.get((project.get("hl") or "uk").lower(), "uk")
    loc_code = location_to_code(project.get("location") or "Ukraine")
    body = [{
        "keyword": keyword,
        "language_code": language,
        "location_code": loc_code,
        "device": (project.get("device") or "desktop").lower(),
        "os": "windows" if (project.get("device") or "desktop").lower() == "desktop" else "android",
        "depth": 100,
    }]
    r = await client.post(SERP_API, headers=_auth_header(), json=body, timeout=90)
    r.raise_for_status()
    data = r.json()
    dbg = {
        "sent_location_code": loc_code,
        "sent_language_code": language,
        "sent_device": body[0]["device"],
        "api_status_code": data.get("status_code"),
        "api_status_message": data.get("status_message"),
    }
    tasks = data.get("tasks") or []
    if tasks:
        t0 = tasks[0] or {}
        dbg["task_status_code"] = t0.get("status_code")
        dbg["task_status_message"] = t0.get("status_message")
        res0 = (t0.get("result") or [{}])[0] or {}
        dbg["items_count"] = res0.get("items_count")
        dbg["se_results_count"] = res0.get("se_results_count")
        dbg["item_types"] = res0.get("item_types")
    return data, dbg


def _find_position(serp_response: dict, target_domain: str):
    """Walk DataForSEO SERP result → find first organic hit matching our domain.

    We prefer `rank_group` (position among organic only) over `rank_absolute` (position
    counting ads, featured snippets, PAA, map pack, images, etc.) so numbers are
    comparable to Serper's organic position.

    Returns (pos, url, title, diag) where diag is a dict with debug info:
        organic_count, first_organic_domains, matched (bool)
    """
    tasks = (serp_response or {}).get("tasks", []) or []
    organic_domains_seen = []
    organic_count = 0
    found = None
    for t in tasks:
        for res in (t.get("result") or []):
            items = res.get("items") or []
            for it in items:
                if it.get("type") != "organic":
                    continue
                organic_count += 1
                if len(organic_domains_seen) < 5:
                    organic_domains_seen.append(_item_real_domain(it) or it.get("domain") or "")
                if found is None and _matches_item(it, target_domain):
                    pos = it.get("rank_group") or it.get("rank_absolute")
                    # Prefer breadcrumb URL (real page) over google-wrapped url
                    br = (it.get("breadcrumb") or "").split()[0] if it.get("breadcrumb") else ""
                    real_url = br or it.get("url") or ""
                    found = (pos, real_url, it.get("title") or "")
    diag = {"organic_count": organic_count, "first_organic_domains": organic_domains_seen, "matched": found is not None}
    if found:
        return found[0], found[1], found[2], diag
    return None, None, None, diag


def _organic_preview(serp_response: dict, limit: int = 20):
    """Extract top-N organic items (shape close to serper's) for storage."""
    out = []
    tasks = (serp_response or {}).get("tasks", []) or []
    for t in tasks:
        for res in (t.get("result") or []):
            for it in (res.get("items") or []):
                if it.get("type") != "organic":
                    continue
                br = (it.get("breadcrumb") or "").split()[0] if it.get("breadcrumb") else ""
                out.append({
                    "link": br or it.get("url"),
                    "domain": _item_real_domain(it) or it.get("domain"),
                    "title": it.get("title"),
                    "position": it.get("rank_group") or it.get("rank_absolute"),
                })
                if len(out) >= limit:
                    return out
    return out


async def run_batch(keywords, project, concurrency: int = 4, on_progress=None):
    """keywords: list of (kw_id, keyword). project dict: domain, gl, hl, location, device.
    on_progress(): optional callback invoked after each keyword finishes (success or error).

    Returns list of (kw_id, position, url, title, raw_json) — same shape as serper.run_batch,
    so the runner can treat providers interchangeably."""
    if not LOGIN or not PASSWORD:
        raise RuntimeError("DATAFORSEO_LOGIN / DATAFORSEO_PASSWORD not set")
    sem = asyncio.Semaphore(concurrency)
    out = []
    async with httpx.AsyncClient() as client:
        async def task(kw_id, kw):
            async with sem:
                try:
                    serp, dbg = await _serp_one(client, kw, project)
                    pos, url, title, diag = _find_position(serp, project["domain"])
                    # Grab raw first 3 organic items to inspect what fields DataForSEO actually returns
                    raw_items = []
                    for t in (serp.get("tasks") or []):
                        for res in (t.get("result") or []):
                            for it in (res.get("items") or []):
                                if it.get("type") == "organic" and len(raw_items) < 3:
                                    raw_items.append(it)
                    raw = json.dumps({
                        "organic": _organic_preview(serp),
                        "raw_first_items": raw_items,
                        "request": dbg,
                        "diag": diag,
                        "target_domain": project["domain"],
                    }, ensure_ascii=False)
                    out.append((kw_id, pos, url, title, raw))
                except Exception as e:
                    out.append((kw_id, None, None, f"ERR: {e}", None))
                finally:
                    if on_progress:
                        try: on_progress()
                        except Exception: pass
        await asyncio.gather(*[task(k[0], k[1]) for k in keywords])
    return out
