"""Chashma web app: brand manager screens."""
import hashlib
import hmac
import json
import time
import math
import uuid
from pathlib import Path

from fastapi import FastAPI, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import ValidationError

import re

from . import ai, billing, checks, db
from .config import (AI_MODE, CONTRACT_READ_INR, FRAME_DIR, MANAGER_EMAIL, MANAGER_PASSWORD, MANAGERS,
                     PRICE_PER_MINUTE_INR, UPLOAD_DIR)
from .media import duration_seconds, fmt_time, sha256_file, youtube_at

APP_DIR = Path(__file__).parent
app = FastAPI(title="Chashma")
app.mount("/static", StaticFiles(directory=APP_DIR / "static"), name="static")
app.mount("/frames", StaticFiles(directory=FRAME_DIR), name="frames")
templates = Jinja2Templates(directory=APP_DIR / "templates")
templates.env.filters["t"] = fmt_time
templates.env.filters["inr"] = lambda n: f"₹{int(n or 0):,}" if float(n or 0) == int(n or 0) else f"₹{float(n):,.2f}"
templates.env.globals["ai_mode"] = AI_MODE
templates.env.globals["youtube_at"] = youtube_at
templates.env.globals["read_fee"] = CONTRACT_READ_INR
templates.env.globals["price"] = PRICE_PER_MINUTE_INR
_brief = APP_DIR.parent / "samples" / "schweppes_brief.txt"
templates.env.globals["sample_brief"] = _brief.read_text(encoding="utf-8") if _brief.exists() else ""
# Demo login shown on the sign-in and How to use pages, so judges and mentors can try the app.
templates.env.globals["demo_login"] = {"email": MANAGER_EMAIL, "password": MANAGER_PASSWORD} if MANAGER_EMAIL and MANAGER_PASSWORD else None

VIDEO_TYPES = {".mp4", ".mov", ".m4v", ".webm", ".mkv"}


@app.on_event("startup")
def _startup():
    db.init()
    checks.start()


# ---------------- brand manager login (demo: one manager account from the environment) ----------------

SESSION_COOKIE = "chashma_session"
PUBLIC = ("/login", "/logout", "/static/", "/stripe/webhook", "/healthz", "/p/", "/how-to-use", "/favicon.ico")


def _sign(value: str) -> str:
    return hmac.new(db.setting("session_secret").encode(), value.encode(), hashlib.sha256).hexdigest()


def make_session(email: str) -> str:
    value = f"{email}|{int(time.time()) + 12 * 3600}"
    return f"{value}|{_sign(value)}"


def session_user(token: str | None) -> str | None:
    try:
        email, exp, sig = (token or "").rsplit("|", 2)
    except ValueError:
        return None
    if not hmac.compare_digest(sig, _sign(f"{email}|{exp}")) or int(exp) < time.time() or email not in MANAGERS:
        return None
    return email


@app.middleware("http")
async def require_login(request: Request, call_next):
    path = request.url.path
    user = session_user(request.cookies.get(SESSION_COOKIE))
    request.state.user = user
    if not user and not path.startswith(PUBLIC):
        return RedirectResponse(f"/login?next={path}" if request.method == "GET" else "/login", status_code=303)
    return await call_next(request)


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request, next: str = "/", error: str | None = None):
    return templates.TemplateResponse(request, "login.html", {
        "next": next if next.startswith("/") and not next.startswith("//") else "/", "error": error,
        "configured": bool(MANAGERS)})


@app.post("/login")
def login(request: Request, email: str = Form(...), password: str = Form(...), next: str = Form("/")):
    email = email.strip().lower()
    expected = MANAGERS.get(email, ("!no-such-manager!", ""))[0]
    if not hmac.compare_digest(password.encode(), expected.encode()) or email not in MANAGERS:
        time.sleep(0.5)
        return go("/login?error=That email and password do not match.")
    resp = go(next if next.startswith("/") and not next.startswith("//") else "/")
    resp.set_cookie(SESSION_COOKIE, make_session(email), max_age=12 * 3600, httponly=True,
                    samesite="lax", secure=request.url.scheme == "https")
    return resp


