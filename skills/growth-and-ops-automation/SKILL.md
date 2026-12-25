---
name: growth-and-ops-automation
description: Use for four dry-run operations workflows. Inventory reorder-point and China lead-time PO proposals, WhatsApp support templates and inbound intent drafts, B2B credit-limit and overdue dispatch holds with payment reminders, and AI Studio photo prep for listings. Every output is PENDING under D8. Nothing is ordered, sent, held or uploaded.
---

# Growth and Ops Automation (dry-run playbooks)

All four workflows share one rule. They write staging files with `status: PENDING`. A person approves each item before
any system changes. `--dry-run` is the default. `--live` exits 3 on every script (CLAUDE.md §2A, D8). No script
places a purchase order, sends a WhatsApp message, holds an ERPNext order, or uploads an image.

Run everything from the repository root. Outputs go to `data/staging_approvals/` (git-ignored).

## 1. Inventory reorder point and lead-time forecast

**Script:** `python3 scripts/inventory_forecast.py --dry-run --as-of YYYY-MM-DD [--input-dir DIR]`
**Output:** `po_reorder_YYYYMMDD.json`, with `po_lines`, `lines` and `digest_lines`.

- Weighted daily velocity: 0.5 × 30-day average + 0.3 × 60-day average + 0.2 × 90-day average. Sales from all channels
  count (marketplaces, webshop, B2B).
- Days of cover = (available stock + open PO quantity in status OPEN or IN_TRANSIT) ÷ weighted velocity.
- CRITICAL: cover below the lead time. WARNING: cover below lead time + 15 days. Zero demand is OK.
- Order quantity covers lead time + 7-day buffer + 30-day cycle, rounded up to MOQ. Only CRITICAL and WARNING SKUs with a
  positive quantity become PO lines.
- **Gate:** the promoter reviews `po_lines` and approves each PO. ERPNext purchase orders are created only after that
  approval, outside this script.
- **CEO Digest:** use `digest_lines`, one per staged PO.

Unverified: velocity weights, buffer days, and lead times are planning defaults (`config/inventory_rules.json`). Open PO
quantities count in full, even when the ETA falls after the critical date.

## 2. WhatsApp support and NDR engine

**Script:** `python3 scripts/whatsapp_support_engine.py --dry-run --events FILE --inbound FILE [--as-of YYYY-MM-DD]`
**Output:** `whatsapp_support_YYYYMMDD.json`, with `outbound_templates` and `inbound_drafts`.

- Outbound templates map ERPNext order and Shiprocket events to Cloud API template payloads:
  `ORDER_CONFIRMED` → `order_confirmed`, `AWB_DISPATCHED` → `awb_dispatched`, `NDR` → `ndr_reattempt_prompt`,
  `DELIVERED` → `delivered_feedback`. A phone number that is not 12 digits starting with 91 is flagged for review.
- Inbound intents are keyword rules, checked in order: RETURN_REQUEST, ADDRESS_UPDATE, REATTEMPT_DELIVERY, B2B_BULK_QUOTE.
  Anything else is UNCLASSIFIED and goes to a person.
- Each inbound message gets a reply draft and an ERPNext Issue payload (`_status: PENDING`).
- **Gate:** no template is sent until it is approved in WhatsApp Business Manager and the promoter approves the message.
  Every reply draft is reviewed before it goes out. Chatwoot and ERPNext tickets are created only after approval.
- Handling: a NDR (failed delivery) prompt asks the customer to choose a reattempt. The workspace does not promise a slot.

## 3. B2B credit control and overdue AR

**Script:** `python3 scripts/b2b_credit_guard.py --dry-run --input-dir DIR [--as-of YYYY-MM-DD]`
**Output:** `b2b_credit_YYYYMMDD.json`, with `holds`, `aging` and `reminders`.

- Exposure = outstanding invoices + open orders with status TO_DISPATCH. A breach is exposure above the credit limit. An
  exposure equal to the limit is not a breach.
- Overdue: any invoice more than 30 days past due. The 30th day is not a hold; the 31st is.
- Each breaching customer's open orders get a HOLD_DISPATCH proposal with status `PENDING_OVERRIDE`. Only the promoter's
  explicit override releases a hold (D8). ERPNext is not changed.
- Aging buckets use days past due: 0-30 (including not yet due), 31-60, 61-90, 90+.
- Reminder tiers: 1-30 days GENTLE, 31-60 FIRM, over 60 ESCALATE. An ESCALATE draft is flagged for promoter review before
  it is sent. Each draft has WhatsApp and email versions. Nothing is sent.

## 4. AI Studio photo prep

**Script:** `python3 scripts/studio_photo_prep.py --dry-run --input-dir raw_studio_uploads [--facts FILE] [--as-of YYYY-MM-DD]`
**Output:** `studio_prep/<SKU>/main.jpg`, `studio_prep/<SKU>/listing_brief_<SKU>.json`, and `studio_prep_YYYYMMDD.json`.

- Input: `raw_studio_uploads/<SKU>/` (the first image in sorted order is used; the rest are flagged).
- Hard rejects: longest side under 1000 px, unreadable file, no subject found against the background.
- The background is estimated from the border, and each pixel that differs from it is treated as product. Background
  pixels become pure #FFFFFF. The product is centred on a square canvas (at least 1000 px, at most 2000 px).
- Review flags: upscaled, under-exposed (subject mean luminance below 60), over-exposed (above 225), low contrast (frame
  luminance standard deviation below 25), or a non-white border after processing.
- `listing_brief_<SKU>.json` holds four gallery slots (INFOGRAPHIC and LIFESTYLE, alternating). Prompts use only facts the
  promoter supplies through `--facts`; with none supplied, the prompt says so.
- **Gate:** the promoter reviews the main image and the prompts. Approved SKUs go to
  `image_sync_pipeline.py --input-dir <studio_prep folder>`, which applies its own D8 gate.

## Do not

- Do not pass `--live`. Each script refuses it with exit 3.
- Do not change a PENDING status in code. Only the person responsible approves.
- Do not commit anything in `data/staging_approvals/` or `data/imports/`.
- Do not use real phone numbers, emails, customers or tax identifiers in fixtures. Fixtures use `+91 0000 00000x` numbers,
  `.invalid` emails and synthetic products.
