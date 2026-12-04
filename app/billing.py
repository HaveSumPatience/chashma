"""Stripe billing: every video check is a micro-transaction; they add up into one monthly charge.

This follows Stripe's micro-transactions pattern ("let small purchases add up and charge the card once"):
- a Billing Meter that sums SECONDS of video checked, and a metered monthly INR price that divides the
  month's total by 60 and rounds up once (two 20-second videos = 40 seconds = one minute, not two)
- Checkout in subscription mode saves the brand's card once (nothing is charged that day)
- one meter event per checked video (a stored unique identifier, so retries never double count)
- credits: the brand can buy credit packs in Checkout; each becomes a Stripe Billing credit grant
  that pays the monthly bill before the card is charged
- alerts: Stripe usage alerts at 80% and 100% of the monthly budget (billing.alert.triggered webhooks)
- at period end Stripe totals the seconds into one invoice, applies credits, and charges the card
- webhooks verified with the signing secret and stored once per event id

India note: this sandbox is an Indian account, so test with the India card 4000 0035 6000 0008.
Indian rules make the brand approve each automatic card charge once (3D Secure), so the monthly
invoice may wait for one click on Stripe's invoice page: one approval for the whole month.
"""
import logging
import time
import uuid

import stripe

from . import db
from .config import PRICE_PER_MINUTE_INR, STRIPE_SECRET_KEY, STRIPE_WEBHOOK_SECRET

log = logging.getLogger("chashma.billing")
stripe.api_key = STRIPE_SECRET_KEY

METER_EVENT = "chashma_video_seconds"
PRICE_LOOKUP = f"chashma_seconds_inr_{PRICE_PER_MINUTE_INR}_per_min"
CREDIT_PACKS = [500, 1000, 2000]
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
            display_name="Video seconds checked",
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
            unit_amount=PRICE_PER_MINUTE_INR * 100,  # paise per started minute of the month's total
            billing_scheme="per_unit",
            transform_quantity={"divide_by": 60, "round": "up"},  # seconds -> minutes, rounded once per bill
            recurring={"interval": "month", "usage_type": "metered", "meter": meter.id},
            product_data={"name": "Chashma video checks (billed by the second, per minute)"},
            lookup_key=PRICE_LOOKUP,
            nickname=f"INR {PRICE_PER_MINUTE_INR} per minute, measured in seconds",
        )
    _catalog.update(meter_id=meter.id, price_id=price.id)
    return _catalog


# ---------------- plan ----------------

def account() -> dict:
    return {
        "brand_name": db.setting("brand_name"),
        "email": db.setting("brand_email"),
        "customer_id": db.setting("stripe_customer_id"),
        "subscription_id": db.setting("stripe_subscription_id"),
    }


def active() -> bool:
    return bool(db.setting("stripe_subscription_id"))


def start_checkout(brand_name: str, email: str, base_url: str) -> str:
    """Stripe Checkout in subscription mode: saves the card, charges nothing today."""
    cat = catalog()
    db.set_setting("brand_name", brand_name)
    db.set_setting("brand_email", email)
    cus_id = db.setting("stripe_customer_id")
    if not cus_id:
        cus_id = stripe.Customer.create(name=brand_name, email=email, metadata={"app": "chashma"}).id
        db.set_setting("stripe_customer_id", cus_id)
    session = stripe.checkout.Session.create(
        mode="subscription",
        customer=cus_id,
        line_items=[{"price": cat["price_id"]}],
        success_url=f"{base_url}billing/done?session_id={{CHECKOUT_SESSION_ID}}",
        cancel_url=f"{base_url}billing?cancelled=1",
        metadata={"app": "chashma"},
    )
    return session.url


def finish_checkout(session_id: str) -> bool:
    """Called from the success page and from the webhook; safe to run twice."""
    s = stripe.checkout.Session.retrieve(session_id)
    if s.status != "complete":
        return False
    md = s.metadata.to_dict() if s.metadata else {}
    if md.get("kind") == "credits":
        return finish_credits(s)
    if not s.subscription:
        return False
    db.set_setting("stripe_customer_id", s.customer)
    db.set_setting("stripe_subscription_id", s.subscription)
    sync_alert()
    flush_pending()
    return True


def ensure_current_price():
    """A plan started before per-second billing gets the per-second price added (old usage still bills)."""
    sub_id = db.setting("stripe_subscription_id")
    if not sub_id or db.setting("price_checked") == PRICE_LOOKUP:
        return
    try:
        sub = stripe.Subscription.retrieve(sub_id)
        if all(item.price.id != catalog()["price_id"] for item in sub["items"].data):
            stripe.Subscription.modify(sub_id, items=[{"price": catalog()["price_id"]}], proration_behavior="none")
        db.set_setting("price_checked", PRICE_LOOKUP)
        sync_alert()
    except stripe.StripeError as e:
        log.warning("could not update plan price: %s", e)