@app.get("/logout")
def logout():
    resp = go("/login")
    resp.delete_cookie(SESSION_COOKIE)
    return resp


def page(request: Request, name: str, **ctx):
    ctx.setdefault("user", getattr(request.state, "user", None))
    user = getattr(request.state, "user", None)
    ctx.setdefault("manager_name", MANAGERS[user][1] if user in MANAGERS else "Brand manager")
    ctx.setdefault("brand_name", db.setting("brand_name") or "Your brand")
    ctx.setdefault("billing_needed", billing.enabled() and not billing.active())
    ctx.setdefault("payment_problem", db.setting("payment_problem") == "1")
    budget = int(db.setting("monthly_budget_inr", "0") or 0)
    spent = db.month_spend_inr()
    ctx.setdefault("budget_alert", "over" if budget and spent >= budget else ("near" if budget and spent >= 0.8 * budget else ""))
    ctx.setdefault("alert_spent", spent)
    ctx.setdefault("alert_budget", budget)
    n_alert = int(db.setting("alert_after_videos", "4") or 4)
    ctx.setdefault("videos_alert", db.month_videos() >= n_alert)
    ctx.setdefault("alert_videos", n_alert)
    return templates.TemplateResponse(request, name, ctx)


def can_check() -> tuple[bool, str]:
    if billing.enabled() and not billing.active():
        return False, "Save a card on the Billing page before videos can be checked."
    if db.setting("payment_problem") == "1":
        return False, "Your last payment failed. Checks are paused until it is paid (Billing page)."
    return True, ""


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
def creator(request: Request, cid: int, error: str | None = None, connected: int = 0):
    cr = db.one("SELECT * FROM creators WHERE id = ?", (cid,))
    if not cr:
        raise HTTPException(404)
    contracts = []
    for c in db.q("""SELECT ct.*, s.code AS sku_code, s.name AS sku_name FROM contracts ct
                     JOIN skus s ON s.id = ct.sku_id WHERE ct.creator_id = ? ORDER BY ct.id""", (cid,)):
        contracts.append({"c": c, "progress": contract_progress(c["id"])})
    videos = video_rows("ct.creator_id = ?", (cid,))
    return page(request, "creator.html", cr=cr, contracts=contracts, videos=videos, enabled=billing.enabled(), error=error, connected=connected,
                acct_status=billing.creator_account_status(cr["stripe_account_id"]))


