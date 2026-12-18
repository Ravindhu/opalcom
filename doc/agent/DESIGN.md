# DESIGN.md — Opalcom Operator Interfaces

| Field | Value |
| :--- | :--- |
| Status | Draft v1 |
| Date | 2026-12-18 |
| Source of truth for | Visual and UX rules for ERPNext customisations, the scan-pack screen, Telegram/WhatsApp digests, and the optional webstore |
| Depends on | `PRD.md` |

---

## 1. Design Principles

1. **Approval first.** Anything that changes money, prices, stock or filings shows what will change, why, and who approves it, before the action.
2. **Glanceable under pressure.** The packer works with a phone or scanner in one hand. The promoter reads a 60-second digest. Put the most urgent item first.
3. **Deadlines are visible.** Anything with a statutory or marketplace deadline shows the date and days remaining, in one format everywhere.
4. **Honest states.** Show "No data", "Failed — retry", and "Partial" explicitly. Never show a blank screen where something went wrong.
5. **Plain language.** Use Indian English, short sentences, and the terms the CA uses. Avoid jargon in the digest; keep statutory section numbers in detail views only.

Avoid decorative gradients, stock illustrations, animated hero sections and generic SaaS card grids. Screens are working tools.

## 2. Visual Direction

- **Base:** ERPNext's default Frappe UI. Do not fork the core theme. Apply only the overrides listed in §3.
- **Tone:** calm, neutral, high contrast. Colour carries meaning (status and urgency), not branding.
- **Density:** desk screens use the standard ERPNext density. The scan-pack screen uses large touch targets.

## 3. Colour & Typography

### 3.1 Semantic Colours

| Token | Use | Light | Dark |
| :--- | :--- | :--- | :--- |
| `--status-ok` | Matched, approved, applied, on time | `#1E7B4A` | `#4CC38A` |
| `--status-warn` | Due within 3 days, partial, variance 0.5%–1.5% | `#9A5B00` | `#F0B45A` |
| `--status-danger` | Overdue, failed, variance above 1.5%, shrinkage above 0.5% | `#B3261E` | `#F2A29C` |
| `--status-info` | Pending, draft, awaiting approval | `#1F5FA8` | `#8DB8F0` |
| `--status-neutral` | Closed, archived, not applicable | `#5F6368` | `#A8ADB3` |
| `--surface` | Page background | `#FFFFFF` | `#16181C` |
| `--text` | Body text | `#1B1F24` | `#E8EAED` |

Rules:

- Never convey status with colour alone. Pair every colour with a text label or icon.
- Text contrast must meet WCAG 2.2 AA (4.5:1 for body text, 3:1 for large text and UI elements).
- Do not use red for "pending" or green for "pending approval".

### 3.2 Typography

- **Font:** system UI stack (Frappe default). No custom web fonts for desk screens.
- **Scale:** 12 / 14 / 16 / 20 / 24 px. Body text 14px on desk, 16px on scan-pack and mobile.
- **Numbers:** tabular figures for every currency, quantity and percentage column.
- **Currency:** `₹` prefix, Indian digit grouping (`₹25,00,000`), two decimals only for amounts below ₹1,000 or when reconciling.
- **Dates:** `18 Dec 2026` in lists; `18 Dec 2026, 15:02 IST` in detail views and logs. Timezone is always Asia/Kolkata.

## 4. Spacing & Layout

- **Base unit:** 4px. Use 4, 8, 12, 16, 24, 32 px only.
- **Page max width:** 1280px for desk; full width for scan-pack.
- **Grid:** Frappe's 12-column grid. Forms use two columns on desktop and one column below 768px.
- **Section spacing:** 24px between sections, 12px between related fields.

## 5. Reusable Components

Build each once and reuse. Do not create one-off variants.

| Component | Purpose | Rules |
| :--- | :--- | :--- |
| `StatusPill` | Shows one status | Text + colour + icon. Fixed vocabulary: Pending, Approved, Rejected, Applied, Failed, Partial, Draft |
| `DeadlineBadge` | Shows a deadline | Format: `Due in 2 days` / `Overdue by 1 day` / `Due 7 Jan 2027`. Turns warn at 3 days, danger when overdue |
| `ApprovalCard` | One `AI Proposed Changes` record | Shows: what changes (before → after), why (one line), margin impact, requested by, Approve / Reject buttons. Reject requires a reason |
| `DiffTable` | Before/after values | Highlight changed cells; never show unchanged rows by default |
| `ExceptionList` | Rows that failed validation | Each row: reason, fix suggestion, and an action |
| `EvidenceLink` | Link to MinIO object | Opens in a new tab; shows file type and capture date |
| `MoneyCell` | Currency value | Right-aligned, tabular figures, sign shown for credits and debits |
| `EmptyState` | Empty list | One sentence explaining why it is empty and what happens next |
| `ErrorState` | Failed load or run | What failed, when, and a Retry button. Show the run ID for support |
| `DigestBlock` | Section in the 8 AM digest | Heading, up to three bullets, one action link |

## 6. Navigation & Forms

### 6.1 Navigation

