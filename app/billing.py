"""Stripe billing: every video check is a micro-transaction; they add up into one monthly charge.

This follows Stripe's micro-transactions pattern ("let small purchases add up and charge the card once"):
- a Billing Meter that sums SECONDS of video checked, and a metered monthly INR price that divides the
  month's total by 60 and rounds up once (two 20-second videos = 40 seconds = one minute, not two)
- Checkout in subscription mode saves the brand's card once (nothing is charged that day)
- one meter event per checked video (a stored unique identifier, so retries never double count)
- credits: the brand can buy credit packs in Checkout; each becomes a Stripe Billing credit grant
  that pays the monthly bill before the card is charged
- alerts: a second meter counts videos checked; a Stripe usage alert fires after N videos a month
  (default 4; billing.alert.triggered webhook)
- contract reading: a third meter counts each time Claude reads a contract (flat INR fee per read,
  a second metered price on the same plan, so it lands on the same monthly bill)
- creator fees: a Stripe invoice to the brand's finance team for each creator's approved videos
  (sandbox demo; at launch the fee goes straight to the creator through Stripe Connect)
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
from .config import CONTRACT_READ_INR, PRICE_PER_MINUTE_INR, STRIPE_SECRET_KEY, STRIPE_WEBHOOK_SECRET

log = logging.getLogger("chashma.billing")
stripe.api_key = STRIPE_SECRET_KEY

METER_EVENT = "chashma_video_seconds"
PRICE_LOOKUP = f"chashma_seconds_inr_{PRICE_PER_MINUTE_INR}_per_min"
CREDIT_PACKS = [500, 1000, 2000]
COUNT_EVENT = "chashma_video_checks"
READ_EVENT = "chashma_contract_reads"
READ_LOOKUP = f"chashma_contract_read_inr_{CONTRACT_READ_INR}"
PLAN_KEY = f"{PRICE_LOOKUP}+{READ_LOOKUP}"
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
    counter = next((m for m in stripe.billing.Meter.list(status="active", limit=100).auto_paging_iter()
                    if m.event_name == COUNT_EVENT), None)
    if counter is None:
        counter = stripe.billing.Meter.create(
            display_name="Videos checked", event_name=COUNT_EVENT, default_aggregation={"formula": "count"},
            customer_mapping={"type": "by_id", "event_payload_key": "stripe_customer_id"},
        )
    reads = next((m for m in stripe.billing.Meter.list(status="active", limit=100).auto_paging_iter()
                  if m.event_name == READ_EVENT), None)
    if reads is None:
        reads = stripe.billing.Meter.create(
            display_name="Contracts read by AI", event_name=READ_EVENT, default_aggregation={"formula": "count"},
            customer_mapping={"type": "by_id", "event_payload_key": "stripe_customer_id"},
        )
    rprices = stripe.Price.list(lookup_keys=[READ_LOOKUP], active=True, limit=1).data
    read_price = rprices[0] if rprices else stripe.Price.create(
        currency="inr", unit_amount=CONTRACT_READ_INR * 100, billing_scheme="per_unit",
        recurring={"interval": "month", "usage_type": "metered", "meter": reads.id},
        product_data={"name": "Chashma contract reading (AI turns a contract into a checklist)"},
        lookup_key=READ_LOOKUP, nickname=f"INR {CONTRACT_READ_INR} per contract read",
    )
    _catalog.update(meter_id=meter.id, price_id=price.id, count_meter_id=counter.id,
                    read_meter_id=reads.id, read_price_id=read_price.id)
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
        line_items=[{"price": cat["price_id"]}, {"price": cat["read_price_id"]}],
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
    if not sub_id or db.setting("price_checked") == PLAN_KEY:
        return
    try:
        sub = stripe.Subscription.retrieve(sub_id)
        have = {item.price.id for item in sub["items"].data}
        add = [{"price": catalog()[k]} for k in ("price_id", "read_price_id") if catalog()[k] not in have]
        if add:
            stripe.Subscription.modify(sub_id, items=add, proration_behavior="none")
        db.set_setting("price_checked", PLAN_KEY)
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
    """One Stripe usage alert after N videos checked this month (count meter). Recreated when N changes."""
    cus = db.setting("stripe_customer_id")
    if not cus or not active():
        return
    n = max(1, int(db.setting("alert_after_videos", "4") or 4))
    key = f"{COUNT_EVENT}:{n}"
    if db.setting("stripe_alert_key") == key:
        return
    for old in filter(None, db.setting("stripe_alert_ids").split(",")):
        try:
            stripe.billing.Alert.archive(old)
        except stripe.StripeError as e:
            log.warning("could not archive old alert: %s", e)
    try:
        alert = stripe.billing.Alert.create(
            alert_type="usage_threshold",
            title=f"Chashma: {n} videos checked",
            usage_threshold={"gte": n, "meter": catalog()["count_meter_id"], "recurrence": "one_time",
                             "filters": [{"type": "customer", "customer": cus}]},
        )
        db.set_setting("stripe_alert_ids", alert.id)
        db.set_setting("stripe_alert_key", key)
    except stripe.StripeError as e:
        log.warning("could not create usage alert: %s", e)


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
        try:  # second meter: counts videos, drives the "N videos" alert
            stripe.billing.MeterEvent.create(event_name=COUNT_EVENT, payload={"stripe_customer_id": cus},
                                             identifier=f"{ident}-count", timestamp=int(time.time()))
        except stripe.StripeError as e:
            log.warning("count event failed for video %s: %s", video_id, e)
    except stripe.StripeError as e:
        log.warning("meter event failed for video %s: %s", video_id, e)
        db.run("UPDATE usage SET stripe_status = 'error' WHERE video_id = ?", (video_id,))


def report_contract_read(read_id: int):
    """One meter event per AI contract read (flat fee). Never raises."""
    r = db.one("SELECT * FROM contract_reads WHERE id = ?", (read_id,))
    cus = db.setting("stripe_customer_id")
    if not r or r["stripe_status"] == "sent" or not enabled() or not cus or not active():
        return
    ensure_current_price()
    ident = r["meter_identifier"] or f"chashma-read-{uuid.uuid4().hex}"
    db.run("UPDATE contract_reads SET meter_identifier = ? WHERE id = ?", (ident, read_id))
    try:
        stripe.billing.MeterEvent.create(event_name=READ_EVENT, payload={"stripe_customer_id": cus},
                                         identifier=ident, timestamp=int(time.time()))
        db.run("UPDATE contract_reads SET stripe_status = 'sent' WHERE id = ?", (read_id,))
    except stripe.StripeError as e:
        log.warning("contract read event failed for %s: %s", read_id, e)
        db.run("UPDATE contract_reads SET stripe_status = 'error' WHERE id = ?", (read_id,))


def flush_pending():
    for row in db.q("SELECT video_id FROM usage WHERE stripe_status IN ('pending', 'error')"):
        report_usage(row["video_id"])
    for row in db.q("SELECT id FROM contract_reads WHERE stripe_status IN ('pending', 'error')"):
        report_contract_read(row["id"])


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


# ---------------- creator fees: Stripe invoice to the brand's finance team ----------------

def finance_customer() -> str:
    """The brand's finance or accounts team, as its own Stripe customer (receives creator-fee invoices)."""
    name = db.setting("finance_name") or f"{db.setting('brand_name') or 'Brand'} Finance"
    email = db.setting("finance_email") or "finance@brand.example"
    fid = db.setting("stripe_finance_customer_id")
    if fid:
        stripe.Customer.modify(fid, name=name, email=email)
        return fid
    fid = stripe.Customer.create(name=name, email=email, metadata={"app": "chashma", "role": "finance"}).id
    db.set_setting("stripe_finance_customer_id", fid)
    return fid


