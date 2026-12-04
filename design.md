# Chashma: design

Version 0.3, 4 Dec 2026. Status: **flow agreed, build in progress.**
Showcase: Sat 5 Dec 2026, Chennai, 10:00 to 16:00. Builder: solo. Organisers confirmed Chashma is fine.
Architecture diagrams: [architecture.html](architecture.html) (shows the full v0.1 vision, including Metronome).

*Chashma* is Hindi for spectacles. Earlier working name: BriefLock.

---

## 0. What we are building (agreed 4 Dec, supersedes the older sections where they differ)

Decisions: organisers are fine with Chashma; build starts now; currency is **INR only**; no Metronome; no welcome credits; hosting on Render (free web service from a GitHub repo), with the same app also running on the laptop for the showcase.

### 0.1 Core use case (built and tested with fake AI on 4 Dec)
1. **Brand manager** adds **SKUs** (with a description of the packaging, so the AI can recognise it) and **creator profiles** (platform, country, followers).
2. **Contract:** the manager attaches a contract (pasted text or PDF) to a creator and a SKU. Claude turns it into a **JSON checklist**: each condition has an id (for example `product_displayed`, `product_on_screen_20s`, `disclosure_shown`), a kind, and who checks it (AI, code, or a human). Top-level fields: videos required, fee per video, deadline.
3. **Lock:** the manager reviews or edits the JSON, then locks it. A SHA-256 fingerprint is stored; a locked contract cannot change, and videos can only be uploaded against a locked contract.
4. **Pre-flight cost warning:** uploading one or many videos first shows their total length, billed minutes, cost in INR, and the effect on the monthly budget. Over budget: "check the ones that fit", "check all anyway", or cancel. Nothing is checked or charged before this step.
5. **AI review:** up to 20 frames sampled evenly (about one every 1.5 s for shorts), plus caption and SKU description, go to Claude (structured output). For each condition: met, not met, or "needs you", with start and end seconds and a 2 to 3 line explanation. Video length is checked by code; spoken items go to a human (no audio yet).
6. **Human decides:** the review page has a player; every condition has a clickable time that jumps the video there, an evidence frame, and (for YouTube or Shorts links) a YouTube link opening at that second. The manager can override any condition and then approves or rejects the video. The AI never decides.
7. **Payout statement:** approved videos (up to the number in the contract) times the fee per video, per creator.
8. **Cost control:** the same file under the same locked contract is never sent to the AI twice and never billed twice.

### 0.2 Stripe (built and tested on the sandbox, 4 Dec)
Follows the Micro-Transactions pattern in Stripe's "Problems to Build": "let small purchases add up and charge the card once".
- **Meter and price:** a sum **Billing Meter** (`chashma_video_minutes`) on a **metered monthly price** (INR 20 per started minute), created by the app on first use.
- **Save the card once:** Checkout in subscription mode; nothing is charged that day.
- **Each check is a micro-transaction:** one **meter event** per checked video, with a stored unique identifier; the Billing page lists every charge (creator, SKU, video, minutes, amount, recorded by Stripe).
- **One charge a month:** the subscription invoice totals the minutes and charges the saved card. "Close this month now" does this on demand for the demo.
- **India:** the sandbox is an Indian individual account. 4242 and any non-INR currency are refused ("only registered Indian businesses can accept international payments"). The India test card 4000 0035 6000 0008 works; Indian rules make the brand approve each automatic charge once, so the monthly invoice shows "Approve and pay" (Stripe invoice page, one 3D Secure step). Tested end to end: card saved, 3 minutes metered, month closed, INR 60 invoice paid.
- **Warnings:** the cost check before any video is checked compares the batch with the monthly budget; a Stripe usage alert fires at the budget.
- **Webhooks:** verified, each event stored once, shown to the manager as "Payment updates from Stripe".
- **Not used:** Connect (cross-border creator accounts are refused for an Indian platform; the payout statement stays), Metronome (sign-in failed), prepaid top-ups (replaced by the pattern above).

### 0.3 Test material
Two Red Camel videos filmed by the user: one that meets the made-up contract and one that fails it. All briefs and brands are made up.

### 0.4 Still to do
1. Real Claude test on the two Red Camel videos (pass and fail) (a few rupees of credits each; USD 10 credit available).
2. Render deploy (public repo: github.com/HaveSumPatience/chashma).
3. A short run-through.

---

## 1. What it is

Brands that pay many small creators cannot watch every sponsored video. Chashma checks each video against a **deal record that the brand and the creator both locked**, and points to the exact second for every result. The brand pays per minute of video checked, so a quiet month costs little and a launch month costs more.

**Track:** Micro-Transactions (small units added up and charged once). Usage-Based fits too.