- Use ERPNext workspaces: **Daily Ops**, **Approvals**, **Compliance**, **Cash**, **Catalog**, **Claims**.
- **Approvals** is pinned first for the promoter role.
- Breadcrumbs on every detail view. No more than two levels deep.
- Every workspace shows a count badge on its primary list (for example, "Approvals (4)").

### 6.2 Forms

- Required fields are marked with an asterisk and explained once at the top.
- Validation runs on blur and again on submit. Error text sits under the field and says how to fix it (for example, "GSTIN must be 15 characters").
- Destructive actions (cancel, reject, delete) need confirmation that names the record.
- Money fields accept `₹` input and reformat on blur.
- Never auto-submit a filing, payment or price change from a form. Those actions go through `ApprovalCard`.

## 7. Loading, Empty & Error States

| State | Desk | Scan-pack | Digest |
| :--- | :--- | :--- | :--- |
| Loading | Skeleton rows matching the list layout; no spinner over the whole page | Inline "Scanning…" under the input | Not applicable |
| Empty | `EmptyState` with the reason and next step | "No orders in this wave" + link to next wave | "No data for today — nothing needs your attention" |
| Error | `ErrorState` with Retry and run ID | Red banner with the bin or AWB, plus "Scan again" | "Some data is missing — see Approvals" with the failing source named |
| Partial | `ExceptionList` above the list | Not applicable | Count of exceptions in the digest |

Rules:

- Loading must finish or fail within 10 seconds, or show a progress message.
- Never show stale data without a "Last updated" timestamp.

## 8. Interactions & Animation

- **Motion:** minimal. Use a 150ms opacity fade for toasts and modals. No parallax, no looping animation.
- **Feedback:** every action confirms in place. Scan success plays one short tone and shows the green tick for 800ms. Scan failure plays a different tone and holds the red message until the next valid scan.
- **Reduced motion:** respect `prefers-reduced-motion`; disable all non-essential motion.
- **Keyboard:** all desk actions reachable by keyboard. Approve and Reject have keyboard shortcuts shown in the tooltip.
- **Undo:** approvals cannot be undone after `APPLIED`. Show a clear message before applying. Use a reversing entry for accounting corrections.

## 9. Responsive Behaviour

| Breakpoint | Layout |
| :--- | :--- |
| ≥1024px | Desk: full grid, side panel for detail |
| 768–1023px | Desk: single column, detail opens in full-screen overlay |
| <768px | Scan-pack: single column, 16px body text, touch targets at least 48×48px. Approvals list: cards, not tables |

- No horizontal scrolling on any screen below 1024px. Tables switch to stacked cards.
- The scan-pack screen works offline for up to 10 minutes and queues scans for sync; the queue state is visible.

## 10. Accessibility

- WCAG 2.2 AA is the minimum.
- All icons have accessible labels. Decorative icons have `aria-hidden`.
- Focus indicator visible at 2px minimum, with at least 3:1 contrast against the background.
- Form errors announced to screen readers (`aria-live="polite"`, or `assertive` for blocking errors).
- Scan-pack: audio cues are paired with visual and haptic cues. Users can turn audio off.
- Tables use proper `<th scope>` headers and sortable columns announce their sort state.

## 11. Digest Format (Telegram / WhatsApp)

Message layout, in this order, under 1,500 characters:

1. **Header:** `Opalcom digest — 18 Dec 2026, 08:00 IST`
2. **Needs you (approvals):** count and the top three items, each with a one-line reason
3. **Deadlines:** next three items with `DeadlineBadge`-style wording
4. **Yesterday:** orders, net sales, RTO count, dispatch exceptions
5. **Cash:** OD utilisation % and today's sweep recommendation
6. **System:** AI spend today vs cap, failed jobs, backup status
7. **Footer:** one action link to the Approvals workspace

No customer names, bank numbers, PAN or GSTIN in digests. Use SKU codes and order counts.

## 12. Webstore (post-MVP, if chosen in D2)

- Mobile-first. Product cards show the price, the MRP strike-through only when it is real, and the delivery promise.
- No urgency timers or fake scarcity. Show "Only 3 left" only when stock is 3 or fewer.
- Coupon fields show the outcome before checkout ("₹120 off applied"). Invalid codes state the reason.
- Warranty QR page: plain instructions, the registration form, and no marketing content in the flow.
- Content tone follows `context.md` §2.

## 13. Page-Level Layout Guidance

| Page | Layout |
| :--- | :--- |
| Approvals list | Filter bar (status, channel, deadline), list of `ApprovalCard`s sorted by deadline then value |
| Approval detail | Left: `DiffTable` and reason. Right: margin impact and approval buttons. Sticky action bar |
| Compliance calendar | Month view with deadline badges; click through to the filing record |
| Cash | Top: OD limit gauge (text value plus bar). Below: AP batch table and DP statement preview |
| Claims | Table sorted by deadline; overdue rows at top with danger pill |
| Scan-pack | Bin/wave header, scan input focused on load, last 5 scans below, progress bar for the wave |
| Catalog | Item list with listing-status pills; detail has tabs per channel (Amazon, Flipkart, Meesho, Webstore) |