@app.post("/creators/{cid}/stripe")
def creator_stripe(request: Request, cid: int):
    # Demo: create the creator's test Stripe account in one click. Real creators would finish Stripe's own
    # sign-up (ID, bank, tax); an Indian test account cannot complete that page, so it is skipped here.
    cr = db.one("SELECT * FROM creators WHERE id = ?", (cid,))
    acct = billing.creator_account(dict(cr))
    return go(f"/creators/{cid}?connected=1") if acct else go(f"/creators/{cid}?error=Stripe could not create the creator's account.")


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
                          title: str = Form(...), raw_text: str = Form(""), pdf: UploadFile | None = None,
                          mode: str = Form("ai")):
    if mode == "manual":
        # The manager writes the checklist themselves: no AI call, so no charge.
        terms = ai.ContractTerms(summary="Checklist written by hand by the brand manager (no AI used, no charge).",
                                 videos_required=1, conditions=[])
        cid = db.run("INSERT INTO contracts(creator_id, sku_id, title, raw_text, terms_json, created_at) VALUES (?,?,?,?,?,?)",
                     (creator_id, sku_id, title.strip(), raw_text.strip() or "(written by hand)",
                      terms.model_dump_json(indent=2), db.now()))
        return go(f"/contracts/{cid}")
    pdf_bytes = None
    if pdf is not None and pdf.filename:
        pdf_bytes = await pdf.read()
        if not pdf_bytes.startswith(b"%PDF"):
            pdf_bytes = None
    allowed, why = can_check()
    err = None if allowed else why.replace("videos can be checked", "Chashma can read contracts")
    if not err and not raw_text.strip() and not pdf_bytes:
        err = "Paste the contract text or attach a PDF."
    if err:
        cr = db.one("SELECT * FROM creators WHERE id = ?", (creator_id,))
        return page(request, "contract_new.html", cr=cr, skus=db.q("SELECT * FROM skus ORDER BY id"), error=err)
    try:
        terms = ai.read_contract(raw_text, pdf_bytes)
    except Exception as e:
        cr = db.one("SELECT * FROM creators WHERE id = ?", (creator_id,))
        return page(request, "contract_new.html", cr=cr, skus=db.q("SELECT * FROM skus ORDER BY id"),
                    error=f"The contract could not be read, nothing was charged: {str(e)[:150]}")
    stored_text = raw_text.strip() or f"(PDF: {pdf.filename})"
    cid = db.run("INSERT INTO contracts(creator_id, sku_id, title, raw_text, terms_json, created_at) VALUES (?,?,?,?,?,?)",
                 (creator_id, sku_id, title.strip(), stored_text, terms.model_dump_json(indent=2), db.now()))
    # Reading a contract is its own micro-transaction: a flat fee, metered in Stripe, on the same monthly bill.
    rid = db.run("INSERT INTO contract_reads(contract_id, title, amount_inr, created_at) VALUES (?,?,?,?)",
                 (cid, title.strip(), CONTRACT_READ_INR, db.now()))
    billing.report_contract_read(rid)
    return go(f"/contracts/{cid}")


@app.get("/contracts/{cid}", response_class=HTMLResponse)
def contract(request: Request, cid: int, error: str | None = None, saved: int = 0):
    c = db.one("""SELECT ct.*, cr.name AS creator, cr.country, s.code AS sku_code, s.name AS sku_name
                  FROM contracts ct JOIN creators cr ON cr.id = ct.creator_id JOIN skus s ON s.id = ct.sku_id
                  WHERE ct.id = ?""", (cid,))
    if not c:
        raise HTTPException(404)
    terms = json.loads(c["terms_json"])
    return page(request, "contract.html", c=c, terms=terms, progress=contract_progress(cid),
                videos=video_rows("v.contract_id = ?", (cid,)), error=error, saved=saved)


def _slug(text: str) -> str:
    words = re.sub(r"[^a-z0-9 ]", "", text.lower()).split()[:5]
    return "_".join(words) or "condition"


@app.post("/contracts/{cid}/terms")
async def edit_terms(request: Request, cid: int):
    c = db.one("SELECT status, terms_json FROM contracts WHERE id = ?", (cid,))
    if c["status"] == "locked":
        return go(f"/contracts/{cid}?error=This contract is locked. Its conditions can no longer change.")
    form = await request.form()
    old = {x["id"]: x for x in json.loads(c["terms_json"])["conditions"]}
    conds, seen = [], set()
    for i in range(int(form.get("n", 0))):
        desc = str(form.get(f"desc_{i}", "")).strip()
        if not desc or form.get(f"remove_{i}"):
            continue
        who = str(form.get(f"who_{i}", "ai"))
        prev = old.get(str(form.get(f"id_{i}", "")), {})
        cid_ = prev.get("id") or _slug(desc)
        while cid_ in seen:
            cid_ += "_2"
        seen.add(cid_)
        secs = str(form.get(f"secs_{i}", "")).strip()
        conds.append({
            "id": cid_, "description": desc,
            "kind": prev.get("kind") or ("duration" if who == "code" else "visual"),
            "checked_by": who if who in ("ai", "code", "human") else "ai",
            "min_seconds": float(secs) if secs else None,
            "unverifiable_reason": (prev.get("unverifiable_reason") or "Checked by you.") if who == "human" else None,
        })
    try:
        terms = ai.ContractTerms.model_validate({
            "summary": json.loads(c["terms_json"])["summary"],
            "videos_required": int(form.get("videos_required") or 1),
            "fee_per_video_inr": int(form.get("fee_per_video_inr")) if form.get("fee_per_video_inr") else None,
            "deadline": str(form.get("deadline") or "") or None,
            "conditions": conds,
        })
    except (ValidationError, ValueError):
        return go(f"/contracts/{cid}?error=Not saved: check the numbers you entered.")
    terms = ai._post_rules(terms)
    db.run("UPDATE contracts SET terms_json = ? WHERE id = ?", (terms.model_dump_json(indent=2), cid))
    return go(f"/contracts/{cid}?saved=1")


