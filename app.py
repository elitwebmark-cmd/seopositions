"""FastAPI entry — admin + dashboard."""
import os, json, secrets, io, csv
from datetime import datetime
from typing import Optional
from zoneinfo import ZoneInfo
from fastapi import FastAPI, Request, Form, HTTPException, Depends, BackgroundTasks, UploadFile, File
from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
import asyncio as _asyncio
import db, runner, tgbot, dataforseo

ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "change-me")
SECRET_KEY = os.environ.get("SECRET_KEY", secrets.token_hex(32))

# Timezone — tolerant to legacy spelling and missing env
TZ_NAME = os.environ.get("TZ", "Europe/Kyiv")
if TZ_NAME == "Europe/Kiev":
    TZ_NAME = "Europe/Kyiv"
try:
    TZ = ZoneInfo(TZ_NAME)
except Exception:
    TZ = ZoneInfo("UTC")

app = FastAPI(title="Rank Tracker")
app.add_middleware(SessionMiddleware, secret_key=SECRET_KEY, max_age=60*60*24*30)
app.mount("/static", StaticFiles(directory="static"), name="static")
templates = Jinja2Templates(directory="templates")

scheduler = AsyncIOScheduler(timezone=TZ)

# ------------ auth ------------
def require_auth(request: Request):
    if not request.session.get("admin"):
        raise HTTPException(303, headers={"Location": "/login"})
    return True

# ------------ startup ------------
@app.on_event("startup")
async def startup():
    db.init_db()
    # Clean up stale 'running' snapshots (left behind by a previous process crash/restart).
    # Their async tasks are gone — mark them as error so UI doesn't spin forever.
    db.execute(
        "UPDATE snapshots SET status='error', error='interrupted (process restart)', finished_at=datetime('now') WHERE status='running'"
    )
    load_schedules()
    scheduler.start()
    _asyncio.create_task(tgbot.poll_loop())

def load_schedules():
    for p in db.query("SELECT id, schedule_cron FROM projects WHERE active=1 AND schedule_cron!=''"):
        try:
            tr = CronTrigger.from_crontab(p["schedule_cron"])
            scheduler.add_job(runner.run_snapshot, tr, args=[p["id"]], id=f"proj_{p['id']}", replace_existing=True)
        except Exception as e:
            print(f"schedule err proj {p['id']}: {e}")

# ------------ auth routes ------------
@app.get("/login", response_class=HTMLResponse)
async def login_get(request: Request):
    return templates.TemplateResponse("login.html", {"request": request, "err": None})

@app.post("/login")
async def login_post(request: Request, password: str = Form(...)):
    if password == ADMIN_PASSWORD:
        request.session["admin"] = True
        return RedirectResponse("/", 303)
    return templates.TemplateResponse("login.html", {"request": request, "err": "Невірний пароль"})

@app.get("/logout")
async def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/login", 303)

# ------------ dashboard ------------
@app.get("/", response_class=HTMLResponse)
async def dashboard(request: Request, project_id: Optional[int] = None):
    require_auth(request)
    projects = db.query("SELECT * FROM projects ORDER BY name")
    if not projects:
        return RedirectResponse("/admin", 303)
    pid = project_id or projects[0]["id"]
    project = db.one("SELECT * FROM projects WHERE id=?", (pid,))
    snaps = db.query("SELECT * FROM snapshots WHERE project_id=? AND status='done' ORDER BY started_at DESC LIMIT 60", (pid,))
    return templates.TemplateResponse("dashboard.html", {
        "request": request, "projects": projects, "project": project, "snaps": snaps,
    })

# ------------ API: dashboard data ------------
def _int_or_none(v):
    try: return int(v) if v not in (None, "", "None") else None
    except: return None