def creator_account(creator: dict) -> str | None:
    """The creator's own Stripe account (Stripe Connect). Created the first time they are invoiced.
    Payments on their invoices are forwarded there, so Chashma never holds creator money."""
    if creator.get("stripe_account_id"):
        return creator["stripe_account_id"]
    try:
        acct = stripe.Account.create(type="standard", country="IN",
                                     email=f"creator-{creator['id']}@creators.chashma.test",
                                     business_profile={"name": creator["name"][:80]},
                                     metadata={"app": "chashma", "creator_id": str(creator["id"])})
    except stripe.StripeError as e:
        log.warning("could not create a Stripe account for creator %s: %s", creator["id"], e)
        return None
    db.run("UPDATE creators SET stripe_account_id = ? WHERE id = ?", (acct.id, creator["id"]))
    return acct.id


def creator_onboarding_url(creator: dict, base_url: str) -> str | None:
    acct = creator_account(creator)
    if not acct:
        return None
    link = stripe.AccountLink.create(account=acct, type="account_onboarding",
                                     refresh_url=f"{base_url}creators/{creator['id']}",
                                     return_url=f"{base_url}creators/{creator['id']}?onboarded=1")
    return link.url


def creator_account_status(acct_id: str | None) -> str:
    if not acct_id or not enabled():
        return "none"
    try:
        a = stripe.Account.retrieve(acct_id)
        return "ready" if a.charges_enabled or (a.capabilities and a.capabilities.to_dict().get("transfers") == "active") else "pending"
    except stripe.StripeError:
        return "pending"