@app.post("/contracts/{cid}/lock")
def lock_contract(cid: int):
    c = db.one("SELECT * FROM contracts WHERE id = ?", (cid,))
    if c["status"] != "locked" and not json.loads(c["terms_json"])["conditions"]:
        return go(f"/contracts/{cid}?error=Add at least one condition before locking.")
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
    rows, total, running = [], 0.0, 0.0
    for v in db.q("SELECT * FROM videos WHERE batch_id = ? ORDER BY id", (bid,)):
        model_key = f"{v['sha256']}:{c['content_hash']}:"
        already = db.one("SELECT 1 FROM reviews WHERE cache_key LIKE ? LIMIT 1", (model_key + "%",))
        seconds = 0 if already else max(1, math.ceil(v["duration_s"]))
        cost = round(seconds * PRICE_PER_MINUTE_INR / 60, 2)
        fits = running + cost <= remaining
        if fits:
            running += cost
        total += cost
        rows.append({"v": v, "seconds": seconds, "cost": cost, "reused": bool(already), "fits": fits})
    total, running = round(total, 2), round(running, 2)
    new_secs = sum(r["seconds"] for r in rows)
    after = float(math.ceil((db.month_seconds() + new_secs) / 60) * PRICE_PER_MINUTE_INR
                  + db.month_contract_reads() * CONTRACT_READ_INR)
    level = "ok" if after <= budget * 0.8 else ("near" if after <= budget else "over")
    return {"b": b, "c": c, "rows": rows, "total": total, "budget": budget, "spent": spent,
            "remaining": remaining, "after": after, "level": level,
            "fit_count": sum(1 for r in rows if r["fits"]), "fit_cost": running,
            "total_billed_seconds": sum(r["seconds"] for r in rows),
            "total_seconds": sum(r["v"]["duration_s"] for r in rows)}


@app.get("/batches/{bid}", response_class=HTMLResponse)
def batch(request: Request, bid: int):
    allowed, why = can_check()
    return page(request, "batch.html", p=batch_plan(bid), price=PRICE_PER_MINUTE_INR, allowed=allowed, why=why)


@app.post("/batches/{bid}/confirm")
async def confirm_batch(request: Request, bid: int):
    form = await request.form()
    action = form.get("action")
    p = batch_plan(bid)
    if p["b"]["status"] != "awaiting_ok":
        return go(f"/contracts/{p['c']['id']}")
    if action != "cancel" and not can_check()[0]:
        return go(f"/batches/{bid}")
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
    v = db.one("SELECT stored_path, play_path FROM videos WHERE id = ?", (vid,))
    if not v:
        raise HTTPException(404)
    path = v["play_path"] or v["stored_path"]
    return FileResponse(path, media_type="video/mp4" if path.endswith(".mp4") else None)


# ---------------- payouts and settings ----------------