@app.get("/api/project/{pid}/data")
async def api_data(pid: int, request: Request, target: Optional[str] = None, snapshot: Optional[str] = None, compare: Optional[str] = None):
    require_auth(request)
    target = _int_or_none(target); snapshot = _int_or_none(snapshot); compare = _int_or_none(compare)
    targets = db.query("SELECT * FROM targets WHERE project_id=? AND active=1 ORDER BY id", (pid,))
    if not targets:
        return {"keywords": [], "snapshots": [], "history": [], "targets": [], "current_target": None, "current_snap": None, "compare_snap": None}
    tgt_id = target or targets[0]["id"]
    latest = db.one("SELECT id, started_at FROM snapshots WHERE project_id=? AND status='done' ORDER BY started_at DESC LIMIT 1", (pid,))
    snap_id = snapshot or (latest["id"] if latest else None)
    if not snap_id:
        return {"keywords": [], "snapshots": [], "history": [], "targets": targets, "current_target": tgt_id, "current_snap": None, "compare_snap": None}
    rows = db.query("""
        SELECT k.id, k.keyword, k.tag, k.volume, r.position, r.url, r.title
        FROM keywords k
        LEFT JOIN rankings r ON r.keyword_id=k.id AND r.snapshot_id=? AND r.target_id=?
        WHERE k.project_id=? AND k.active=1
        ORDER BY (CASE WHEN r.position IS NULL THEN 999 ELSE r.position END), k.keyword
    """, (snap_id, tgt_id, pid))
    compare_data = {}
    if compare:
        for r in db.query("SELECT keyword_id, position FROM rankings WHERE snapshot_id=? AND target_id=?", (compare, tgt_id)):
            compare_data[r["keyword_id"]] = r["position"]
    for r in rows:
        r["prev_position"] = compare_data.get(r["id"])
        if r["position"] and r["prev_position"]:
            r["delta"] = r["prev_position"] - r["position"]
        else:
            r["delta"] = None
    history = db.query("""
        SELECT s.id snap_id, s.started_at,
          SUM(CASE WHEN r.position BETWEEN 1 AND 3 THEN 1 ELSE 0 END) t3,
          SUM(CASE WHEN r.position BETWEEN 1 AND 10 THEN 1 ELSE 0 END) t10,
          SUM(CASE WHEN r.position BETWEEN 1 AND 20 THEN 1 ELSE 0 END) t20,
          SUM(CASE WHEN r.position BETWEEN 1 AND 50 THEN 1 ELSE 0 END) t50,
          SUM(CASE WHEN r.position BETWEEN 1 AND 100 THEN 1 ELSE 0 END) t100,
          COUNT(DISTINCT r.keyword_id) tracked,
          AVG(CASE WHEN r.position IS NOT NULL THEN r.position END) avg_pos
        FROM snapshots s LEFT JOIN rankings r ON r.snapshot_id=s.id AND r.target_id=?
        WHERE s.project_id=? AND s.status='done'
        GROUP BY s.id ORDER BY s.started_at
    """, (tgt_id, pid))
    snaps = db.query("""
        SELECT s.id, s.started_at,
          (SELECT r.provider FROM rankings r WHERE r.snapshot_id=s.id LIMIT 1) provider
        FROM snapshots s
        WHERE s.project_id=? AND s.status='done'
        ORDER BY s.started_at DESC
    """, (pid,))
    return {"keywords": rows, "snapshots": snaps, "history": history, "targets": targets, "current_target": tgt_id, "current_snap": snap_id, "compare_snap": compare}

# ------------ keyword history for chart ------------
@app.get("/api/keyword/{kid}/history")
async def kw_history(kid: int, request: Request, target: Optional[str] = None):
    require_auth(request)
    target = _int_or_none(target)
    if target:
        return db.query("""
            SELECT s.started_at, r.position, r.url
            FROM rankings r JOIN snapshots s ON s.id=r.snapshot_id
            WHERE r.keyword_id=? AND r.target_id=? AND s.status='done' ORDER BY s.started_at
        """, (kid, target))
    return db.query("""
        SELECT s.started_at, r.position, r.url
        FROM rankings r JOIN snapshots s ON s.id=r.snapshot_id
        WHERE r.keyword_id=? AND s.status='done' ORDER BY s.started_at
    """, (kid,))

# ------------ targets CRUD ------------
@app.post("/admin/project/{pid}/target/new")
async def target_new(pid: int, request: Request, location: str = Form(...), hl: str = Form("uk"), label: str = Form("")):
    require_auth(request)
    lbl = label.strip() or location.split(",")[0]
    try:
        db.execute("INSERT INTO targets(project_id, location, hl, label) VALUES (?,?,?,?)", (pid, location, hl, lbl))
    except Exception: pass
    return RedirectResponse(f"/admin/project/{pid}", 303)

@app.post("/admin/target/{tid}/delete")
async def target_del(tid: int, request: Request):
    require_auth(request)
    t = db.one("SELECT project_id FROM targets WHERE id=?", (tid,))
    db.execute("DELETE FROM targets WHERE id=?", (tid,))
    return RedirectResponse(f"/admin/project/{t['project_id']}", 303)