**Customer (named, abroad):** "Red Camel", a fictional new energy drink brand selling in the UK and Germany, running 250 small creators. Real-world buyers: drink, skin care and snack brands, small agencies, later small game publishers.

**Unit:** one minute of video checked (light or deep), plus one deal set up.

**Rough price:** USD 215 in a launch month, USD 12.90 in a quiet month (section 7).

## 2. Goals for Saturday

1. A judge films a 10 second ad with a can on stage, uploads it, and sees results with exact seconds in under a minute.
2. The locked brief is visible: the brand tries to change a rule after the creator accepted, and the software refuses.
3. Claim Recall: one search finds every video that makes a banned claim in a given country.
4. Metronome counts the minutes by depth and country; a Stripe invoice is paid with test card 4242; a webhook unlocks the brand's monthly report.

**Not goals for Saturday:** real social platform integrations, paying creators, multi-user logins, production security, mobile apps.

## 3. Rules the software cannot break

| # | Rule | Where it is enforced |
|---|---|---|
| R1 | A deal can be checked only after **both** sides accepted the same version. | `deals` service: check refuses if `brand_accepted_hash != creator_accepted_hash` |
| R2 | An accepted version can never be edited. A change creates a new version that both must accept again. | Deal versions are insert-only; version id = SHA-256 of the canonical JSON |
| R3 | No "fail" without evidence: rule id, start and end second, and a frame or transcript line. | Verdict schema; a result without evidence is stored as "needs review" |
| R4 | The AI never makes the final call on a dispute. "Unsure" goes to a person. | Lane router |
| R5 | No rule may demand a positive opinion. | Brief linter blocks rules such as "must say it is the best" |
| R6 | A campaign cannot exceed its spend cap: deep checks pause at the cap (light checks continue). | Metronome spend alert webhook sets `campaign.deep_paused` |
| R7 | We never hold or pass on creator money. | No Connect, no payouts in the code at all |

## 4. User flows

### 4.1 Brand: set up a deal
1. Brand uploads the creator contract PDF.
2. The AI reads it and fills in a draft deal record (section 5.1). The brand edits anything wrong.
3. The brief linter flags rules that cannot be measured ("sound excited") or are not allowed (R5). The brand fixes or removes them.
4. Brand accepts: the version is hashed and locked on the brand side. Meter event: `deal_setup` (1).
5. The app creates a private link for the creator.

### 4.2 Creator: accept and submit
1. Creator opens the link (no login for the demo), sees the brief in plain words with the rules, country and dates.
2. Creator accepts the same version (R1). The deal is now locked.
3. Creator uploads a draft video (MP4/MOV, up to 3 minutes for the demo).
4. Creator sees each rule as pass, fail (with the second) or "being reviewed".
5. Creator can fix and re-upload. Each upload is a new check and is billed.

### 4.3 Check pipeline
1. Extract audio and frames with ffmpeg. Light: 1 frame every 2 s at 512 px wide. Deep: 1 frame per second at 1024 px.
2. Transcribe audio locally with faster-whisper, with word timestamps.
3. Plain-code checks: caption and on-screen disclosure words for the country, discount code, link, video length, posting window.
4. AI checks (Claude, structured output): which SKU is shown and when; per-frame "product visible" so code can add up seconds on screen; claims said or shown, matched to allowed and banned claims; off-limits items (competitor products, alcohol).
5. Lane router: all pass = **pass**; any plain-code fail or confident AI fail = **back to creator**; any AI "unsure" = **review queue** for the brand.
6. Store the transcript and frame descriptions in a search index (for Claim Recall).
7. Send one usage event to Metronome: minutes rounded up, with depth, market, SKU and campaign.

### 4.4 Brand: Claim Recall
1. Brand types a claim and a country: "boosts focus", Germany.
2. Full-text search over stored transcripts and frame text finds candidates.
3. The AI confirms each candidate (same meaning, not just same words) and gives the second.
4. The brand sees the list and clicks "notify creators"; each creator sees a notice on their deal page.

### 4.5 Billing
1. **Onboarding:** brand saves a card with Stripe Checkout in setup mode. Webhook `checkout.session.completed` marks the account active. Checks are refused until then.
2. **During the month:** each check sends a usage event to Metronome. The billing panel shows live spend per campaign from Metronome.
3. **Spend cap:** a Metronome spend alert per campaign calls our webhook; the app pauses deep checks (R6).
4. **Month end:** Metronome finalises the invoice and sends it to Stripe, which charges the saved card. Webhook `invoice.paid` unlocks the monthly compliance report; `invoice.payment_failed` pauses new checks.
5. **Demo shortcut:** a "Close month" button (section 9, open question 3).

## 5. Data model (SQLite)

