"""Stripe billing: the brand prepays credit and pays Chashma per started minute of video checked.

Why prepaid: this sandbox is an Indian account. Indian cards cannot be saved for automatic charges
without 3D Secure and an e-mandate with advance notice, so a "charge the card at month end" demo
cannot complete live. Prepaid top-ups are paid on the spot in Checkout and work today.

Pieces:
- a Billing Meter (sum of minutes) and a metered INR price, created on first use (found again by name)
- a monthly plan per brand (subscription on the metered price, invoices sent, no card stored)
- top-ups: Checkout in payment mode; each paid top-up becomes a Stripe Billing credit grant
- one meter event per checked video (a stored unique identifier, so retries never double count)
- month end: the usage invoice is paid from the credit grants
- a Stripe usage alert at the monthly budget, delivered as the billing.alert.triggered webhook
- webhooks verified with the signing secret and stored once per event id
"""
import json
import logging
import time
import uuid

import stripe

from . import db
from .config import PRICE_PER_MINUTE_INR, STRIPE_SECRET_KEY, STRIPE_WEBHOOK_SECRET

log = logging.getLogger("chashma.billing")
stripe.api_key = STRIPE_SECRET_KEY

METER_EVENT = "chashma_video_minutes"
PRICE_LOOKUP = f"chashma_minute_inr_{PRICE_PER_MINUTE_INR}"
_catalog: dict = {}


def enabled() -> bool:
    return bool(STRIPE_SECRET_KEY)


def catalog() -> dict:
    """Meter and price ids, creating them the first time."""
    if _catalog:
        return _catalog
    meter = next((m for m in stripe.billing.Meter.list(status="active", limit=100).auto_paging_iter()
                  if m.event_name == METER_EVENT), None)
    if meter is None:
        meter = stripe.billing.Meter.create(
            display_name="Video minutes checked",
            event_name=METER_EVENT,
            default_aggregation={"formula": "sum"},
            customer_mapping={"type": "by_id", "event_payload_key": "stripe_customer_id"},
            value_settings={"event_payload_key": "value"},
        )
    prices = stripe.Price.list(lookup_keys=[PRICE_LOOKUP], active=True, limit=1).data
    if prices:
        price = prices[0]
    else:
        price = stripe.Price.create(
            currency="inr",
            unit_amount=PRICE_PER_MINUTE_INR * 100,  # paise
            recurring={"interval": "month", "usage_type": "metered", "meter": meter.id},
            product_data={"name": "Chashma video checks (per minute of video)"},
            lookup_key=PRICE_LOOKUP,
            nickname=f"INR {PRICE_PER_MINUTE_INR} per minute checked",
        )
    _catalog.update(meter_id=meter.id, price_id=price.id)
    return _catalog


# ---------------- account state ----------------

def account() -> dict:
    return {
        "brand_name": db.setting("brand_name"),
        "email": db.setting("brand_email"),
        "customer_id": db.setting("stripe_customer_id"),
        "subscription_id": db.setting("stripe_subscription_id"),
        "alert_id": db.setting("stripe_alert_id"),
    }


def active() -> bool:
    return bool(db.setting("stripe_subscription_id"))


TOPUP_PACKS = [500, 1000, 2000]


def start_plan(brand_name: str, email: str):
    """Customer + monthly metered plan. No card is stored: usage is paid from prepaid credit."""
    cat = catalog()
    db.set_setting("brand_name", brand_name)
    db.set_setting("brand_email", email)
    cus_id = db.setting("stripe_customer_id")
    if not cus_id:
        cus_id = stripe.Customer.create(name=brand_name, email=email, metadata={"app": "chashma"}).id
        db.set_setting("stripe_customer_id", cus_id)
    if not db.setting("stripe_subscription_id"):
        sub = stripe.Subscription.create(
            customer=cus_id, items=[{"price": cat["price_id"]}],
            collection_method="send_invoice", days_until_due=7, metadata={"app": "chashma"},
        )
        db.set_setting("stripe_subscription_id", sub.id)
    sync_alert()


def start_topup(amount_inr: int, base_url: str) -> str:
    session = stripe.checkout.Session.create(
        mode="payment",
        customer=db.setting("stripe_customer_id"),
        line_items=[{"quantity": 1, "price_data": {
            "currency": "inr", "unit_amount": amount_inr * 100,
            "product_data": {"name": f"Chashma prepaid credit (₹{amount_inr:,})",
                             "description": f"About {amount_inr // PRICE_PER_MINUTE_INR} minutes of video checks"}}}],
        invoice_creation={"enabled": True},
        success_url=f"{base_url}billing/done?session_id={{CHECKOUT_SESSION_ID}}",
        cancel_url=f"{base_url}billing",
        metadata={"app": "chashma", "kind": "topup", "amount_inr": str(amount_inr)},
    )
    return session.url


