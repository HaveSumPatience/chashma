"""Background worker: takes confirmed videos one at a time, samples frames, runs the review, records usage."""
import json
import math
import queue
import threading
import traceback
from pathlib import Path

from . import ai, db
from .config import FRAME_DIR, MODEL, PRICE_PER_MINUTE_INR, AI_MODE
from .media import extract_frames, make_playback_copy, needs_playback_copy

_q: "queue.Queue[int]" = queue.Queue()
_started = False


def enqueue(video_id: int):
    db.run("UPDATE videos SET status = 'queued', error = NULL WHERE id = ?", (video_id,))
    _q.put(video_id)


def start():
    global _started
    if _started:
        return
    _started = True
    for row in db.q("SELECT id FROM videos WHERE status IN ('queued', 'checking') ORDER BY id"):
        _q.put(row["id"])
    threading.Thread(target=_loop, daemon=True, name="chashma-checker").start()


def _loop():
    while True:
        vid = _q.get()
        try:
            check_video(vid)
        except Exception as e:  # keep the worker alive; show the error on the video page
            traceback.print_exc()
            db.run("UPDATE videos SET status = 'failed', error = ? WHERE id = ?", (str(e)[:500], vid))


def check_video(video_id: int):
    v = db.one("SELECT * FROM videos WHERE id = ?", (video_id,))
    if not v or v["status"] not in ("queued", "checking"):
        return
    c = db.one("SELECT * FROM contracts WHERE id = ?", (v["contract_id"],))
    sku = dict(db.one("SELECT * FROM skus WHERE id = ?", (c["sku_id"],)))
    db.run("UPDATE videos SET status = 'checking' WHERE id = ?", (video_id,))

    if not v["play_path"]:
        src = Path(v["stored_path"])
        play = make_playback_copy(src) if needs_playback_copy(src) else src
        db.run("UPDATE videos SET play_path = ? WHERE id = ?", (str(play), video_id))

    model = MODEL if AI_MODE == "real" else "fake"
    cache_key = f"{v['sha256']}:{c['content_hash']}:{model}"
    prior = db.one("SELECT * FROM reviews WHERE cache_key = ? ORDER BY id LIMIT 1", (cache_key,))
    if prior:
        # Same file, same locked contract: reuse the answer. No AI call and no charge.
        db.run(
            "INSERT INTO reviews(video_id, cache_key, model, results_json, frames_json, reused, created_at) VALUES (?,?,?,?,?,1,?)",
            (video_id, cache_key, prior["model"], prior["results_json"], prior["frames_json"], db.now()),
        )
        db.run("UPDATE videos SET status = 'checked' WHERE id = ?", (video_id,))
        return

    frame_dir = FRAME_DIR / v["sha256"][:16]
    frames = extract_frames(Path(v["stored_path"]), v["duration_s"], frame_dir)
    terms = json.loads(c["terms_json"])
    results = ai.review_video(terms["conditions"], sku, v["caption"], frames, v["duration_s"])

    frames_meta = [{"t": f["t"], "file": f"{frame_dir.name}/{f['path'].name}"} for f in frames]
    db.run(
        "INSERT INTO reviews(video_id, cache_key, model, results_json, frames_json, reused, created_at) VALUES (?,?,?,?,?,0,?)",
        (video_id, cache_key, model, json.dumps(results), json.dumps(frames_meta), db.now()),
    )
    seconds = max(1, math.ceil(v["duration_s"]))
    db.run(
        "INSERT OR IGNORE INTO usage(video_id, minutes, seconds, amount_inr, created_at) VALUES (?,?,?,?,?)",
        (video_id, math.ceil(seconds / 60), seconds, round(seconds * PRICE_PER_MINUTE_INR / 60, 2), db.now()),
    )
    db.run("UPDATE videos SET status = 'checked' WHERE id = ?", (video_id,))

    from . import billing  # sends the Stripe meter event; never blocks the review result
    billing.report_usage(video_id)