### 5.1 Deal record (the locked object)
```json
{
  "deal_id": "dl_...",
  "version": 3,
  "brand": "Red Camel UK Ltd",
  "creator_handle": "@ana.runs",
  "market": "DE",
  "language": "de",
  "currency": "EUR",
  "sku": {"code": "RC-ZERO-330", "name": "Red Camel Zero 330 ml", "reference_images": ["sku/rc-zero-front.jpg"]},
  "campaign": "summer-launch",
  "reach_band": "10k-50k",
  "check_depth": "light",
  "dates": {"post_from": "2026-12-10", "post_by": "2026-12-20", "usage_rights_until": "2027-03-31"},
  "fee": {"amount": 300, "currency": "EUR"},
  "rules": [
    {"id": "R-disclose", "kind": "code", "text": "Disclosure 'Anzeige' or 'Werbung' at the start of the caption and on screen in the first 3 s"},
    {"id": "R-onscreen", "kind": "ai_measure", "text": "Can visible for at least 3 s in total"},
    {"id": "R-claim-ban", "kind": "ai_judge", "text": "Must not say 'sugar-free' or 'boosts focus'"},
    {"id": "R-code", "kind": "code", "text": "Say or show code CAMEL15"}
  ],
  "source_contract": "contracts/ana-runs.pdf",
  "brand_accepted_hash": "sha256:...",
  "creator_accepted_hash": "sha256:..."
}
```

### 5.2 Tables
| Table | Key columns |
|---|---|
| `brands` | id, name, market, stripe_customer_id, metronome_customer_id, active |
| `deals` | id, brand_id, creator_handle, current_version |
| `deal_versions` | deal_id, version, json, hash, brand_accepted_at, creator_accepted_at (insert-only) |
| `checks` | id, deal_id, version_hash, depth, minutes, status, lane, created_at |
| `verdicts` | check_id, rule_id, result (pass, fail, unsure), start_s, end_s, evidence_text, frame_path, confidence |
| `segments` | check_id, start_s, end_s, text, source (speech, screen, caption); FTS5 index |
| `notices` | deal_id, kind (recall, review), text, created_at |
| `usage_log` | check_id, metronome_transaction_id, sent_at (de-duplication) |
| `webhook_events` | provider, event_id (unique), type, received_at (de-duplication) |

## 6. Tech stack

| Part | Choice | Why |
|---|---|---|
| Server | Python 3.14, FastAPI, Uvicorn | Quick, typed, one process |
| Pages | Jinja2 templates + plain JavaScript, no build step | Fastest for a solo build |
| Database | SQLite with FTS5 | Zero setup; full-text search built in |
| Video | `imageio-ffmpeg` (bundles ffmpeg) | ffmpeg is not installed on this PC |
| Speech to text | `faster-whisper`, model `small`, on CPU | Claude does not take audio; local means no extra key |
| AI | Anthropic Python SDK, structured outputs | Contract reading (PDF input), frame analysis, claim matching |
| Billing | `metronome-sdk` + `stripe` Python SDKs | Rating in Metronome, money in Stripe |
| Webhooks in dev | Stripe CLI `stripe listen` | Forwards sandbox events to localhost |

**AI model:** Claude Opus 5.5 (`claude-opus-5-5`) for everything by default, effort set explicitly, with server-side fallbacks on refusals. Cost per check is roughly USD 0.05 per light minute and USD 0.20 per deep minute (estimate), so deep checks at USD 0.30 leave a thin margin. Switching light checks to Claude Haiku 5.5 would cut cost about 40 times; that is your call (open question 5).

## 7. Pricing and Stripe / Metronome setup

### 7.1 Price list (USD, assumptions)
| Charge | Unit | Price |
|---|---|---|
| Deal set-up | per deal locked | 0.50 |
| Light check | per video minute | 0.10 |
| Deep check | per video minute | 0.30 |
| Still-live check (later, not in demo) | per check | 0.01 |

Launch month: 250 deals 125 + 400 light min 40 + 100 deep min 30 + 2,000 still-live 20 = **USD 215**. Quiet month: **USD 12.90**.

### 7.2 Metronome
- **Billable metric `video_minutes`:** SUM of `minutes`; group keys `[depth, market, sku, campaign]` (fixed at creation, cannot be edited later).
- **Billable metric `deal_setups`:** COUNT.
- **Product "Video check":** pricing group key `depth` (light 0.10, deep 0.30); presentation group keys `sku`, `campaign` so the invoice has one line per product and campaign.
- **Rate card:** USD. One Metronome customer per brand entity (Red Camel UK, Red Camel DE), each with a contract on the rate card.
- **Events:** `transaction_id = check id` so a retried send is never billed twice.
- **Alert:** spend threshold per campaign (filtered by group value) with a webhook to us.