def payout_state(c) -> dict:
    """Approved videos (up to the number in the contract), which are already invoiced, and money owed."""
    terms = json.loads(c["terms_json"])
    fee = terms.get("fee_per_video_inr") or 0
    required = terms.get("videos_required") or 0
    approved = []
    for v in db.q("SELECT * FROM videos WHERE contract_id = ? AND status = 'checked' ORDER BY id", (c["id"],)):
        d = latest_decision(v["id"])
        if d and d["decision"] == "approved":
            approved.append({"id": v["id"], "filename": v["filename"], "decided_at": d["created_at"]})
    payable = approved[:required] if required else approved
    invoices = [dict(i) for i in db.q("SELECT * FROM creator_invoices WHERE contract_id = ? ORDER BY id", (c["id"],))]
    for i in invoices:
        i["n_videos"] = len(json.loads(i["video_ids_json"]))
    invoiced_ids = {vid for i in invoices for vid in json.loads(i["video_ids_json"])}
    to_invoice = [v for v in payable if v["id"] not in invoiced_ids]
    link = db.one("SELECT * FROM payout_links WHERE contract_id = ?", (c["id"],))
    if not link:
        db.run("INSERT INTO payout_links(contract_id, token) VALUES (?, ?)", (c["id"], uuid.uuid4().hex))
        link = db.one("SELECT * FROM payout_links WHERE contract_id = ?", (c["id"],))
    return {"terms": terms, "fee": fee, "approved": approved, "payable": payable, "to_invoice": to_invoice,
            "invoices": invoices, "earned": len(payable) * fee,
            "invoiced": sum(i["total_inr"] for i in invoices),
            "paid": sum(i["total_inr"] for i in invoices if i["status"] == "paid"), "link": link}


@app.get("/payouts", response_class=HTMLResponse)
def payouts(request: Request, error: str | None = None, sent: str | None = None, emailed: int = 1):
    rows = []
    for c in db.q("""SELECT ct.*, cr.name AS creator, cr.country, s.code AS sku_code FROM contracts ct
                     JOIN creators cr ON cr.id = ct.creator_id JOIN skus s ON s.id = ct.sku_id
                     WHERE ct.status = 'locked' ORDER BY cr.name"""):
        rows.append({"c": c} | payout_state(c))
    return page(request, "payouts.html", rows=rows, error=error, sent=sent, emailed=emailed, enabled=billing.enabled(),
                finance=db.setting("finance_email"), base=str(request.base_url),
                totals={k: sum(r[k] for r in rows) for k in ("earned", "invoiced", "paid")})


@app.post("/payouts/{cid}/invoice")
def send_invoice(cid: int, po_number: str = Form("")):
    c = db.one("SELECT * FROM contracts WHERE id = ?", (cid,))
    cr = dict(db.one("SELECT * FROM creators WHERE id = ?", (c["creator_id"],)))
    sku = db.one("SELECT code FROM skus WHERE id = ?", (c["sku_id"],))["code"]
    st = payout_state(c)
    if not st["to_invoice"]:
        return go("/payouts?error=Nothing new to invoice for this creator.")
    try:
        inv = billing.send_creator_invoice(dict(c), cr, sku, st["to_invoice"], st["fee"], po_number.strip())
    except Exception as e:
        return go(f"/payouts?error=Stripe could not create the invoice: {str(e)[:150]}")
    db.run("""INSERT INTO creator_invoices(contract_id, stripe_invoice_id, number, total_inr, video_ids_json, hosted_url, pdf_url, created_at)
              VALUES (?,?,?,?,?,?,?,?)""",
           (cid, inv["id"], inv["number"], inv["total"], json.dumps([v["id"] for v in st["to_invoice"]]),
            inv["hosted_url"], inv["pdf_url"], db.now()))
    return go(f"/payouts?sent={inv['number']}&emailed={1 if inv['emailed'] else 0}")


