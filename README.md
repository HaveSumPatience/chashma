# Chashma

*Chashma* is Hindi for spectacles. It checks sponsored creator videos against the contract, so a brand manager does not have to watch every video in full.

Built solo for **Make it Count** (Stripe x The Product Folks), Chennai, 5 December 2026. All brands, creators and briefs in this project are made up.

## What it does

1. The brand manager adds products (SKUs) and creator profiles.
2. They attach a contract or brief to a creator and a SKU. Claude turns it into a checklist: "can visible for 5 s", "#ad on screen in the first 5 s", "no health claims", and so on. The manager edits it in plain form fields, then **locks** it (SHA-256 fingerprint; a locked checklist never changes).
3. They upload the creator's videos. **Before anything is checked**, Chashma adds up the minutes and shows the cost against the prepaid credit and the monthly budget. If it does not fit, it says so and offers to check only what fits.
4. Chashma samples frames, and Claude checks each condition: met, not met, or "needs you", with the exact seconds and a 2 to 3 line explanation. Spoken words go to the manager (no audio yet).
5. The manager clicks a time to jump the video there, overrides anything they disagree with, and approves or rejects. **The AI never makes the final call.**
6. Approved videos count toward the contract and the creator payout statement.

## How Stripe is used

| Need | Stripe feature |
|---|---|
| Charge per minute of video checked | **Billing Meter** (sum) + **metered recurring price** in INR, one **meter event** per checked video with a unique identifier |
| Prepaid balance | **Checkout** (payment mode) for top-ups; each paid top-up becomes a **Billing credit grant** |
| Month end | The subscription invoice totals the minutes and is paid from the credit grants |
| Keep the app in sync | **Webhooks** (`checkout.session.completed`, `invoice.paid`, `invoice.payment_failed`, `billing.alert.triggered`), signature verified, each event handled once |
| Spending guard | Pre-flight cost check in the app + Stripe **usage alert** at the monthly budget |

Why prepaid: the sandbox is an Indian account. Indian cards cannot be charged automatically later without an e-mandate and advance notice, so top-ups are paid on the spot. Use Stripe's India test card `4000 0035 6000 0008`; an Indian individual account rejects international cards such as 4242.

## Run it on a laptop (Windows)

Needs Python 3.12+, and the Stripe CLI logged in to the same sandbox (`stripe login`).

```powershell
pip install -r requirements.txt
copy .env.example .env   # then put your own test keys in .env
.\run_local.ps1          # sample AI answers, free
.\run_local.ps1 -RealAI  # real Claude checks (uses API credit)
```

The script starts the Stripe webhook listener and the app, then opens http://localhost:8000.

## Deploy on Render

`render.yaml` is a Render blueprint. Create the service from this repo, type `STR_TEST_KEY`, `ANT_TEST_KEY` and `STR_WEBHOOK_SECRET` into Render, and add a Stripe webhook endpoint pointing at `https://<your-service>.onrender.com/stripe/webhook`. The free plan resets its disk on each restart, so data there is temporary.

## Code map

- `app/main.py`: pages and routes
- `app/ai.py`: contract to checklist, and frames to verdicts (Claude structured output)
- `app/media.py`: video length, frame sampling and browser playback copies (bundled ffmpeg)
- `app/checks.py`: background checker, reuse of earlier answers, usage records
- `app/billing.py`: Stripe meter, price, plan, top-ups, credit grants, meter events, webhooks
- `design.md`, `architecture.html`: design notes