def finish_topup(session_id: str) -> bool:
    """Turn a paid top-up into a Stripe credit grant. Runs from the success page and the webhook; only once."""
    s = stripe.checkout.Session.retrieve(session_id)
    md = s.metadata.to_dict() if s.metadata else {}
    if s.payment_status != "paid" or md.get("kind") != "topup":
        return False
    amount = int(md["amount_inr"])
    with db.connect() as c:
        cur = c.execute("INSERT OR IGNORE INTO topups(session_id, amount_inr, created_at) VALUES (?,?,?)",
                        (session_id, amount, db.now()))
        if cur.rowcount == 0:
            return True  # already granted
    try:
        grant = stripe.billing.CreditGrant.create(
            customer=s.customer, name=f"Prepaid top-up ₹{amount:,}", category="paid",
            amount={"type": "monetary", "monetary": {"currency": "inr", "value": amount * 100}},
            applicability_config={"scope": {"price_type": "metered"}},
            metadata={"checkout_session": session_id},
            idempotency_key=f"grant-{session_id}",
        )
        db.run("UPDATE topups SET credit_grant_id = ? WHERE session_id = ?", (grant.id, session_id))
    except stripe.StripeError as e:
        log.warning("credit grant failed for %s: %s", session_id, e)
    db.set_setting("payment_problem", "")
    return True


def balance_inr() -> int:
    """Prepaid credit left: top-ups paid minus video minutes checked (Stripe applies the same credit at month end)."""
    paid = db.one("SELECT COALESCE(SUM(amount_inr),0) s FROM topups")["s"]
    used = db.one("SELECT COALESCE(SUM(amount_inr),0) s FROM usage")["s"]
    return int(paid - used)


