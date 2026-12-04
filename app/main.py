"""Chashma web app: brand manager screens."""
import hashlib
import json
import math
import uuid
from pathlib import Path

from fastapi import FastAPI, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import ValidationError

from . import ai, checks, db
from .config import AI_MODE, FRAME_DIR, PRICE_PER_MINUTE_INR, UPLOAD_DIR
from .media import duration_seconds, fmt_time, sha256_file, youtube_at

APP_DIR = Path(__file__).parent
app = FastAPI(title="Chashma")
app.mount("/static", StaticFiles(directory=APP_DIR / "static"), name="static")
app.mount("/frames", StaticFiles(directory=FRAME_DIR), name="frames")
templates = Jinja2Templates(directory=APP_DIR / "templates")
templates.env.filters["t"] = fmt_time
templates.env.filters["inr"] = lambda n: f"₹{int(n or 0):,}"
templates.env.globals["ai_mode"] = AI_MODE
templates.env.globals["youtube_at"] = youtube_at

VIDEO_TYPES = {".mp4", ".mov", ".m4v", ".webm", ".mkv"}


@app.on_event("startup")
def _startup():
    db.init()
    checks.start()


def page(request: Request, name: str, **ctx):
    return templates.TemplateResponse(request, name, ctx)


def go(url: str):
    return RedirectResponse(url, status_code=303)