@app.post("/payouts/invoices/{iid}/paid")
def creator_invoice_paid(iid: int, reference: str = Form("")):
    i = db.one("SELECT * FROM creator_invoices WHERE id = ?", (iid,))
    if i and i["status"] != "paid":
        try:
            billing.mark_creator_invoice_paid(i["stripe_invoice_id"])
        except Exception as e:
            return go(f"/payouts?error=Stripe could not mark it paid: {str(e)[:150]}")
        db.run("UPDATE creator_invoices SET status = 'paid', paid_ref = ?, paid_at = ? WHERE id = ?",
               (reference.strip()[:120], db.now(), iid))
    return go("/payouts")


@app.get("/p/{token}", response_class=HTMLResponse)
def creator_payout(request: Request, token: str):
    """What the creator sees: no login, only their own contract, decisions and invoice status."""
    link = db.one("SELECT * FROM payout_links WHERE token = ?", (token,))
    if not link:
        raise HTTPException(404)
    c = db.one("""SELECT ct.*, cr.name AS creator, s.code AS sku_code, s.name AS sku_name FROM contracts ct
                  JOIN creators cr ON cr.id = ct.creator_id JOIN skus s ON s.id = ct.sku_id WHERE ct.id = ?""",
               (link["contract_id"],))
    st = payout_state(c)
    videos = []
    for v in db.q("SELECT * FROM videos WHERE contract_id = ? AND status = 'checked' ORDER BY id", (c["id"],)):
        d = latest_decision(v["id"])
        if d:
            videos.append({"v": v, "d": d})
    return templates.TemplateResponse(request, "creator_payout.html", {
        "c": c, "st": st, "videos": videos, "brand": db.setting("brand_name") or "The brand"})


@app.get("/settings", response_class=HTMLResponse)
def settings(request: Request, saved: int = 0):
    return page(request, "settings.html", budget=int(db.setting("monthly_budget_inr", "0")),
                price=PRICE_PER_MINUTE_INR, spent=db.month_spend_inr(), saved=saved,
                alert_videos=int(db.setting("alert_after_videos", "4") or 4), videos_month=db.month_videos(),
                finance_name=db.setting("finance_name"), finance_email=db.setting("finance_email"))


@app.post("/settings")
def save_settings(monthly_budget_inr: int = Form(...), alert_after_videos: int = Form(4),
                  finance_name: str = Form(""), finance_email: str = Form("")):
    db.set_setting("monthly_budget_inr", str(max(0, monthly_budget_inr)))
    db.set_setting("alert_after_videos", str(max(1, alert_after_videos)))
    db.set_setting("finance_name", finance_name.strip())
    db.set_setting("finance_email", finance_email.strip())
    if billing.enabled():
        billing.sync_alert()
    return go("/settings?saved=1")


# ---------------- billing (Stripe) ----------------