def send_creator_invoice(contract: dict, creator: dict, sku_code: str, videos: list[dict], fee_inr: int,
                         po_number: str = "") -> dict:
    """One Stripe invoice to finance: a line per approved video, due in 30 days, finalised so it has a
    hosted page and PDF. Finance pays it on Stripe's page or by bank transfer (then marked paid)."""
    fid = finance_customer()
    dest = creator_account(creator)
    fields = [{"name": "Creator", "value": f"{creator['name']} {creator['handle']} ({creator['country']})"[:140]},
              {"name": "Contract", "value": contract["title"][:140]}]
    if po_number:
        fields.append({"name": "PO number", "value": po_number[:140]})
    inv = stripe.Invoice.create(
        customer=fid, collection_method="send_invoice", days_until_due=30, currency="inr",
        pending_invoice_items_behavior="exclude",
        description=(f"Fee owed to creator {creator['name']} for {len(videos)} approved sponsored video(s) "
                     f"({contract['title']})."
                     + (" Your payment goes straight to the creator's own Stripe account (Stripe Connect). Chashma does not hold this money."
                        if dest else " Pay the creator directly.")),
        custom_fields=fields + ([{"name": "Paid to", "value": f"{creator['name']} (creator's Stripe account)"[:140]}] if dest else []),
        footer="Chashma prepares this invoice for the brand. The money is paid to the creator, never to Chashma.",
        **({"transfer_data": {"destination": dest}} if dest else {}),
        metadata={"app": "chashma", "kind": "creator_fee", "contract_id": str(contract["id"]), "creator": creator["name"]},
    )
    for v in videos:
        stripe.InvoiceItem.create(customer=fid, invoice=inv.id, amount=fee_inr * 100, currency="inr",
                                  description=f"Approved video: {v['filename']} ({sku_code})")
    inv = stripe.Invoice.finalize_invoice(inv.id)
    emailed = True
    try:
        stripe.Invoice.send_invoice(inv.id)  # Stripe emails it to finance (sandbox: only to your Stripe team's emails)
    except stripe.StripeError as e:
        emailed = False
        log.warning("invoice %s not emailed: %s", inv.id, e)
    return {"id": inv.id, "number": inv.number, "total": inv.total // 100, "emailed": emailed, "to_creator": bool(dest),
            "hosted_url": inv.hosted_invoice_url, "pdf_url": inv.invoice_pdf}


def mark_creator_invoice_paid(stripe_invoice_id: str):
    """Finance paid by bank transfer: record it on the Stripe invoice (fires invoice.paid)."""
    stripe.Invoice.pay(stripe_invoice_id, paid_out_of_band=True)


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
    "invoice.paid": "Invoice paid",
    "invoice.payment_action_required": "Monthly bill ready: waiting for your approval",
    "invoice.payment_failed": "Card payment attempt",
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
    elif event.type == "invoice.paid" and (obj.get("metadata") or {}).get("kind") == "creator_fee":
        db.run("UPDATE creator_invoices SET status = 'paid', paid_at = COALESCE(paid_at, ?) WHERE stripe_invoice_id = ?",
               (db.now(), obj["id"]))
        note = f"Creator fee for {(obj.get('metadata') or {}).get('creator', 'a creator')}: ₹{obj.get('total', 0) / 100:,.0f} (invoice {obj.get('number') or ''})"
    elif event.type == "invoice.paid":
        if obj.get("subtotal", 0) == 0:
            return 200, "empty invoice ignored"
        credit = (obj.get("subtotal", 0) - obj.get("amount_due", 0)) / 100
        note = f"₹{obj['amount_paid'] / 100:,.2f} paid by card" + (f", ₹{credit:,.2f} from credit" if credit > 0 else "") + f" (invoice {obj.get('number') or ''})"
        db.set_setting("payment_problem", "")
    elif event.type == "invoice.payment_action_required":
        note = f"₹{obj['amount_due'] / 100:,.2f}: approve it on the Billing page"
    elif event.type == "invoice.payment_failed":
        if _waiting_for_approval(obj["id"]):
            # Indian cards: Stripe reports "the bank wants the brand to approve" as a failed attempt too.
            # That is not a failure; invoice.payment_action_required covers it.
            note = f"₹{obj['amount_due'] / 100:,.2f}: waiting for your approval (not a failure)"
        else:
            note = f"₹{obj['amount_due'] / 100:,.2f} could not be charged"
            db.set_setting("payment_problem", "1")
    elif event.type == "billing.alert.triggered":
        alert = obj.get("alert") or {}
        note = alert.get("title") or "Usage alert"
    db.run("INSERT OR IGNORE INTO webhook_events(id, type, note, created_at) VALUES (?,?,?,?)",
           (event.id, event.type, note, db.now()))
    return 200, "ok"


def _waiting_for_approval(invoice_id: str) -> bool:
    """True when the invoice's payment only needs the cardholder's 3D Secure approval."""
    try:
        for p in stripe.InvoicePayment.list(invoice=invoice_id, limit=5).data:
            pi = (p.payment.to_dict() or {}).get("payment_intent")
            if pi and stripe.PaymentIntent.retrieve(pi if isinstance(pi, str) else pi["id"]).status == "requires_action":
                return True
    except stripe.StripeError as e:
        log.warning("could not read payment for %s: %s", invoice_id, e)
    return False


def recent_events(limit: int = 20) -> list[dict]:
    return [dict(r) | {"label": FRIENDLY.get(r["type"], r["type"])}
            for r in db.q("SELECT * FROM webhook_events ORDER BY created_at DESC, rowid DESC LIMIT ?", (limit,))]