def contract_hash(raw_text: str, terms_json: str) -> str:
    canonical = json.dumps({"raw": raw_text, "terms": json.loads(terms_json)}, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


def latest_review(video_id: int):
    r = db.one("SELECT * FROM reviews WHERE video_id = ? ORDER BY id DESC LIMIT 1", (video_id,))
    return r


def latest_decision(video_id: int):
    return db.one("SELECT * FROM decisions WHERE video_id = ? ORDER BY id DESC LIMIT 1", (video_id,))


def contract_progress(contract_id: int) -> dict:
    c = db.one("SELECT terms_json FROM contracts WHERE id = ?", (contract_id,))
    terms = json.loads(c["terms_json"]) if c and c["terms_json"] else {}
    approved = 0
    for v in db.q("SELECT id FROM videos WHERE contract_id = ?", (contract_id,)):
        d = latest_decision(v["id"])
        if d and d["decision"] == "approved":
            approved += 1
    return {"approved": approved, "required": terms.get("videos_required") or 0}


# ---------------- dashboard ----------------

@app.get("/", response_class=HTMLResponse)
def dashboard(request: Request):
    to_decide = []
    for v in db.q("""SELECT v.*, cr.name AS creator, ct.title AS contract FROM videos v
                     JOIN contracts ct ON ct.id = v.contract_id JOIN creators cr ON cr.id = ct.creator_id
                     WHERE v.status = 'checked' ORDER BY v.id DESC"""):
        if not latest_decision(v["id"]):
            to_decide.append(v)
    counts = {
        "creators": db.one("SELECT COUNT(*) n FROM creators")["n"],
        "contracts": db.one("SELECT COUNT(*) n FROM contracts")["n"],
        "videos": db.one("SELECT COUNT(*) n FROM videos WHERE status NOT IN ('awaiting_ok','skipped')")["n"],
    }
    budget = int(db.setting("monthly_budget_inr", "0"))
    spent = db.month_spend_inr()
    checking = db.q("""SELECT v.*, cr.name AS creator FROM videos v JOIN contracts ct ON ct.id = v.contract_id
                       JOIN creators cr ON cr.id = ct.creator_id WHERE v.status IN ('queued','checking') ORDER BY v.id""")
    return page(request, "dashboard.html", to_decide=to_decide, counts=counts, budget=budget, spent=spent, checking=checking)


# ---------------- SKUs ----------------

@app.get("/skus", response_class=HTMLResponse)
def skus(request: Request):
    return page(request, "skus.html", skus=db.q("SELECT * FROM skus ORDER BY id"))


@app.post("/skus")
def create_sku(code: str = Form(...), name: str = Form(...), description: str = Form("")):
    db.run("INSERT INTO skus(code, name, description, created_at) VALUES (?,?,?,?)",
           (code.strip().upper(), name.strip(), description.strip(), db.now()))
    return go("/skus")


# ---------------- creators ----------------

@app.get("/creators", response_class=HTMLResponse)
def creators(request: Request):
    rows = db.q("""SELECT c.*, (SELECT COUNT(*) FROM contracts WHERE creator_id = c.id) AS n_contracts
                   FROM creators c ORDER BY c.id""")
    return page(request, "creators.html", creators=rows)


@app.post("/creators")
def create_creator(name: str = Form(...), handle: str = Form(""), platform: str = Form(""),
                   country: str = Form(""), followers: str = Form("")):
    fid = int(followers.replace(",", "")) if followers.strip() else None
    cid = db.run("INSERT INTO creators(name, handle, platform, country, followers, created_at) VALUES (?,?,?,?,?,?)",
                 (name.strip(), handle.strip(), platform.strip(), country.strip(), fid, db.now()))
    return go(f"/creators/{cid}")


@app.get("/creators/{cid}", response_class=HTMLResponse)
def creator(request: Request, cid: int):
    cr = db.one("SELECT * FROM creators WHERE id = ?", (cid,))
    if not cr:
        raise HTTPException(404)
    contracts = []
    for c in db.q("""SELECT ct.*, s.code AS sku_code, s.name AS sku_name FROM contracts ct
                     JOIN skus s ON s.id = ct.sku_id WHERE ct.creator_id = ? ORDER BY ct.id""", (cid,)):
        contracts.append({"c": c, "progress": contract_progress(c["id"])})
    videos = video_rows("ct.creator_id = ?", (cid,))
    return page(request, "creator.html", cr=cr, contracts=contracts, videos=videos)


def video_rows(where: str, args) -> list[dict]:
    out = []
    for v in db.q(f"""SELECT v.*, ct.title AS contract FROM videos v JOIN contracts ct ON ct.id = v.contract_id
                      WHERE {where} AND v.status != 'skipped' ORDER BY v.id DESC""", args):
        r = latest_review(v["id"])
        summary = None
        if r:
            res = json.loads(r["results_json"])
            summary = {k: sum(1 for x in res if x["verdict"] == k) for k in ("met", "not_met", "unsure")}
        out.append({"v": v, "summary": summary, "decision": latest_decision(v["id"])})
    return out


# ---------------- contracts ----------------

@app.get("/contracts/new", response_class=HTMLResponse)
def new_contract(request: Request, creator_id: int):
    cr = db.one("SELECT * FROM creators WHERE id = ?", (creator_id,))
    return page(request, "contract_new.html", cr=cr, skus=db.q("SELECT * FROM skus ORDER BY id"), error=None)


@app.post("/contracts")
async def create_contract(request: Request, creator_id: int = Form(...), sku_id: int = Form(...),
                          title: str = Form(...), raw_text: str = Form(""), pdf: UploadFile | None = None):
    pdf_bytes = None
    if pdf is not None and pdf.filename:
        pdf_bytes = await pdf.read()
        if not pdf_bytes.startswith(b"%PDF"):
            pdf_bytes = None
    if not raw_text.strip() and not pdf_bytes:
        cr = db.one("SELECT * FROM creators WHERE id = ?", (creator_id,))
        return page(request, "contract_new.html", cr=cr, skus=db.q("SELECT * FROM skus ORDER BY id"),
                    error="Paste the contract text or attach a PDF.")
    terms = ai.read_contract(raw_text, pdf_bytes)
    stored_text = raw_text.strip() or f"(PDF: {pdf.filename})"
    cid = db.run("INSERT INTO contracts(creator_id, sku_id, title, raw_text, terms_json, created_at) VALUES (?,?,?,?,?,?)",
                 (creator_id, sku_id, title.strip(), stored_text, terms.model_dump_json(indent=2), db.now()))
    return go(f"/contracts/{cid}")


@app.get("/contracts/{cid}", response_class=HTMLResponse)
def contract(request: Request, cid: int, error: str | None = None):
    c = db.one("""SELECT ct.*, cr.name AS creator, cr.country, s.code AS sku_code, s.name AS sku_name
                  FROM contracts ct JOIN creators cr ON cr.id = ct.creator_id JOIN skus s ON s.id = ct.sku_id
                  WHERE ct.id = ?""", (cid,))
    if not c:
        raise HTTPException(404)
    terms = json.loads(c["terms_json"])
    return page(request, "contract.html", c=c, terms=terms, progress=contract_progress(cid),
                videos=video_rows("v.contract_id = ?", (cid,)), error=error)


@app.post("/contracts/{cid}/terms")
def edit_terms(cid: int, terms_json: str = Form(...)):
    c = db.one("SELECT status FROM contracts WHERE id = ?", (cid,))
    if c["status"] == "locked":
        return go(f"/contracts/{cid}?error=This contract is locked. Its conditions can no longer change.")
    try:
        terms = ai.ContractTerms.model_validate_json(terms_json)
    except ValidationError as e:
        return go(f"/contracts/{cid}?error=Not saved: {str(e.errors()[0]['msg'])[:150]}")
    db.run("UPDATE contracts SET terms_json = ? WHERE id = ?", (terms.model_dump_json(indent=2), cid))
    return go(f"/contracts/{cid}")


@app.post("/contracts/{cid}/lock")
def lock_contract(cid: int):
    c = db.one("SELECT * FROM contracts WHERE id = ?", (cid,))
    if c["status"] != "locked":
        h = contract_hash(c["raw_text"], c["terms_json"])
        db.run("UPDATE contracts SET status = 'locked', content_hash = ?, locked_at = ? WHERE id = ?", (h, db.now(), cid))
    return go(f"/contracts/{cid}")


@app.post("/contracts/{cid}/upload")
async def upload_videos(cid: int, files: list[UploadFile]):
    c = db.one("SELECT * FROM contracts WHERE id = ?", (cid,))
    if c["status"] != "locked":
        return go(f"/contracts/{cid}?error=Lock the contract before uploading videos, so every check uses the same conditions.")
    bid = db.run("INSERT INTO batches(contract_id, created_at) VALUES (?,?)", (cid, db.now()))
    errors = []
    for f in files:
        if not f.filename:
            continue
        ext = Path(f.filename).suffix.lower()
        if ext not in VIDEO_TYPES:
            errors.append(f"{f.filename}: not a video file")
            continue
        dest = UPLOAD_DIR / f"{uuid.uuid4().hex}{ext}"
        with open(dest, "wb") as out:
            while chunk := await f.read(1 << 20):
                out.write(chunk)
        try:
            dur = duration_seconds(dest)
        except ValueError:
            dest.unlink(missing_ok=True)
            errors.append(f"{f.filename}: could not read this video")
            continue
        db.run("""INSERT INTO videos(contract_id, batch_id, filename, stored_path, sha256, duration_s, status, created_at)
                  VALUES (?,?,?,?,?,?,'awaiting_ok',?)""",
               (cid, bid, f.filename, str(dest), sha256_file(dest), dur, db.now()))
    if not db.q("SELECT id FROM videos WHERE batch_id = ?", (bid,)):
        db.run("UPDATE batches SET status = 'cancelled' WHERE id = ?", (bid,))
        return go(f"/contracts/{cid}?error={'; '.join(errors) or 'No video uploaded.'}")
    return go(f"/batches/{bid}")


# ---------------- pre-flight cost warning ----------------

def batch_plan(bid: int) -> dict:
    b = db.one("SELECT * FROM batches WHERE id = ?", (bid,))
    c = db.one("SELECT * FROM contracts WHERE id = ?", (b["contract_id"],))
    budget = int(db.setting("monthly_budget_inr", "0"))
    spent = db.month_spend_inr()
    remaining = max(0, budget - spent)
    rows, total, running = [], 0, 0
    for v in db.q("SELECT * FROM videos WHERE batch_id = ? ORDER BY id", (bid,)):
        model_key = f"{v['sha256']}:{c['content_hash']}:"
        already = db.one("SELECT 1 FROM reviews WHERE cache_key LIKE ? LIMIT 1", (model_key + "%",))
        minutes = 0 if already else max(1, math.ceil(v["duration_s"] / 60))
        cost = minutes * PRICE_PER_MINUTE_INR
        fits = running + cost <= remaining
        if fits:
            running += cost
        total += cost
        rows.append({"v": v, "minutes": minutes, "cost": cost, "reused": bool(already), "fits": fits})
    after = spent + total
    level = "ok" if after <= budget * 0.8 else ("near" if after <= budget else "over")
    return {"b": b, "c": c, "rows": rows, "total": total, "budget": budget, "spent": spent,
            "remaining": remaining, "after": after, "level": level,
            "fit_count": sum(1 for r in rows if r["fits"]), "fit_cost": running,
            "total_minutes": sum(r["minutes"] for r in rows),
            "total_seconds": sum(r["v"]["duration_s"] for r in rows)}


@app.get("/batches/{bid}", response_class=HTMLResponse)
def batch(request: Request, bid: int):
    return page(request, "batch.html", p=batch_plan(bid), price=PRICE_PER_MINUTE_INR)


@app.post("/batches/{bid}/confirm")
async def confirm_batch(request: Request, bid: int):
    form = await request.form()
    action = form.get("action")
    p = batch_plan(bid)
    if p["b"]["status"] != "awaiting_ok":
        return go(f"/contracts/{p['c']['id']}")
    for r in p["rows"]:
        vid = r["v"]["id"]
        db.run("UPDATE videos SET link = ?, caption = ? WHERE id = ?",
               (str(form.get(f"link_{vid}", "")).strip(), str(form.get(f"caption_{vid}", "")).strip(), vid))
    if action == "cancel":
        db.run("UPDATE batches SET status = 'cancelled' WHERE id = ?", (bid,))
        db.run("UPDATE videos SET status = 'skipped' WHERE batch_id = ?", (bid,))
        return go(f"/contracts/{p['c']['id']}")
    db.run("UPDATE batches SET status = 'confirmed' WHERE id = ?", (bid,))
    for r in p["rows"]:
        if action == "all" or r["fits"]:
            checks.enqueue(r["v"]["id"])
        else:
            db.run("UPDATE videos SET status = 'skipped' WHERE id = ?", (r["v"]["id"],))
    return go(f"/contracts/{p['c']['id']}")


# ---------------- review and human decision ----------------

@app.get("/videos/{vid}", response_class=HTMLResponse)
def video(request: Request, vid: int):
    v = db.one("SELECT * FROM videos WHERE id = ?", (vid,))
    if not v:
        raise HTTPException(404)
    c = db.one("""SELECT ct.*, cr.name AS creator, cr.id AS creator_id, s.code AS sku_code, s.name AS sku_name
                  FROM contracts ct JOIN creators cr ON cr.id = ct.creator_id JOIN skus s ON s.id = ct.sku_id
                  WHERE ct.id = ?""", (v["contract_id"],))
    terms = json.loads(c["terms_json"])
    conds = {x["id"]: x for x in terms["conditions"]}
    r = latest_review(vid)
    results, frames = [], []
    if r:
        frames = json.loads(r["frames_json"])
        for x in json.loads(r["results_json"]):
            x["condition"] = conds.get(x["condition_id"], {"description": x["condition_id"], "kind": ""})
            x["evidence_frame"] = _nearest_frame(frames, x.get("start_seconds"))
            results.append(x)
    d = latest_decision(vid)
    overrides = json.loads(d["overrides_json"]) if d else {}
    usage = db.one("SELECT * FROM usage WHERE video_id = ?", (vid,))
    return page(request, "video.html", v=v, c=c, r=r, results=results, decision=d, overrides=overrides, usage=usage)


def _nearest_frame(frames, t):
    if t is None or not frames:
        return None
    return min(frames, key=lambda f: abs(f["t"] - t))["file"]


@app.post("/videos/{vid}/decide")
async def decide(request: Request, vid: int):
    form = await request.form()
    decision = form.get("decision")
    if decision not in ("approved", "rejected"):
        raise HTTPException(400)
    overrides = {k[len("ov_"):]: v for k, v in form.items() if k.startswith("ov_") and v in ("met", "not_met")}
    db.run("INSERT INTO decisions(video_id, decision, overrides_json, note, decided_by, created_at) VALUES (?,?,?,?,?,?)",
           (vid, decision, json.dumps(overrides), str(form.get("note", "")).strip(),
            str(form.get("decided_by", "")).strip() or "Brand manager", db.now()))
    return go(f"/videos/{vid}")


@app.get("/media/{vid}")
def media(vid: int):
    v = db.one("SELECT stored_path, filename FROM videos WHERE id = ?", (vid,))
    if not v:
        raise HTTPException(404)
    return FileResponse(v["stored_path"])


# ---------------- payouts and settings ----------------

@app.get("/payouts", response_class=HTMLResponse)
def payouts(request: Request):
    rows = []
    for c in db.q("""SELECT ct.*, cr.name AS creator, cr.country, s.code AS sku_code FROM contracts ct
                     JOIN creators cr ON cr.id = ct.creator_id JOIN skus s ON s.id = ct.sku_id
                     WHERE ct.status = 'locked' ORDER BY cr.name"""):
        terms = json.loads(c["terms_json"])
        prog = contract_progress(c["id"])
        fee = terms.get("fee_per_video_inr") or 0
        payable = min(prog["approved"], prog["required"] or prog["approved"])
        rows.append({"c": c, "fee": fee, "progress": prog, "owed": payable * fee})
    return page(request, "payouts.html", rows=rows, total=sum(r["owed"] for r in rows))


@app.get("/settings", response_class=HTMLResponse)
def settings(request: Request):
    return page(request, "settings.html", budget=int(db.setting("monthly_budget_inr", "0")),
                price=PRICE_PER_MINUTE_INR, spent=db.month_spend_inr())


@app.post("/settings")
def save_settings(monthly_budget_inr: int = Form(...)):
    db.set_setting("monthly_budget_inr", str(max(0, monthly_budget_inr)))
    return go("/settings")