def sync_alert():
    """One Stripe usage alert at the monthly budget (in minutes). Recreated when the budget changes."""
    cus = db.setting("stripe_customer_id")
    if not cus or not active():
        return
    budget = int(db.setting("monthly_budget_inr", "0"))
    minutes = max(1, budget // PRICE_PER_MINUTE_INR)
    if db.setting("stripe_alert_minutes") == str(minutes) and db.setting("stripe_alert_id"):
        return
    old = db.setting("stripe_alert_id")
    if old:
        try:
            stripe.billing.Alert.archive(old)
        except stripe.StripeError as e:
            log.warning("could not archive old alert: %s", e)
    try:
        alert = stripe.billing.Alert.create(
            alert_type="usage_threshold",
            title=f"Chashma: {minutes} video minutes reached (monthly budget)",
            usage_threshold={
                "gte": minutes,
                "meter": catalog()["meter_id"],
                "recurrence": "one_time",
                "filters": [{"type": "customer", "customer": cus}],
            },
        )
        db.set_setting("stripe_alert_id", alert.id)
        db.set_setting("stripe_alert_minutes", str(minutes))
    except stripe.StripeError as e:
        log.warning("could not create usage alert: %s", e)


# ---------------- usage ----------------

def report_usage(video_id: int):
    """Send one meter event for a checked video. Never raises: the review must not fail because of billing."""
    u = db.one("SELECT * FROM usage WHERE video_id = ?", (video_id,))
    cus = db.setting("stripe_customer_id")
    if not u or u["stripe_status"] == "sent" or not enabled() or not cus or not active():
        return
    ident = u["meter_identifier"]
    if not ident:
        ident = f"chashma-{uuid.uuid4().hex}"
        db.run("UPDATE usage SET meter_identifier = ? WHERE video_id = ?", (ident, video_id))
    try:
        stripe.billing.MeterEvent.create(
            event_name=METER_EVENT,
            payload={"stripe_customer_id": cus, "value": str(u["minutes"])},
            identifier=ident,
            timestamp=int(time.time()),
        )
        db.run("UPDATE usage SET stripe_status = 'sent' WHERE video_id = ?", (video_id,))
    except stripe.StripeError as e:
        msg = str(e)
        if "identifier" in msg and "already" in msg:  # sent before, Stripe kept the first one
            db.run("UPDATE usage SET stripe_status = 'sent' WHERE video_id = ?", (video_id,))
        else:
            log.warning("meter event failed for video %s: %s", video_id, e)
            db.run("UPDATE usage SET stripe_status = 'error' WHERE video_id = ?", (video_id,))


def flush_pending():
    for row in db.q("SELECT video_id FROM usage WHERE stripe_status IN ('pending', 'error')"):
        report_usage(row["video_id"])


def summary() -> dict:
    """What the billing page shows: this month's bill so far and past documents."""
    out = {"upcoming": None, "invoices": [], "error": None}
    cus, sub = db.setting("stripe_customer_id"), db.setting("stripe_subscription_id")
    if not (cus and sub):
        return out
    try:
        up = stripe.Invoice.create_preview(customer=cus, subscription=sub)
        minutes = sum((line.quantity or 0) for line in up.lines.data)
        out["upcoming"] = {"subtotal": up.subtotal / 100, "due": up.amount_due / 100,
                           "credit": (up.subtotal - up.total) / 100, "minutes": minutes}
        for inv in stripe.Invoice.list(customer=cus, limit=12).data:
            if inv.subtotal == 0:
                continue  # empty first invoice of a metered plan: noise for a brand manager
            kind = "Monthly usage" if (inv.billing_reason or "").startswith("subscription") else "Top-up receipt"
            out["invoices"].append({"number": inv.number or "draft", "kind": kind, "subtotal": inv.subtotal / 100,
                                    "due": inv.amount_due / 100, "paid": inv.amount_paid / 100,
                                    "status": inv.status, "url": inv.hosted_invoice_url})
    except stripe.StripeError as e:
        out["error"] = str(e.user_message or e)[:200]
    return out


def bill_now():
    """Close the month now (for the demo): Stripe totals the minutes, applies the prepaid credit and finalises the invoice."""
    sub = stripe.Subscription.modify(db.setting("stripe_subscription_id"),
                                     billing_cycle_anchor={"type": "now"}, proration_behavior="none")
    inv_id = sub.latest_invoice if isinstance(sub.latest_invoice, str) else getattr(sub.latest_invoice, "id", None)
    if inv_id:
        inv = stripe.Invoice.retrieve(inv_id)
        if inv.status == "draft":
            stripe.Invoice.finalize_invoice(inv_id)


def portal_url(base_url: str) -> str | None:
    try:
        s = stripe.billing_portal.Session.create(customer=db.setting("stripe_customer_id"), return_url=f"{base_url}billing")
        return s.url
    except stripe.StripeError as e:
        log.warning("portal unavailable: %s", e)
        return None


# ---------------- webhooks ----------------

FRIENDLY = {
    "checkout.session.completed": "Top-up paid",
    "invoice.paid": "Invoice paid",
    "invoice.payment_failed": "Payment failed",
    "billing.alert.triggered": "Monthly budget reached (Stripe usage alert)",
    "invoice.created": "Invoice created",
    "invoice.finalized": "Invoice finalised",
}


def handle_webhook(payload: bytes, sig: str) -> tuple[int, str]:
    if not STRIPE_WEBHOOK_SECRET:
        return 400, "webhook secret not configured"
    try:
        event = stripe.Webhook.construct_event(payload, sig, STRIPE_WEBHOOK_SECRET)
    except (ValueError, stripe.SignatureVerificationError):
        return 400, "bad signature"
    if db.one("SELECT 1 FROM webhook_events WHERE id = ?", (event.id,)):
        return 200, "duplicate ignored"

    raw = event.data.object
    obj = raw.to_dict() if hasattr(raw, "to_dict") else dict(raw)
    note = ""
    if event.type == "checkout.session.completed" and (obj.get("metadata") or {}).get("kind") == "topup":
        finish_topup(obj["id"])
        note = f"₹{int(obj['metadata']['amount_inr']):,} added as credit"
    elif event.type == "invoice.paid":
        if obj.get("amount_paid", 0) == 0 and obj.get("subtotal", 0) > 0:
            note = f"₹{obj['subtotal'] / 100:,.0f} of video checks, paid from credit (invoice {obj.get('number') or ''})"
        else:
            note = f"₹{obj['amount_paid'] / 100:,.0f} paid (invoice {obj.get('number') or ''})"
    elif event.type == "invoice.payment_failed":
        note = f"₹{obj['amount_due'] / 100:,.0f} could not be charged"
        db.set_setting("payment_problem", "1")
    elif event.type == "billing.alert.triggered":
        note = f"{obj.get('value')} minutes this period"
    if event.type == "invoice.paid":
        db.set_setting("payment_problem", "")
    db.run("INSERT OR IGNORE INTO webhook_events(id, type, note, created_at) VALUES (?,?,?,?)",
           (event.id, event.type, note, db.now()))
    return 200, "ok"


def recent_events(limit: int = 20) -> list[dict]:
    return [dict(r) | {"label": FRIENDLY.get(r["type"], r["type"])}
            for r in db.q("SELECT * FROM webhook_events ORDER BY created_at DESC, rowid DESC LIMIT ?", (limit,))]
