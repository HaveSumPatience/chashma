"""The two AI steps: contract -> conditions, and frames + caption -> verdict per condition.

In fake mode (CHASHMA_AI=fake) both return canned answers so the app can be built and tested for free.
The AI never makes the final call: every review goes to a human who approves or rejects.
"""
import base64
from typing import Literal

from pydantic import BaseModel, Field

from .config import AI_MODE, ANTHROPIC_API_KEY, MODEL
from .media import fmt_time

# ---------- schemas ----------

class Condition(BaseModel):
    id: str = Field(description="short snake_case id, e.g. product_displayed")
    description: str = Field(description="the obligation in one plain sentence")
    kind: Literal["visual", "on_screen_text", "spoken", "caption", "duration", "other"]
    checked_by: Literal["ai", "code", "human"]
    min_seconds: float | None = Field(default=None, description="only for duration conditions")
    unverifiable_reason: str | None = Field(default=None, description="why a human must check this one")


class ContractTerms(BaseModel):
    summary: str = Field(description="two sentences: who promotes what, where")
    videos_required: int
    fee_per_video_inr: int | None = None
    deadline: str | None = Field(default=None, description="YYYY-MM-DD if stated")
    conditions: list[Condition]


class ConditionResult(BaseModel):
    condition_id: str
    verdict: Literal["met", "not_met", "unsure"]
    start_seconds: float | None = None
    end_seconds: float | None = None
    explanation: str = Field(description="2 to 3 short sentences naming the time and what is visible")


class VideoReview(BaseModel):
    results: list[ConditionResult]


# ---------- prompts ----------

CONTRACT_SYSTEM = """You turn influencer sponsorship contracts into a checklist that a brand manager's software can check against each submitted video.

Rules:
- One condition per separate obligation that can be seen or heard in the video or read in its caption.
- Payment, number of videos and deadline go in the top-level fields, not in conditions. Ignore legal boilerplate.
- id: short snake_case, for example product_displayed, disclosure_shown, promo_at_least_20s, no_competitor_products.
- kind: visual (seen in the picture), on_screen_text, spoken, caption, duration (length of the video or of a segment), other.
- checked_by:
  - "code" only for a minimum or maximum total video length (set min_seconds).
  - "ai" for anything checkable from video frames, on-screen text or the caption, including how long the product is on screen (set min_seconds).
  - "human" for spoken words (the software cannot hear audio yet) and for subjective items such as tone or enthusiasm. Say why in unverifiable_reason.
- Write prohibitions as conditions about what must not appear, for example no_health_claims.
- Never invent obligations that the contract does not contain."""

REVIEW_SYSTEM = """You review a sponsored social media video for a brand manager. You get frames sampled from the video with their timestamps, the post caption, the product description, and the contract conditions to check.

For each condition decide:
- met: frames show it. Give start_seconds and end_seconds covering the frames where it is visible.
- not_met: frames show it is missing or broken. For a broken prohibition give the time it happens. For a required item that appears in no frame, leave the times empty and say it was not seen in any sampled frame.
- unsure: the frames are blurry, partial, or too far apart to tell.

Frames are samples, so times are approximate to the sampling interval. Identify the product by its label, packaging or name, not by colour alone.
explanation: 2 to 3 short, plain sentences naming the time (m:ss) and what is visible. A human makes the final decision, so do not approve or reject the video yourself.
Return exactly one result for each condition id you are given."""


def _client():
    import anthropic

    if not ANTHROPIC_API_KEY:
        raise RuntimeError("ANT_TEST_KEY is missing from .env")
    return anthropic.Anthropic(api_key=ANTHROPIC_API_KEY)


def _post_rules(terms: ContractTerms) -> ContractTerms:
    """Hard rules applied after the AI: spoken items always go to a human until audio is supported."""
    for c in terms.conditions:
        if c.kind == "spoken" and c.checked_by != "human":
            c.checked_by = "human"
            c.unverifiable_reason = c.unverifiable_reason or "Spoken words: Chashma cannot hear audio yet."
        if c.checked_by == "code" and c.min_seconds is None:
            c.checked_by = "ai"
    return terms


# ---------- contract reading ----------

def read_contract(text: str, pdf_bytes: bytes | None = None) -> ContractTerms:
    if AI_MODE != "real":
        return _post_rules(_fake_terms())
    content = []
    if pdf_bytes:
        content.append({
            "type": "document",
            "source": {"type": "base64", "media_type": "application/pdf",
                       "data": base64.standard_b64encode(pdf_bytes).decode()},
        })
    if text.strip():
        content.append({"type": "text", "text": f"Contract text:\n\n{text}"})
    content.append({"type": "text", "text": "Turn this contract into the checklist."})
    resp = _client().messages.parse(
        model=MODEL,
        max_tokens=8000,
        system=CONTRACT_SYSTEM,
        output_config={"effort": "medium"},
        messages=[{"role": "user", "content": content}],
        output_format=ContractTerms,
    )
    if resp.parsed_output is None:
        raise RuntimeError(f"Claude did not return a checklist (stop reason: {resp.stop_reason})")
    return _post_rules(resp.parsed_output)