# ---------------- credits ----------------

def start_credits(amount_inr: int, base_url: str) -> str:
    """Buy a credit pack in Checkout (paid on the spot). The credit pays the monthly bill before the card."""
    session = stripe.checkout.Session.create(
        mode="payment",
        customer=db.setting("stripe_customer_id"),
        line_items=[{"quantity": 1, "price_data": {
            "currency": "inr", "unit_amount": amount_inr * 100,
            "product_data": {"name": f"Chashma top-up (₹{amount_inr:,})",
                             "description": f"About {amount_inr // PRICE_PER_MINUTE_INR} minutes of video checks"}}}],
        invoice_creation={"enabled": True},
        success_url=f"{base_url}billing/done?session_id={{CHECKOUT_SESSION_ID}}",
        cancel_url=f"{base_url}billing?cancelled=1",
        metadata={"app": "chashma", "kind": "credits", "amount_inr": str(amount_inr)},
    )
    return session.url


def finish_credits(s) -> bool:
    if s.payment_status != "paid":
        return False
    amount = int(s.metadata.to_dict()["amount_inr"])
    with db.connect() as c:
        if c.execute("INSERT OR IGNORE INTO topups(session_id, amount_inr, created_at) VALUES (?,?,?)",
                     (s.id, amount, db.now())).rowcount == 0:
            return True  # already granted
    try:
        grant = stripe.billing.CreditGrant.create(
            customer=s.customer, name=f"Top-up ₹{amount:,}", category="paid",
            amount={"type": "monetary", "monetary": {"currency": "inr", "value": amount * 100}},
            applicability_config={"scope": {"price_type": "metered"}},
            metadata={"checkout_session": s.id},
            idempotency_key=f"grant-{s.id}",
        )
        db.run("UPDATE topups SET credit_grant_id = ? WHERE session_id = ?", (grant.id, s.id))
    except stripe.StripeError as e:
        log.warning("credit grant failed for %s: %s", s.id, e)
    return True


def credit_balance_inr() -> float | None:
    """Credit left, as Stripe reports it (it goes down when a monthly bill is settled)."""
    cus = db.setting("stripe_customer_id")
    if not cus:
        return None
    try:
        bal = stripe.billing.CreditBalanceSummary.retrieve(
            customer=cus, filter={"type": "applicability_scope", "applicability_scope": {"price_type": "metered"}})
        return sum(b.available_balance.monetary.value for b in bal.balances) / 100 if bal.balances else 0.0
    except stripe.StripeError as e:
        log.warning("credit balance unavailable: %s", e)
        return None