# ------------ admin ------------
@app.get("/admin", response_class=HTMLResponse)
async def admin_view(request: Request):
    require_auth(request)
    projects = db.query("SELECT * FROM projects ORDER BY created_at DESC")
    whitelist = db.query("SELECT * FROM tg_whitelist ORDER BY created_at DESC")
    subs = db.query("""SELECT s.*, p.name project_name FROM tg_subscribers s
                       JOIN projects p ON p.id=s.project_id ORDER BY s.created_at DESC""")
    return templates.TemplateResponse("admin.html", {
        "request": request, "projects": projects,
        "UA_LOCATIONS": db.UA_LOCATIONS, "LANGUAGES": db.LANGUAGES,
        "whitelist": whitelist, "subs": subs,
    })

@app.post("/admin/tg/whitelist/add")
async def tg_wl_add(request: Request, username: str = Form(""), chat_id: str = Form(""), display_name: str = Form("")):
    require_auth(request)
    username = username.strip().lstrip("@")
    try: cid = int(chat_id) if chat_id.strip() else None
    except: cid = None
    if not username and not cid:
        return RedirectResponse("/admin", 303)
    db.execute("INSERT INTO tg_whitelist(username, chat_id, display_name) VALUES (?,?,?)",
               (username, cid, display_name.strip()))
    return RedirectResponse("/admin", 303)

@app.post("/admin/tg/whitelist/{wid}/delete")
async def tg_wl_del(wid: int, request: Request):
    require_auth(request)
    db.execute("DELETE FROM tg_whitelist WHERE id=?", (wid,))
    return RedirectResponse("/admin", 303)

@app.post("/admin/tg/sub/{sid}/delete")
async def tg_sub_del(sid: int, request: Request):
    require_auth(request)
    db.execute("DELETE FROM tg_subscribers WHERE id=?", (sid,))
    return RedirectResponse("/admin", 303)

@app.get("/admin/project/{pid}", response_class=HTMLResponse)
async def admin_project(pid: int, request: Request):
    require_auth(request)
    project = db.one("SELECT * FROM projects WHERE id=?", (pid,))
    if not project:
        raise HTTPException(404)
    kws = db.query("SELECT * FROM keywords WHERE project_id=? ORDER BY keyword", (pid,))
    snaps = db.query("SELECT * FROM snapshots WHERE project_id=? ORDER BY started_at DESC LIMIT 20", (pid,))
    tgts = db.query("SELECT * FROM targets WHERE project_id=? ORDER BY id", (pid,))
    return templates.TemplateResponse("project.html", {
        "request": request, "project": project, "keywords": kws, "snapshots": snaps,
        "targets": tgts, "UA_LOCATIONS": db.UA_LOCATIONS, "LANGUAGES": db.LANGUAGES,
    })

@app.post("/admin/project/new")
async def project_new(request: Request, name: str = Form(...), domain: str = Form(...),
                      gl: str = Form("ua"), hl: str = Form("uk"), location: str = Form("Ukraine"),
                      device: str = Form("desktop"), schedule_cron: str = Form("0 6 * * *"),
                      provider: str = Form("serper")):
    require_auth(request)
    provider = provider if provider in ("serper", "dataforseo") else "serper"
    pid = db.execute(
        "INSERT INTO projects(name,domain,gl,hl,location,device,schedule_cron,provider) VALUES (?,?,?,?,?,?,?,?)",
        (name, domain, gl, hl, location, device, schedule_cron, provider),
    )
    # auto-create first target from the project's location/hl
    lbl = (location or "Ukraine").split(",")[0]
    db.execute("INSERT INTO targets(project_id, location, hl, label) VALUES (?,?,?,?)", (pid, location, hl, lbl))
    load_schedules()
    return RedirectResponse(f"/admin/project/{pid}", 303)

@app.post("/admin/project/{pid}/update")
async def project_update(pid: int, request: Request, name: str = Form(...), domain: str = Form(...),
                          gl: str = Form("ua"), hl: str = Form("uk"), location: str = Form("Ukraine"),
                          device: str = Form("desktop"), schedule_cron: str = Form(""),
                          provider: str = Form("serper"), active: int = Form(1)):
    require_auth(request)
    provider = provider if provider in ("serper", "dataforseo") else "serper"
    db.execute("""UPDATE projects SET name=?, domain=?, gl=?, hl=?, location=?, device=?, schedule_cron=?, provider=?, active=? WHERE id=?""",
               (name, domain, gl, hl, location, device, schedule_cron, provider, active, pid))
    try: scheduler.remove_job(f"proj_{pid}")
    except: pass
    load_schedules()
    return RedirectResponse(f"/admin/project/{pid}", 303)

@app.post("/admin/project/{pid}/delete")
async def project_delete(pid: int, request: Request):
    require_auth(request)
    db.execute("DELETE FROM projects WHERE id=?", (pid,))
    try: scheduler.remove_job(f"proj_{pid}")
    except: pass
    return RedirectResponse("/admin", 303)