@app.get("/billing", response_class=HTMLResponse)
def billing_page(request: Request, welcome: int = 0, closed: int = 0, cancelled: int = 0, credited: int = 0,
                 error: str | None = None):
    info = billing.summary() if billing.active() else {"upcoming": None, "invoices": [], "card": None, "awaiting": None, "error": None, "credit": None}
    if billing.active():
        billing.ensure_current_price()
    seconds_month = db.month_seconds()
    charges = [{"when": u["created_at"], "what": "Video check", "creator": u["creator"], "sku": u["sku"],
                "item": u["filename"], "href": f"/videos/{u['video_id']}", "length": u["seconds"] or u["minutes"] * 60,
                "amount": u["amount_inr"], "status": u["stripe_status"]}
               for u in db.q("""SELECT u.*, v.filename, cr.name AS creator, s.code AS sku FROM usage u
                      JOIN videos v ON v.id = u.video_id JOIN contracts ct ON ct.id = v.contract_id
                      JOIN creators cr ON cr.id = ct.creator_id JOIN skus s ON s.id = ct.sku_id
                      ORDER BY u.id DESC LIMIT 50""")]
    charges += [{"when": r["created_at"], "what": "Contract read by AI", "creator": r["creator"] or "", "sku": r["sku"] or "",
                 "item": r["title"], "href": f"/contracts/{r['contract_id']}", "length": None,
                 "amount": r["amount_inr"], "status": r["stripe_status"]}
                for r in db.q("""SELECT r.*, cr.name AS creator, s.code AS sku FROM contract_reads r
                      LEFT JOIN contracts ct ON ct.id = r.contract_id LEFT JOIN creators cr ON cr.id = ct.creator_id
                      LEFT JOIN skus s ON s.id = ct.sku_id ORDER BY r.id DESC LIMIT 50""")]
    charges.sort(key=lambda x: x["when"], reverse=True)
    return page(request, "billing.html", acct=billing.account(), info=info, events=billing.recent_events(),
                price=PRICE_PER_MINUTE_INR, enabled=billing.enabled(), active=billing.active(),
                welcome=welcome, closed=closed, cancelled=cancelled, error=error, seconds_month=seconds_month,
                billed_minutes=math.ceil(seconds_month / 60), packs=billing.CREDIT_PACKS, credited=credited,
                budget=int(db.setting("monthly_budget_inr", "0")), spent=db.month_spend_inr(), charges=charges,
                read_fee=CONTRACT_READ_INR, reads_month=db.month_contract_reads())


@app.post("/billing/start")
def billing_start(request: Request, brand_name: str = Form(...), email: str = Form(...)):
    try:
        url = billing.start_checkout(brand_name.strip(), email.strip(), str(request.base_url))
    except Exception as e:
        return go(f"/billing?error=Stripe could not start checkout: {str(e)[:150]}")
    return RedirectResponse(url, status_code=303)


@app.get("/billing/done")
def billing_done(session_id: str):
    import stripe as _stripe
    kind = ((_stripe.checkout.Session.retrieve(session_id).metadata or {}).to_dict() or {}).get("kind")
    ok = billing.finish_checkout(session_id)
    if kind == "credits":
        return go("/billing?credited=1" if ok else "/billing?error=The credit pack was not paid.")
    return go("/billing?welcome=1" if ok else "/billing?error=The card was not saved. Please try again.")


@app.post("/billing/credits")
def billing_credits(request: Request, amount: int = Form(...)):
    if amount not in billing.CREDIT_PACKS:
        raise HTTPException(400)
    try:
        url = billing.start_credits(amount, str(request.base_url))
    except Exception as e:
        return go(f"/billing?error=Stripe could not start checkout: {str(e)[:150]}")
    return RedirectResponse(url, status_code=303)


@app.post("/billing/close-month")
def billing_close_month():
    try:
        billing.close_month()
    except Exception as e:
        return go(f"/billing?error=Could not close the month: {str(e)[:150]}")
    return go("/billing?closed=1")


@app.post("/billing/portal")
def billing_portal(request: Request):
    url = billing.portal_url(str(request.base_url))
    return RedirectResponse(url, status_code=303) if url else go("/billing?error=The Stripe customer portal is not set up in this sandbox.")


@app.post("/stripe/webhook")
async def stripe_webhook(request: Request):
    from fastapi.responses import PlainTextResponse
    code, msg = billing.handle_webhook(await request.body(), request.headers.get("stripe-signature", ""))
    return PlainTextResponse(msg, status_code=code)


@app.get("/status/videos")
def video_statuses(ids: str = ""):
    out = {}
    for i in [int(x) for x in ids.split(",") if x.strip().isdigit()][:50]:
        v = db.one("SELECT status FROM videos WHERE id = ?", (i,))
        if v:
            out[str(i)] = v["status"]
    return out


@app.get("/how-to-use", response_class=HTMLResponse)
def how_to_use(request: Request):
    return page(request, "how_to_use.html")


@app.get("/healthz")
def healthz():
    return {"ok": True}