def sync_alert():
    """Stripe usage alerts at 80% and 100% of the monthly budget (in seconds). Recreated when the budget changes."""
    cus = db.setting("stripe_customer_id")
    if not cus or not active():
        return
    budget = int(db.setting("monthly_budget_inr", "0"))
    full = max(1, budget * 60 // PRICE_PER_MINUTE_INR)  # seconds of video the budget buys (₹4 = 12 s)
    key = f"{METER_EVENT}:{full}"
    if db.setting("stripe_alert_key") == key:
        return
    for old in filter(None, db.setting("stripe_alert_ids").split(",")):
        try:
            stripe.billing.Alert.archive(old)
        except stripe.StripeError as e:
            log.warning("could not archive old alert: %s", e)
    ids = []
    for share, label in ((0.8, "80% of"), (1.0, "")):
        try:
            alert = stripe.billing.Alert.create(
                alert_type="usage_threshold",
                title=f"Chashma: {label + ' ' if label else ''}monthly budget reached".replace("  ", " "),
                usage_threshold={"gte": int(full * share), "meter": catalog()["meter_id"], "recurrence": "one_time",
                                 "filters": [{"type": "customer", "customer": cus}]},
            )
            ids.append(alert.id)
        except stripe.StripeError as e:
            log.warning("could not create usage alert: %s", e)
    db.set_setting("stripe_alert_ids", ",".join(ids))
    db.set_setting("stripe_alert_key", key)


# ---------------- usage: one meter event per checked video ----------------

def report_usage(video_id: int):
    """Send one meter event for a checked video. Never raises: the review must not fail because of billing."""
    u = db.one("SELECT * FROM usage WHERE video_id = ?", (video_id,))
    cus = db.setting("stripe_customer_id")
    if not u or u["stripe_status"] == "sent" or not enabled() or not cus or not active():
        return
    ensure_current_price()
    ident = u["meter_identifier"]
    if not ident:
        ident = f"chashma-{uuid.uuid4().hex}"
        db.run("UPDATE usage SET meter_identifier = ? WHERE video_id = ?", (ident, video_id))
    try:
        stripe.billing.MeterEvent.create(
            event_name=METER_EVENT,
            payload={"stripe_customer_id": cus, "value": str(u["seconds"] or u["minutes"] * 60)},
            identifier=ident,
            timestamp=int(time.time()),
        )
        db.run("UPDATE usage SET stripe_status = 'sent' WHERE video_id = ?", (video_id,))
    except stripe.StripeError as e:
        log.warning("meter event failed for video %s: %s", video_id, e)
        db.run("UPDATE usage SET stripe_status = 'error' WHERE video_id = ?", (video_id,))


def flush_pending():
    for row in db.q("SELECT video_id FROM usage WHERE stripe_status IN ('pending', 'error')"):
        report_usage(row["video_id"])


def summary() -> dict:
    """What the billing page shows: this month's bill so far, the saved card, and past invoices."""
    out = {"upcoming": None, "invoices": [], "card": None, "awaiting": None, "error": None, "credit": None}
    cus, sub = db.setting("stripe_customer_id"), db.setting("stripe_subscription_id")
    if not (cus and sub):
        return out
    try:
        s = stripe.Subscription.retrieve(sub)
        if s.default_payment_method:
            pm = stripe.PaymentMethod.retrieve(s.default_payment_method)
            out["card"] = f"{pm.card.brand.title()} ending {pm.card.last4}"
        up = stripe.Invoice.create_preview(customer=cus, subscription=sub)
        out["upcoming"] = {"subtotal": up.subtotal / 100, "due": up.amount_due / 100,
                           "credit_used": (up.subtotal - up.amount_due) / 100, "period_end": up.period_end}
        out["credit"] = credit_balance_inr()
        for inv in stripe.Invoice.list(customer=cus, limit=12).data:
            if inv.subtotal == 0:
                continue  # the empty first invoice of a metered plan is noise for a brand manager
            kind = "Monthly bill" if (inv.billing_reason or "").startswith("subscription") else "Top-up receipt"
            row = {"number": inv.number or "draft", "total": inv.subtotal / 100, "due": inv.amount_due / 100, "status": inv.status, "kind": kind,
                   "credit_used": (inv.subtotal - inv.amount_due) / 100 if kind == "Monthly bill" else 0,
                   "url": inv.hosted_invoice_url,
                   "date": time.strftime("%d %b %Y", time.gmtime(inv.created))}
            out["invoices"].append(row)
            if inv.status == "open" and inv.amount_due > 0 and not out["awaiting"]:
                out["awaiting"] = row
    except stripe.StripeError as e:
        out["error"] = str(e.user_message or e)[:200]
    return out


def close_month():
    """Close the billing period now (for the demo). Stripe totals the minutes into one invoice and
    charges the saved card; with an Indian card the brand approves it once on Stripe's invoice page."""
    flush_pending()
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
    "checkout.session.completed": "Checkout completed",
    "invoice.paid": "Monthly bill paid",
    "invoice.payment_action_required": "Monthly bill ready: waiting for your approval",
    "invoice.payment_failed": "Payment failed",
    "billing.alert.triggered": "Monthly budget reached (Stripe usage alert)",
}
WEBHOOK_EVENTS = list(FRIENDLY)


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
    if event.type == "checkout.session.completed":
        finish_checkout(obj["id"])
        md = obj.get("metadata") or {}
        note = f"Top-up: ₹{int(md['amount_inr']):,} added as credit" if md.get("kind") == "credits" else "Card saved, plan started"
    elif event.type == "invoice.paid":
        if obj.get("subtotal", 0) == 0:
            return 200, "empty invoice ignored"
        credit = (obj.get("subtotal", 0) - obj.get("amount_due", 0)) / 100
        note = f"₹{obj['amount_paid'] / 100:,.2f} paid by card" + (f", ₹{credit:,.2f} from credit" if credit > 0 else "") + f" (invoice {obj.get('number') or ''})"
        db.set_setting("payment_problem", "")
    elif event.type == "invoice.payment_action_required":
        note = f"₹{obj['amount_due'] / 100:,.2f}: approve it on the Billing page"
    elif event.type == "invoice.payment_failed":
        note = f"₹{obj['amount_due'] / 100:,.2f} could not be charged"
        db.set_setting("payment_problem", "1")
    elif event.type == "billing.alert.triggered":
        alert = obj.get("alert") or {}
        note = alert.get("title") or "Usage alert"
    db.run("INSERT OR IGNORE INTO webhook_events(id, type, note, created_at) VALUES (?,?,?,?)",
           (event.id, event.type, note, db.now()))
    return 200, "ok"


def recent_events(limit: int = 20) -> list[dict]:
    return [dict(r) | {"label": FRIENDLY.get(r["type"], r["type"])}
            for r in db.q("SELECT * FROM webhook_events ORDER BY created_at DESC, rowid DESC LIMIT ?", (limit,))]