### 7.3 Stripe
- Customer per brand entity; prices in USD (the sandbox defaults to INR, so set USD explicitly).
- Checkout in **setup mode** to save the card.
- Invoices arrive from Metronome; collection `charge_automatically`.
- Webhooks: `checkout.session.completed`, `invoice.paid`, `invoice.payment_failed`. Signatures verified, duplicates ignored.
- Metronome waits up to one hour before Stripe charges an invoice; for the demo the app confirms the payment itself.

### 7.4 Fallback if Metronome cannot reach the Stripe sandbox
Use Stripe Billing meters only: meters `light_minutes`, `deep_minutes`, `deal_setups`, each on a metered price, plus a billing threshold. SKU and campaign go in the invoice line description. Metronome stays in the pitch as the scale-up path. Decided on day one by a 15-minute test (section 10, step 2).

## 8. Demo script (3 minutes)

1. **Contract (30 s):** upload Red Camel's contract PDF. The deal record fills in; the linter flags "sound excited".
2. **Lock (30 s):** a judge opens the creator link on their phone and accepts. The brand tries to add a rule: refused, new version needed.
3. **Check (60 s):** the judge films a 10 second ad with a can (says "sugar-free", forgets "Anzeige"), uploads it. Results: banned claim at 0:04, no disclosure, can visible 2.1 s of 3 s. The Metronome dashboard shows the minute.
4. **Claim Recall (30 s):** "boosts focus", Germany: three stored videos found at exact seconds; creators notified.
5. **Money (30 s):** "Close month": invoice with one line per SKU and campaign, paid with 4242, webhook unlocks the report.

## 9. Open questions (your decisions)

1. **Organisers:** Agent Clearing House was the selected proposal. Are we allowed to present Chashma instead?
2. **Metronome to Stripe:** is the organiser's Metronome sandbox connected to your Stripe sandbox for invoice sync? (Check under Metronome settings or integrations.)
3. **Month end in the demo:** Metronome issues invoices at period end. Options: (a) a contract whose period ends on demo day, (b) the "Close month" button builds the Stripe invoice from Metronome's draft invoice lines. I recommend (b) as the safe path and (a) if it works in testing.
4. **Stack:** Python and FastAPI as above, or do you prefer Node?
5. **Model:** Opus 5.5 for everything, or Haiku 5.5 for light checks to protect margin?
6. **Git:** may I run `git init` locally (no remote, nothing pushed)?
7. **Old folder:** `agent_clearing_house` could not be renamed while this session runs inside it. Delete it after closing this session, or leave it.

## 10. Build order (after approval)

| Step | What | Time |
|---|---|---|
| 1 | Project skeleton, `.env` loading, SQLite schema, deal versions with hashing (R1, R2) | 1.5 h |
| 2 | Stripe: customer, Checkout setup mode, webhooks via Stripe CLI. Metronome: metric, product, rate card, contract, one test event. Decide fallback (7.4). | 2 h |
| 3 | Contract PDF to deal record (Claude) + brief linter + creator accept page | 2 h |
| 4 | Video pipeline: frames, transcript, plain-code rules, AI rules, lane router, results page | 3 h |
| 5 | Claim Recall: FTS5 index + AI confirm + notices | 1 h |
| 6 | Billing panel, spend alert, "Close month", report unlock | 1.5 h |
| 7 | Seed data (Red Camel, 3 creators, 3 stored videos), rehearsal, backup screen recording | 1.5 h |

About 12.5 hours. If time runs short, cut in this order: spend alert, then Claim Recall notices (keep the search), then the brief linter.

## 11. Safety and privacy

- Test mode only. Secret keys live in `chashma/.env`, which is in `.gitignore`; never in code, screenshots or the video.
- Synthetic data only: fictional brand, fictional creators, our own test videos. No scraping of real social accounts.
- Videos and transcripts stay on this PC. Only sampled frames, transcript text and the contract go to the Claude API.
- The AI never gives legal advice; country rule packs are presented as examples to be reviewed by a person.

## 12. Risks

| Risk | Plan |
|---|---|
| Metronome access or Stripe sync not working | Fallback 7.4, decided in step 2 |
| Venue Wi-Fi slow or down | Pre-recorded backup of the full demo; stored videos already checked |
| faster-whisper or ctranslate2 has no wheel for Python 3.14 | Test on install; fall back to Python 3.12 in a virtual environment |
| AI misses a short on-screen moment | Deep check samples every second; "unsure" goes to review, never to fail |
| OnBriefing does the core already | Pitch the locked two-sided deal, SKU matching, Claim Recall and usage billing, which it lacks |