# ---------- video review ----------

def review_video(conditions: list[dict], sku: dict, caption: str, frames: list[dict], duration: float) -> list[dict]:
    """Returns one result dict per condition (AI, code and human ones together)."""
    ai_conds = [c for c in conditions if c["checked_by"] == "ai"]
    results: dict[str, dict] = {}

    for c in conditions:
        if c["checked_by"] == "code":
            ok = c.get("min_seconds") is None or duration >= c["min_seconds"]
            results[c["id"]] = {
                "condition_id": c["id"], "verdict": "met" if ok else "not_met",
                "start_seconds": 0.0, "end_seconds": round(duration, 1),
                "explanation": f"The video is {duration:.1f} s long; the contract asks for at least {c['min_seconds']:.0f} s.",
                "source": "code",
            }
        elif c["checked_by"] == "human":
            results[c["id"]] = {
                "condition_id": c["id"], "verdict": "unsure", "start_seconds": None, "end_seconds": None,
                "explanation": c.get("unverifiable_reason") or "Needs a person to check.",
                "source": "human",
            }

    if ai_conds:
        ai = _fake_review(ai_conds, frames) if AI_MODE != "real" else _real_review(ai_conds, sku, caption, frames, duration)
        for r in ai:
            if r["condition_id"] in {c["id"] for c in ai_conds}:
                r["source"] = "ai"
                results[r["condition_id"]] = r
        for c in ai_conds:  # never leave a condition silently unchecked
            results.setdefault(c["id"], {
                "condition_id": c["id"], "verdict": "unsure", "start_seconds": None, "end_seconds": None,
                "explanation": "The AI returned no answer for this condition.", "source": "ai",
            })

    return [results[c["id"]] for c in conditions]


def _real_review(conds, sku, caption, frames, duration) -> list[dict]:
    step = duration / max(1, len(frames))
    content = [{
        "type": "text",
        "text": (
            f"Product (SKU {sku['code']}): {sku['name']}. {sku['description']}\n"
            f"Video length: {duration:.1f} s. {len(frames)} frames, about one every {step:.1f} s.\n"
            f"Caption: {caption or '(none given)'}\n\n"
            "Conditions:\n" + "\n".join(
                f"- {c['id']}: {c['description']}" + (f" (at least {c['min_seconds']:.0f} s)" if c.get("min_seconds") else "")
                for c in conds
            )
        ),
    }]
    for f in frames:
        content.append({"type": "text", "text": f"Frame at {fmt_time(f['t'])} (t={f['t']} s)"})
        content.append({
            "type": "image",
            "source": {"type": "base64", "media_type": "image/jpeg",
                       "data": base64.standard_b64encode(f["path"].read_bytes()).decode()},
        })
    resp = _client().messages.parse(
        model=MODEL,
        max_tokens=8000,
        system=REVIEW_SYSTEM,
        output_config={"effort": "medium"},
        messages=[{"role": "user", "content": content}],
        output_format=VideoReview,
    )
    if resp.parsed_output is None:
        raise RuntimeError(f"Claude did not return a review (stop reason: {resp.stop_reason})")
    return [r.model_dump() for r in resp.parsed_output.results]


# ---------- fake answers (free, for building and tests) ----------

def _fake_terms() -> ContractTerms:
    return ContractTerms(
        summary="FAKE AI MODE. Creator promotes Red Camel Zero in one short video for UK viewers.",
        videos_required=2, fee_per_video_inr=15000, deadline="2026-12-20",
        conditions=[
            Condition(id="product_displayed", description="The Red Camel Zero can is clearly visible with the label readable.",
                      kind="visual", checked_by="ai"),
            Condition(id="product_on_screen_10s", description="The product is on screen for at least 10 seconds in total.",
                      kind="duration", checked_by="ai", min_seconds=10),
            Condition(id="disclosure_shown", description="An '#ad' or 'Ad' label is shown on screen or in the caption.",
                      kind="on_screen_text", checked_by="ai"),
            Condition(id="no_health_claims", description="No claim that the drink is healthy or sugar-free.",
                      kind="on_screen_text", checked_by="ai"),
            Condition(id="video_at_least_15s", description="The video is at least 15 seconds long.",
                      kind="duration", checked_by="code", min_seconds=15),
            Condition(id="says_brand_name", description="The creator says 'Red Camel' out loud.",
                      kind="spoken", checked_by="human"),
        ],
    )


def _fake_review(conds, frames) -> list[dict]:
    out = []
    for i, c in enumerate(conds):
        f = frames[min(i, len(frames) - 1)]
        verdict = ["met", "not_met", "unsure"][i % 3]
        out.append({
            "condition_id": c["id"], "verdict": verdict,
            "start_seconds": f["t"] if verdict != "unsure" else None,
            "end_seconds": f["t"] + 1.5 if verdict == "met" else None,
            "explanation": f"FAKE AI MODE. Placeholder answer at {fmt_time(f['t'])} so the screens can be tested without spending credits.",
        })
    return out