@app.post("/admin/project/{pid}/keywords")
async def kw_bulk(pid: int, request: Request, bg: BackgroundTasks, keywords: str = Form(...), tag: str = Form("")):
    require_auth(request)
    seen = set()
    added_ids = []
    for line in keywords.splitlines():
        kw = line.strip()
        if not kw or kw in seen: continue
        seen.add(kw)
        try:
            new_id = db.execute("INSERT INTO keywords(project_id, keyword, tag) VALUES (?,?,?)", (pid, kw, tag))
            added_ids.append(new_id)
        except Exception: pass
    # Fire-and-forget volume fetch for the project (updates all 0-volume ones)
    async def _refresh():
        try:
            await dataforseo.refresh_project_volumes(pid)
        except Exception as e:
            print(f"vol fetch err: {e}")
    bg.add_task(_refresh)
    return RedirectResponse(f"/admin/project/{pid}", 303)

@app.post("/admin/project/{pid}/refresh-volumes")
async def refresh_vols(pid: int, request: Request, bg: BackgroundTasks):
    require_auth(request)
    async def _wrap():
        try: await dataforseo.refresh_project_volumes(pid)
        except Exception as e: print("vol err", e)
    bg.add_task(_wrap)
    return RedirectResponse(f"/admin/project/{pid}", 303)


def _parse_keywords_file(filename: str, raw: bytes):
    """Parse uploaded keywords file. Supports .xlsx, .xls, .csv, .txt.

    Returns list of (keyword, tag) tuples. Keyword = column 1, tag = column 2 (optional).
    Header row is auto-detected and skipped (if first row's col-1 == 'keyword'/'запит'/'key'/'ключ').
    """
    name = (filename or "").lower().strip()
    rows: list[list[str]] = []
    if name.endswith((".xlsx", ".xlsm", ".xltx")):
        import openpyxl
        wb = openpyxl.load_workbook(io.BytesIO(raw), data_only=True, read_only=True)
        ws = wb.active
        for r in ws.iter_rows(values_only=True):
            rows.append(["" if v is None else str(v) for v in r])
    elif name.endswith(".csv") or name.endswith(".txt"):
        # Try utf-8 then fall back to cp1251
        for enc in ("utf-8-sig", "utf-8", "cp1251"):
            try:
                text = raw.decode(enc)
                break
            except UnicodeDecodeError:
                continue
        else:
            text = raw.decode("utf-8", errors="replace")
        # Sniff delimiter (comma / semicolon / tab)
        sample = text[:4096]
        try:
            dialect = csv.Sniffer().sniff(sample, delimiters=",;\t")
        except csv.Error:
            class _D(csv.excel):
                delimiter = ","
            dialect = _D
        for r in csv.reader(io.StringIO(text), dialect=dialect):
            rows.append([c.strip() for c in r])
    else:
        raise HTTPException(400, "Підтримуються лише .xlsx, .csv, .txt")

    if not rows:
        return []
    # Strip empty rows
    rows = [r for r in rows if any((c or "").strip() for c in r)]
    if not rows:
        return []
    # Optional header skip
    first = (rows[0][0] if rows[0] else "").lower()
    if first in ("keyword", "запит", "key", "ключ", "фраза"):
        rows = rows[1:]
    out = []
    seen = set()
    for r in rows:
        kw = (r[0] if r else "").strip()
        tag = (r[1].strip() if len(r) > 1 else "")
        if not kw:
            continue
        if kw in seen:
            continue
        seen.add(kw)
        out.append((kw, tag))
    return out


@app.post("/admin/project/{pid}/keywords-upload")
async def kw_upload(pid: int, request: Request, bg: BackgroundTasks,
                    file: UploadFile = File(...), tag: str = Form("")):
    """Bulk-add keywords from an uploaded .xlsx / .csv / .txt file."""
    require_auth(request)
    raw = await file.read()
    pairs = _parse_keywords_file(file.filename, raw)
    if not pairs:
        raise HTTPException(400, "Файл не містить ключів або формат не розпізнано")
    default_tag = (tag or "").strip()
    added = 0
    for kw, kw_tag in pairs:
        final_tag = kw_tag or default_tag
        try:
            db.execute("INSERT INTO keywords(project_id, keyword, tag) VALUES (?,?,?)", (pid, kw, final_tag))
            added += 1
        except Exception:
            pass  # likely UNIQUE constraint — keyword already exists in project
    # Fire-and-forget volume refresh so UI isn't blocked waiting for DataForSEO.
    async def _refresh():
        try:
            await dataforseo.refresh_project_volumes(pid)
        except Exception as e:
            print(f"vol fetch err: {e}")
    bg.add_task(_refresh)
    return RedirectResponse(f"/admin/project/{pid}?uploaded={added}", 303)

