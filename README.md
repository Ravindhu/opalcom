# opalcom

AI operations, finance and catalog brain for a solo-promoter e-commerce company. System of record: ERPNext v15 with Frappe India Compliance. Build documents are in `doc/agent/`; operating rules are in `CLAUDE.md`; company parameters are in `context.md`.

## VPS Deployment & Staging Cutover Checklist

Work through every step in order. Production is the last step, and nothing goes live until the staging checks pass.

### 0. Before you start
- [ ] Ubuntu VPS with `sudo` access, outbound HTTPS, and a domain for ERPNext staging and production.
- [ ] Owner has confirmed the open decisions in `context.md` section 1 (D1–D9) and the placeholder company fields.
- [ ] Credentials are ready: ERPNext API key and secret (staging and production), MinIO root user and password, Telegram bot token and chat ID, Anthropic API key.

### 1. Clone the repository
```bash
sudo git clone https://github.com/Ravindhu/opalcom /opt/opalcom
cd /opt/opalcom
```

### 2. Preview, then run the installer
```bash
sudo bash install.sh --dry-run    # prints every step; changes nothing
sudo bash install.sh              # installs packages, creates the .venv, the opalcom service user, .env, containers and the systemd timer
```
The installer runs the verifier at the end. Read its summary before going on.

### 3. Populate `.env`
```bash
sudo nano /opt/opalcom/.env
```
- [ ] `ERP_BASE_URL`, `ERP_API_KEY`, `ERP_API_SECRET`: start with the **staging** sandbox.
- [ ] `MINIO_ENDPOINT`, `MINIO_ROOT_USER`, `MINIO_ROOT_PASSWORD`.
- [ ] `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`.
- [ ] `ANTHROPIC_API_KEY` (used only by live listing drafting).
- [ ] No placeholder values remain (`CHANGE_ME_…`). Keep the file mode at `640`, owned by `root:opalcom`. Never commit `.env`.

### 4. Verify the install
```bash
cd /opt/opalcom
.venv/bin/python scripts/verify_vps_dryrun.py --require-env
```
- [ ] Exit code 0 and no `[FAIL]` lines. The expected warning about unverified rate cards may appear.

### 5. Confirm the timer is scheduled
```bash
systemctl list-timers | grep ecommerce-brain-cycle
systemctl status ecommerce-brain-cycle.timer
```
- [ ] The timer shows the next run at 08:00 Asia/Kolkata.
- [ ] Uptime Kuma (`127.0.0.1:3001`) and MinIO (`127.0.0.1:9000`) answer locally only.

### 6. Test the dashboard on staging (required before production)
```bash
cd /opt/opalcom
.venv/bin/python scripts/setup_promoter_dashboard.py --dry-run   # prints the plan; no ERP calls
# Review data/staging_approvals/dashboard_plan.json: every UNVERIFIED item needs checking on the staging ERP.
.venv/bin/python scripts/setup_promoter_dashboard.py --apply     # staging ERP only
```
- [ ] Custom fields exist on staging (or were created by the apply step).
- [ ] Each Query Report runs on staging without SQL errors, and the three report names match the plan.
- [ ] Number cards and charts render on the "Promoter Command Center" workspace.
- [ ] Field names used by the reports and cards match the staging schema. Fix any mismatch in the script and rerun the tests before continuing.

### 7. Production cutover (owner sign-off)
- [ ] Repeat step 6 on production only after the owner approves it in writing.
- [ ] Switch `ERP_BASE_URL` and the ERP credentials in `.env` to production, then rerun step 4.
- [ ] Fill in `scripts/config/ai_pricing.json` only when the owner confirms the model prices. Until then, live listing drafting stays refused.
- [ ] Replace placeholder rate cards in `data/rate_cards/` with verified fee schedules, and set `"verified": true` only after review.
- [ ] Confirm the CA has signed off D9 items (GST, TDS, MSME) before treating any tax output as final.

### 8. After cutover
- [ ] Check the first 08:00 CEO Digest arrives in Telegram.
- [ ] Acknowledge each digest. The bus-factor rule (CLAUDE.md §2C) pauses marketplaces after 48 hours without acknowledgement.
- [ ] Review `data/staging_approvals/` every day. Approve or reject PENDING items in ERPNext; nothing executes without `"status": "APPROVED"`.

## Executor timer (disabled by default)

`install.sh` installs `opalcom-executor.service` and `opalcom-executor.timer` from `deploy/`. The timer runs
`scripts/execute_approved.py --live` every 15 minutes, but it is **installed disabled** and the script never enables it.

Live writes need two gates, and both must be set:

1. `OPALCOM_LIVE_ENABLED=1` in `.env` (the environment gate).
2. `--live` in the unit (already present in the service file).

Each record must also be `"status": "APPROVED"` (D8). Without an approved record the executor changes nothing.

To enable it, and only after supervised live staging tests pass:

```bash
sudo systemctl enable --now opalcom-executor.timer
systemctl list-timers opalcom-executor.timer      # confirm the next run
```

To stop it again: `sudo systemctl disable --now opalcom-executor.timer`.

A fresh clone has no `data/packaging_bom.json` and no `data/company_profile.json`. Both are git-ignored. Run
`python3 scripts/config_bootstrap.py --input-dir <folder> --apply` on the VPS first. The wave step skips until then.

## Local development and tests
```bash
python3 -m unittest discover -s scripts/tests -t scripts/tests
python3 scripts/verify_vps_dryrun.py
```
Both are dry-run only and make no ERP, marketplace, MinIO or Telegram calls.