@app.post("/admin/keyword/{kid}/delete")
async def kw_del(kid: int, request: Request):
    require_auth(request)
    k = db.one("SELECT project_id FROM keywords WHERE id=?", (kid,))
    db.execute("DELETE FROM keywords WHERE id=?", (kid,))
    return RedirectResponse(f"/admin/project/{k['project_id']}", 303)

@app.post("/admin/project/{pid}/run")
async def run_now(pid: int, request: Request, bg: BackgroundTasks, provider: str = Form("")):
    require_auth(request)
    override = provider if provider in ("serper", "dataforseo") else None
    async def _wrap():
        try: await runner.run_snapshot(pid, provider_override=override)
        except Exception as e: print("run err", e)
    bg.add_task(_wrap)
    return RedirectResponse(f"/admin/project/{pid}", 303)

@app.post("/admin/snapshot/{sid}/delete")
async def snapshot_del(sid: int, request: Request):
    """Delete a snapshot (and all its rankings via cascade). Handy for cleaning up duplicates
    or interrupted runs without touching SQLite directly."""
    require_auth(request)
    snap = db.one("SELECT project_id FROM snapshots WHERE id=?", (sid,))
    if not snap:
        raise HTTPException(404)
    db.execute("DELETE FROM snapshots WHERE id=?", (sid,))
    return RedirectResponse(f"/admin/project/{snap['project_id']}", 303)

@app.get("/healthz")
async def health():
    return {"ok": True}

# ------------ Standalone tool: keyword volumes ------------
@app.get("/tools/volumes", response_class=HTMLResponse)
async def tools_volumes_page(request: Request):
    require_auth(request)
    return templates.TemplateResponse("tools_volumes.html", {
        "request": request, "LANGUAGES": db.LANGUAGES,
    })

@app.post("/api/tools/volumes")
async def tools_volumes_api(request: Request, keywords: str = Form(...), language: str = Form("uk"), location_code: str = Form("2804")):
    require_auth(request)
    kws = [k.strip() for k in keywords.splitlines() if k.strip()]
    # deduplicate while preserving order
    seen = set(); unique = []
    for k in kws:
        lk = k.lower()
        if lk not in seen:
            seen.add(lk); unique.append(k)
    if not unique:
        return {"err": "no keywords", "results": []}
    try:
        loc = int(location_code)
    except: loc = 2804
    try:
        vols = await dataforseo.fetch_volumes(unique, language=language, location_code=loc)
    except Exception as e:
        return {"err": str(e), "results": []}
    out = [{"keyword": k, "volume": vols.get(k.lower())} for k in unique]
    return {"results": out, "count": len(out), "with_volume": sum(1 for x in out if x["volume"])}

@app.get("/admin/debug/ranking/{rid}")
async def debug_rank(rid: int, request: Request):
    require_auth(request)
    r = db.one("""
        SELECT r.id, r.position, r.url, r.title, r.serp_json,
               k.keyword, p.domain, t.location, t.hl
        FROM rankings r
        JOIN keywords k ON k.id=r.keyword_id
        JOIN snapshots s ON s.id=r.snapshot_id
        JOIN projects p ON p.id=s.project_id
        LEFT JOIN targets t ON t.id=r.target_id
        WHERE r.id=?
    """, (rid,))
    if not r: return {"err":"not found"}
    try:
        serp = json.loads(r["serp_json"]) if r["serp_json"] else {}
    except: serp = {"raw": r["serp_json"]}
    organic = (serp.get("organic") or [])[:15]
    return {
        "keyword": r["keyword"], "domain": r["domain"],
        "location": r["location"], "hl": r["hl"],
        "stored_position": r["position"], "stored_url": r["url"], "stored_title": r["title"],
        "request_sent": serp.get("request"),
        "diag": serp.get("diag"),
        "target_domain": serp.get("target_domain"),
        "raw_first_items": serp.get("raw_first_items"),
        "organic_preview": [{"idx": i+1, "link": x.get("link"), "domain": x.get("domain"), "position": x.get("position"), "title": x.get("title")} for i, x in enumerate(organic)]
    }

@app.get("/admin/debug/snapshot/{sid}")
async def debug_snap(sid: int, request: Request):
    require_auth(request)
    rows = db.query("SELECT r.id, k.keyword, r.position, r.url FROM rankings r JOIN keywords k ON k.id=r.keyword_id WHERE r.snapshot_id=? ORDER BY k.keyword", (sid,))
    return {"count": len(rows), "rankings": rows}
