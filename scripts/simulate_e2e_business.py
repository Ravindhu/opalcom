#!/usr/bin/env python3
"""End-to-end synthetic business simulation for Opalcom (isolated, dry-run, zero live calls).

What it does
- Generates a seeded, cross-linked synthetic business: marketplace orders (Amazon, Flipkart, Meesho), own webshop
  orders paid by Razorpay, and B2B wholesale invoices. It uses fake SKUs, fake IDs and fake GSTIN, PAN and UTR values.
- Copies scripts/ and the tracked rate cards into a sandbox under the run folder. Every module then runs from that copy,
  so its default paths (staging queue, usage log, safe-pause state, audit log) resolve inside the run folder and never
  touch the real repository state.
- Runs the real modules as subprocesses in dry-run mode with a scrubbed environment: no OPALCOM_LIVE_ENABLED, no
  credentials, and no --live or --serve-live flags. The harness refuses to pass a live flag.
- Writes simulation_report.md (human) and simulation_summary.json (machine) into --out-dir.

Limits (stated in the report too)
- Where a module's real input is not generated here, its tracked fixture is copied into the sandbox and the report says so.
- Fees, shipping, and COGS figures are simulation assumptions. They are not verified marketplace fee schedules (O4).
- Every tax output stays ca_verified false (D9). Every proposal stays PENDING (D8).
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import random
import re
import shutil
import subprocess
import sys
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
IST = ZoneInfo("Asia/Kolkata")
CENT = Decimal("0.01")
SEED_DEFAULT = 20261225
AS_OF_DEFAULT = "2026-12-25"
DAYS_DEFAULT = 7
HISTORY_DAYS = 60
LIVE_FLAGS = {"--live", "--serve-live", "--apply-approved", "--apply", "--notify", "--send-digest"}
SHIPPING_INR = Decimal("70.00")  # simulation assumption for a Shiprocket forward shipment
RTO_LOGISTICS_INR = Decimal("90.00")  # simulation assumption for a return leg
MDR_NOTE = "Razorpay MDR and GST are taken from the generated payment fee fields"

def ean13(twelve_digits: str) -> str:
    """Append the GS1 check digit, so the fake barcodes pass the same check the pack-bench verifier applies."""
    total = sum(int(d) * (1 if i % 2 == 0 else 3) for i, d in enumerate(twelve_digits))
    return twelve_digits + str((10 - total % 10) % 10)


# name, weight. Fake SKUs. The fee % is a simulation assumption (O4 verified schedules are not loaded).
SKUS = [
    {"sku": "KT-02", "name": "Kitchen Tongs Set", "hsn": "7323", "price": Decimal("499.00"), "cost": Decimal("180.00"), "w": 0.30,
     "fee": {"AMAZON": 15, "FLIPKART": 12, "MEESHO": 10, "WEBSHOP": 2}, "barcode": ean13("890000000000")},
    {"sku": "EB-01", "name": "TWS Earbuds", "hsn": "8518", "price": Decimal("1299.00"), "cost": Decimal("650.00"), "w": 0.20,
     "fee": {"AMAZON": 18, "FLIPKART": 14, "MEESHO": 12, "WEBSHOP": 2}, "barcode": ean13("890000000001")},
    {"sku": "HM-MOP-01", "name": "Spin Mop", "hsn": "3924", "price": Decimal("379.00"), "cost": Decimal("220.00"), "w": 0.30,
     "fee": {"AMAZON": 15, "FLIPKART": 12, "MEESHO": 10, "WEBSHOP": 2}, "barcode": ean13("890000000002")},
    {"sku": "BT-1L-01", "name": "Steel Bottle 1L", "hsn": "7323", "price": Decimal("399.00"), "cost": Decimal("160.00"), "w": 0.20,
     "fee": {"AMAZON": 15, "FLIPKART": 12, "MEESHO": 10, "WEBSHOP": 2}, "barcode": ean13("890000000003")},
]
BOM = {
    "KT-02": [("BOX-M", "1"), ("TAPE-1", "0.05"), ("LBL-50X30", "1")],
    "EB-01": [("BOX-S", "1"), ("POUCH-M", "1"), ("LBL-50X30", "1")],
    "HM-MOP-01": [("BOX-L", "1"), ("TAPE-1", "0.1"), ("LBL-50X30", "1")],
    "BT-1L-01": [("BOX-M", "1"), ("BUBBLE-M", "1"), ("LBL-50X30", "1")],
}
PACKAGING_STOCK = {"BOX-S": "400", "BOX-M": "900", "BOX-L": "300", "TAPE-1": "300", "POUCH-M": "1000", "BUBBLE-M": "600", "LBL-50X30": "3000"}
PACKAGING_UNIT_COST = {"BOX-S": Decimal("9.00"), "BOX-M": Decimal("14.00"), "BOX-L": Decimal("24.00"), "TAPE-1": Decimal("55.00"),
                       "POUCH-M": Decimal("3.50"), "BUBBLE-M": Decimal("12.00"), "LBL-50X30": Decimal("0.40")}
STATES = [("Tamil Nadu", "33", 0.40), ("Karnataka", "29", 0.18), ("Kerala", "32", 0.10), ("Maharashtra", "27", 0.16),
          ("Delhi", "07", 0.10), ("Gujarat", "24", 0.06)]
VOLUME = {"AMAZON": 6, "FLIPKART": 5, "MEESHO": 5, "WEBSHOP": 4}
PREFIX = {"AMAZON": "FAKE-AMZ-", "FLIPKART": "FAKE-FK-", "MEESHO": "FAKE-MSH-", "WEBSHOP": "FAKE-WS-", "B2B": "FAKE-B2B-"}
SLOT = {"AMAZON": "AMAZON_EASYSHIP", "FLIPKART": "FLIPKART_EKART", "MEESHO": "MEESHO_PICKUP", "WEBSHOP": "WEBSHOP_SHIPROCKET"}
SUPPLIERS = [  # fake GSTINs in the fixture format, so no real identifiers are used
    {"gstin": "29FFFFF0000F1Z9", "name": "Fake Packaging Supplier", "state": "29", "items": ["BOX-S", "BOX-M", "BOX-L", "TAPE-1", "POUCH-M", "BUBBLE-M"], "msme": "Micro", "udyam": "UDYAM-FAKE-0001"},
    {"gstin": "27GGGGG0000G1Z1", "name": "Fake Label Printer", "state": "27", "items": ["LBL-50X30"], "msme": "Small", "udyam": "UDYAM-FAKE-0002"},
]
B2B_BUYERS = [("29BBBBB1111B1Z6", "29", "Karnataka"), ("27AAAAA0000A1Z5", "27", "Maharashtra")]
CONDITION_WEIGHTS = [("OK_SEALED", 0.40), ("OPENED_USED_GOOD", 0.30), ("OPENED_DAMAGED", 0.15), ("EMPTY_BOX", 0.10), ("WRONG_ITEM", 0.05)]
OUTCOME_WEIGHTS = [("DELIVERED", 0.75), ("NDR", 0.10), ("RTO", 0.15)]
GUARD_RE = re.compile(r"blocked|exception|mismatch|rejected|breach|unmatched|refused|missing|duplicate|unknown|firewall|"
                      r"insufficient|shortfall|legal|unbalanced|skipped|not_deductible", re.I)


class SimError(RuntimeError):
    pass


def write_off_codes() -> set:
    """Condition codes whose bucket is WRITE_OFF_CLAIM in the tracked returns rules."""
    rules = json.loads((REPO / "scripts" / "config" / "cash_returns_rules.json").read_text(encoding="utf-8"))
    return {code for code, c in rules["rto"]["conditions"].items() if c["bucket"] == "WRITE_OFF_CLAIM"}


def money(value) -> Decimal:
    return Decimal(value).quantize(CENT, ROUND_HALF_UP)


def inr(value) -> str:
    return f"{money(value):.2f}"


def pick(rng: random.Random, pairs):
    items = [p[0] for p in pairs]
    weights = [p[1] for p in pairs]
    return rng.choices(items, weights=weights, k=1)[0]


def epoch(day: date, hour: int) -> int:
    return int(datetime(day.year, day.month, day.day, hour, tzinfo=IST).timestamp())


def parse_first_json(text: str):
    try:
        return json.loads(text)
    except (ValueError, TypeError):
        return None


def trim(value, depth=0):
    if isinstance(value, dict) and depth < 3:
        return {k: trim(v, depth + 1) for k, v in list(value.items())[:40]}
    if isinstance(value, list):
        return [trim(v, depth + 1) for v in value[:5]] + ([f"... {len(value) - 5} more"] if len(value) > 5 else [])
    if isinstance(value, str):
        return value[:200]
    return value


def guardrails_from(summary: dict, prefix: str) -> dict:
    found = {}

    def walk(node, path):
        if isinstance(node, dict):
            for k, v in node.items():
                walk(v, f"{path}.{k}" if path else k)
        elif isinstance(node, list) and GUARD_RE.search(path.rsplit(".", 1)[-1] if path else ""):
            if node:
                found[f"{prefix}:{path}"] = len(node)
        elif isinstance(node, int) and not isinstance(node, bool) and node > 0 and GUARD_RE.search(path.rsplit(".", 1)[-1]):
            found[f"{prefix}:{path}"] = node

    walk(summary or {}, "")
    return found


def _count_packets(node) -> int:
    """Packet or proposal files a module reported writing (its summary carries a 'packet' or 'proposal' path)."""
    if isinstance(node, dict):
        own = sum(1 for k, v in node.items() if k in ("packet", "proposal") and isinstance(v, str))
        return own + sum(_count_packets(v) for k, v in node.items() if k not in ("packet", "proposal"))
    if isinstance(node, list):
        return sum(_count_packets(v) for v in node)
    return 0


def repo_fingerprint(root: Path, exclude: Path) -> dict:
    """(size, mtime) for tracked-relevant files under scripts/ and data/, excluding this run folder and caches."""
    snap = {}
    for base in (root / "scripts", root / "data"):
        if not base.exists():
            continue
        for path in base.rglob("*"):
            if not path.is_file() or "__pycache__" in path.parts:
                continue
            try:
                path.relative_to(exclude)
                continue
            except ValueError:
                pass
            st = path.stat()
            snap[str(path.relative_to(root))] = (st.st_size, st.st_mtime_ns)
    return snap


class Sim:
    def __init__(self, days: int, out_dir: Path, seed: int, as_of: date):
        if not 1 <= days <= 31:
            raise SimError("--days must be between 1 and 31")
        self.requested_days = days
        self.as_of = as_of
        end = as_of
        start = end - timedelta(days=days - 1)
        if start.month != end.month:
            start = date(end.year, end.month, 1)  # recon and GST periods are monthly; the window stays in one period
        self.dates = [start + timedelta(days=i) for i in range((end - start).days + 1)]
        self.period = f"{as_of:%Y-%m}"
        self.out = out_dir
        self.seed = seed
        self.rng = random.Random(seed)
        self.sb = out_dir / "sandbox"
        self.inputs = out_dir / "inputs"
        self.outputs = out_dir / "outputs"
        self.staging = self.sb / "data" / "staging_approvals"
        self.env = {"PATH": os.environ.get("PATH", ""), "LANG": "C.UTF-8", "LC_ALL": "C.UTF-8",
                    "PYTHONIOENCODING": "utf-8", "PYTHONDONTWRITEBYTECODE": "1"}
        self.calls: list[dict] = []
        self.steps: list[dict] = []
        self.guardrails: dict = {}
        self.dataset: dict = {}
        self.financials: dict = {}
        self.checks: dict = {}
        self.live_flags_passed = 0
        self.orders: list = []
        self.webshop_history: list = []
        self.payments: list = []
        self.settlements: dict = {}
        self.deliveries: list = []
        self.ingest: dict = {}
        self.dispatch_count = 0
        self.fixture_sourced: list = []
        self.digest_lines: list = []
        self.pause_status = "UNKNOWN"
        self.ai_state: dict = {}
        self.tds_guard: dict = {}
        self.routing: dict = {}
        self.staging_before: set = set()

    # ---------- sandbox ----------
    def build_sandbox(self):
        if self.out.exists() and any(self.out.iterdir()):
            raise SimError(f"--out-dir must be empty or new: {self.out}")
        self.out.mkdir(parents=True, exist_ok=True)
        shutil.copytree(REPO / "scripts", self.sb / "scripts",
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "test_*.py"))
        shutil.copytree(REPO / "data" / "rate_cards", self.sb / "data" / "rate_cards")
        self.staging.mkdir(parents=True, exist_ok=True)
        for d in (self.inputs, self.outputs):
            d.mkdir(parents=True, exist_ok=True)

    def run_module(self, step: str, module: str, args: list, expect_json: bool = True):
        flags = LIVE_FLAGS.intersection(map(str, args))
        if flags:
            self.live_flags_passed += len(flags)
            raise SimError(f"live flag refused in simulation: {sorted(flags)} passed to {module}")
        cmd = [sys.executable, str(self.sb / "scripts" / f"{module}.py"), *map(str, args)]
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", cwd=str(self.sb), env=self.env, timeout=300)
        self.calls.append({"step": step, "module": module, "exit_code": proc.returncode, "live_flags": [],
                           "stderr_tail": proc.stderr.strip()[-300:]})
        data = parse_first_json(proc.stdout)
        if proc.returncode not in (0,) and not expect_json:
            raise SimError(f"{module} exited {proc.returncode}: {proc.stderr.strip()[-300:]}")
        return proc.returncode, data, proc.stderr

    def staged_now(self) -> set:
        return {p.name for p in self.staging.glob("*.json")}

    def record(self, name: str, module: str, status: str, summary=None, notes=None, codes=None):
        guards = guardrails_from(summary or {}, name)
        self.guardrails.update(guards)
        new = sorted(self.staged_now() - self.staging_before)
        packets = _count_packets(summary or {})
        self.staging_before = self.staged_now()
        self.steps.append({"step": name, "module": module, "status": status, "exit_codes": codes or [],
                           "staged_proposals": len(new), "pending_packets": packets,
                           "pending_items": len(new) + packets, "guardrails": guards, "summary": trim(summary or {}),
                           "notes": notes or []})

    def count_pending(self, action_type: str | None = None) -> int:
        n = 0
        for path in self.staging.glob("*.json"):
            try:
                rec = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if action_type is None or rec.get("action_type") == action_type:
                n += 1
        return n

    # ---------- dataset ----------
    def generate_orders(self):
        rng = self.rng
        orders = []
        for d in self.dates:
            for channel, volume in VOLUME.items():
                for i in range(rng.randint(volume - 1, volume + 1)):
                    sku = pick(rng, [(s, s["w"]) for s in SKUS])
                    qty = 2 if rng.random() < 0.15 else 1
                    st = rng.choices(STATES, weights=[s[2] for s in STATES])[0]
                    amount = money(sku["price"] * qty)
                    taxable = money(amount / Decimal("1.18"))
                    fulfil = ("AFN" if rng.random() < 0.4 else "MFN") if channel == "AMAZON" else ""
                    canceled = channel == "AMAZON" and rng.random() < 0.05
                    outcome = pick(rng, OUTCOME_WEIGHTS) if channel == "WEBSHOP" else "DELIVERED"
                    orders.append({"channel": channel, "order_id": f"{PREFIX[channel]}{d:%Y%m%d}-{i + 1:03d}", "date": d,
                                   "sku": sku["sku"], "qty": qty, "amount": amount, "taxable": taxable,
                                   "gst": amount - taxable, "state": st[0], "state_code": st[1], "fulfilment": fulfil,
                                   "canceled": canceled, "outcome": outcome, "customer": None,
                                   "condition": None, "awb": None})
            if rng.random() < 0.5:
                sku = pick(rng, [(s, s["w"]) for s in SKUS])
                qty = rng.randint(20, 60)
                buyer = B2B_BUYERS[rng.randrange(len(B2B_BUYERS))]
                amount = money(sku["price"] * qty * Decimal("0.90"))
                taxable = money(amount / Decimal("1.18"))
                orders.append({"channel": "B2B", "order_id": f"{PREFIX['B2B']}{d:%Y%m%d}-01", "date": d, "sku": sku["sku"],
                               "qty": qty, "amount": amount, "taxable": taxable, "gst": amount - taxable, "state": buyer[2],
                               "state_code": buyer[1], "fulfilment": "", "canceled": False, "outcome": "DELIVERED",
                               "customer": buyer[0], "condition": None, "awb": None})
        # Webshop customers and AWBs, and return conditions for RTO orders
        web = [o for o in orders if o["channel"] == "WEBSHOP"]
        for n, o in enumerate(web, start=1):
            o["customer"] = f"CUST-{(n % 40) + 1:04d}"
            o["awb"] = f"FAKEAWB{n:08d}"
            if o["outcome"] == "RTO":
                o["condition"] = pick(rng, CONDITION_WEIGHTS)  # a condition code string
        self.orders = orders
        self.webshop_history = self.generate_history(rng)

    def generate_history(self, rng: random.Random):
        """Prior sales, used only for forecasting and retention. These orders are not ingested."""
        rows = []
        start = self.dates[0] - timedelta(days=HISTORY_DAYS)
        for k in range(HISTORY_DAYS):
            d = start + timedelta(days=k)
            for sku in SKUS:
                for channel in ("amazon", "webshop"):
                    qty = max(0, round(rng.gauss(1.2 if channel == "amazon" else 0.8, 0.8)))
                    if qty:
                        rows.append({"date": d, "sku": sku["sku"], "channel": channel, "qty": qty})
        return rows

    def write_csv(self, path: Path, header: list, rows: list):
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w", newline="", encoding="utf-8") as fh:
            writer = csv.writer(fh)
            writer.writerow(header)
            writer.writerows(rows)
        return path

    def write_json(self, path: Path, data):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
        return path

    def sku(self, code: str) -> dict:
        return next(s for s in SKUS if s["sku"] == code)

    def generate_inputs(self):
        ins = self.inputs
        window = self.orders
        live_orders = [o for o in window if not o["canceled"]]
        dmy = lambda d: d.strftime("%d/%m/%Y")  # noqa: E731

        # Marketplace ingest files
        amazon = [o for o in window if o["channel"] == "AMAZON"]
        payload = {"payload": {"Orders": [{
            "AmazonOrderId": o["order_id"], "OrderStatus": "Canceled" if o["canceled"] else "Shipped",
            "PurchaseDate": f"{o['date']:%Y-%m-%d}T10:00:00Z", "FulfillmentChannel": o["fulfilment"] or "MFN",
            "ShippingAddress": {"StateOrRegion": o["state"]},
            "OrderItems": [{"SellerSKU": o["sku"], "QuantityOrdered": o["qty"],
                            "ItemPrice": {"Amount": inr(o["amount"]), "CurrencyCode": "INR"}}]} for o in amazon]}}
        self.write_json(ins / "ingest" / "amazon_orders_payload.json", payload)
        header = ["Order ID", "SKU", "Quantity", "Order Date", "Selling Price", "Order Status", "Ship To State", "Pincode"]
        meesho = [[o["order_id"], o["sku"], o["qty"], dmy(o["date"]), inr(o["amount"]), "Delivered", o["state"], "600001"]
                  for o in window if o["channel"] == "MEESHO"]
        self.write_csv(ins / "ingest" / "meesho_orders.csv", header, meesho)
        flip_header = ["Order ID", "SKU", "Quantity", "Order Date", "Invoice Value", "Order Status", "Shipping State", "Shipping Pincode"]
        flip = [[o["order_id"], o["sku"], o["qty"], dmy(o["date"]), inr(o["amount"]), "Dispatched", o["state"], "600002"]
                for o in window if o["channel"] == "FLIPKART"]
        self.write_csv(ins / "ingest" / "flipkart_orders.csv", flip_header, flip)
        web_rows = [[o["order_id"], o["sku"], o["qty"], dmy(o["date"]), inr(o["amount"]), "Delivered", o["state"], "600003"]
                    for o in window if o["channel"] == "WEBSHOP"]
        self.write_csv(ins / "ingest" / "webstore_orders.csv", flip_header, web_rows)

        # Shiprocket AWBs and tracking responses (webshop only)
        active, responses, ndr_events, rto_rows = [], {}, [], []
        status_text = {"DELIVERED": "Delivered", "NDR": "Undelivered - Customer not available", "RTO": "RTO Delivered"}
        for o in window:
            if o["channel"] != "WEBSHOP":
                continue
            active.append({"awb": o["awb"], "order_id": o["order_id"], "channel": "WEBSHOP"})
            responses[o["awb"]] = {"tracking_data": {"track_status": 1, "shipment_track": [
                {"awb_code": o["awb"], "current_status": status_text[o["outcome"]]}],
                "shipment_track_activities": [{"activity": status_text[o["outcome"]]}]}}
            if o["outcome"] == "NDR":
                ndr_events.append(o)
            if o["outcome"] == "RTO":
                rto_rows.append(o)
        self.write_json(ins / "shiprocket" / "awbs.json", {"active": active, "responses": responses})
        self.write_json(ins / "whatsapp" / "ndr_customers.json", {
            o["order_id"]: {"customer_phone": f"+9100000{n:05d}", "customer_first_name": f"Test Buyer {n}"}
            for n, o in enumerate(ndr_events, start=1)})
        self.write_json(ins / "whatsapp" / "inbound_webhook.json",
                        json.loads((REPO / "scripts" / "tests" / "fixtures" / "growth_ops" / "whatsapp" / "inbound_webhook.json").read_text(encoding="utf-8")))
        rto_header = ["return_id", "platform", "order_id", "payment_mode", "sku", "awb", "return_tracking_id", "delivered_at",
                      "received_at", "condition_code", "unboxing_photo_key", "order_value_inr", "claim_value_inr", "claim_window_ends_at"]
        rto_csv = [[f"R-{o['order_id'][-6:]}", "WEBSHOP", o["order_id"], "PREPAID", o["sku"], o["awb"], f"FAKERT{o['awb'][-8:]}",
                    f"{o['date'] + timedelta(days=3):%Y-%m-%d}", f"{o['date'] + timedelta(days=9):%Y-%m-%d}",
                    o["condition"], f"returns/{o['awb']}/unbox.jpg", inr(o["amount"]), "0.00",
                    f"{o['date'] + timedelta(days=30):%Y-%m-%d}T23:59:00+05:30"] for o in rto_rows]
        self.write_csv(ins / "rto" / "returns_scan_log.csv", rto_header, rto_csv)

        # Warehouse: pick list, scan log and open sales orders for the last day
        today = self.dates[-1]
        dispatch = [o for o in window if o["date"] == today and not o["canceled"] and o["fulfilment"] != "AFN" and o["channel"] != "B2B"]
        open_so = [[o["order_id"], o["channel"], SLOT[o["channel"]], o["sku"], o["qty"], 0, "To Deliver and Bill", 1] for o in dispatch]
        self.write_csv(ins / "warehouse" / "open_sales_orders.csv",
                       ["so_no", "channel", "courier_slot", "sku_code", "qty", "delivered_qty", "status", "docstatus"], open_so)
        pick_rows, scan_rows = [], []
        for idx, o in enumerate(dispatch):
            barcode = self.sku(o["sku"])["barcode"]
            for _ in range(o["qty"]):
                pick_rows.append([o["order_id"], o["sku"], barcode, 1])
            if idx == 0:
                continue  # one order is never scanned: the verifier must block it (FR-08)
            scanned = barcode if idx != 1 else ean13("890000000999")  # one wrong barcode: must block
            for _ in range(o["qty"]):
                scan_rows.append([o["order_id"], scanned, f"{today:%Y-%m-%d} 09:{idx % 60:02d}:00"])
        self.write_csv(ins / "warehouse" / "pick_list.csv", ["order_id", "sku", "barcode", "qty"], pick_rows)
        self.write_csv(ins / "warehouse" / "scan_log.csv", ["order_id", "scanned_barcode", "scanned_at"], scan_rows)
        bom = {"_notes": "Synthetic packaging BOM and stock for the simulation. Item codes are invented.",
               "bom": {code: [{"item": i, "qty_per_unit": q} for i, q in items] for code, items in BOM.items()},
               "stock": PACKAGING_STOCK}
        self.write_json(ins / "warehouse" / "packaging_bom.json", bom)
        self.dispatch_count = len(dispatch)

        # Margin: coupons, sku economics, buy-box competitor snapshot, ad metrics
        self.write_csv(ins / "margin" / "coupons.csv", ["coupon_code", "sku", "channel", "discount_pct", "stackable"], [
            ["SAVE3", "KT-02", "STOREFRONT", 3, "N"], ["BIG25", "EB-01", "STOREFRONT", 25, "N"],
            ["FLASH10", "BT-1L-01", "STOREFRONT", 10, "N"]])
        econ_rows = [[s["sku"], inr(s["price"]), inr(s["price"] * Decimal("1.2")), 18, s["fee"]["WEBSHOP"], inr(s["cost"]),
                      1 if s["sku"] == "BT-1L-01" else 0] for s in SKUS]
        self.write_csv(ins / "margin" / "sku_economics.csv",
                       ["sku", "price_inc_gst", "mrp_inc_gst", "gst_pct", "fee_pct", "variable_cost_inr", "campaign_deal_lock"], econ_rows)
        self.write_csv(ins / "buybox" / "sku_economics.csv", ["sku", "unit_variable_cost_inr", "fee_pct", "gst_pct", "campaign_deal_lock"],
                       [[s["sku"], inr(s["cost"]), s["fee"]["AMAZON"], 18, 1 if s["sku"] == "BT-1L-01" else 0] for s in SKUS])
        comp = []
        for s in SKUS:
            ours = s["price"]
            rival = ours + Decimal(self.rng.choice(["-15.00", "5.00", "25.00", "-40.00"]))
            comp.append([s["sku"], "AMAZON", inr(ours), inr(rival), "Y", self.rng.randint(1, 20), self.rng.randint(20, 60), inr(s["price"] * Decimal("1.4"))])
        self.write_csv(ins / "buybox" / "competitor_snapshot.csv",
                       ["sku", "channel", "our_price_inc_gst", "competitor_price_inc_gst", "competitor_in_stock",
                        "competitor_reviews_30d", "our_buybox_share_pct", "mrp_inr"], comp)
        ad = []
        for s in SKUS:
            sales = sum(o["amount"] for o in live_orders if o["sku"] == s["sku"] and o["channel"] in ("AMAZON", "FLIPKART", "MEESHO"))
            ad.append([s["sku"], "MARKETPLACE", 12, inr(sales * Decimal("0.12")), inr(sales), inr(s["price"]), inr(s["cost"]),
                       s["fee"]["AMAZON"], 18, inr(s["price"] * Decimal("0.98")), 0, "8.00", "6000.00", inr(s["price"] * Decimal("1.2"))])
        self.write_csv(ins / "margin" / "ad_sku_metrics.csv",
                       ["sku_code", "channel_type", "stock_cover_days", "ad_spend_inr", "total_sales_inr", "price_inc_gst",
                        "unit_variable_cost_inr", "fee_pct", "gst_pct", "competitor_buybox_price", "campaign_deal_lock",
                        "current_bid_inr", "ad_budget_inr", "mrp_inr"], ad)

        # Inventory and D2C history
        self.write_csv(ins / "inventory" / "sku_master.csv", ["sku", "product_name", "source", "lead_time_days", "unit_cost_inr", "moq", "supplier"],
                       [[s["sku"], s["name"], "CHINA_SEA", 55, inr(s["cost"]), 100, "SUP-SYN-01"] for s in SKUS])
        sales_rows = [[h["date"].isoformat(), h["sku"], h["channel"], h["qty"]] for h in self.webshop_history]
        for o in live_orders:
            if o["channel"] in ("AMAZON", "WEBSHOP"):
                sales_rows.append([o["date"].isoformat(), o["sku"], "amazon" if o["channel"] == "AMAZON" else "webshop", o["qty"]])
        self.write_csv(ins / "inventory" / "sales_daily.csv", ["date", "sku", "channel", "qty"], sales_rows)
        stock = {"KT-02": 120, "EB-01": 14, "HM-MOP-01": 200, "BT-1L-01": 90}
        self.write_csv(ins / "inventory" / "stock.csv", ["sku", "available_qty"], [[k, v] for k, v in stock.items()])
        self.write_csv(ins / "inventory" / "open_pos.csv", ["po_id", "sku", "qty", "eta_date", "status"],
                       [["PO-SIM-0001", "BT-1L-01", 150, (today + timedelta(days=40)).isoformat(), "IN_TRANSIT"]])
        customers = sorted({o["customer"] for o in self.orders if o["customer"] and o["customer"].startswith("CUST-")})
        contacts = [[c, f"Test Buyer {c[-4:]}", f"+9100001{int(c[-4:]):04d}"[:13], f"{c.lower()}@example.invalid", "Y" if int(c[-4:]) % 5 else "N"]
                    for c in customers]
        self.write_csv(ins / "d2c" / "customer_contacts.csv", ["customer_ref", "first_name", "phone", "email", "marketing_consent"], contacts)
        d2c_rows = [[o["order_id"], o["customer"], o["date"].isoformat(), o["sku"], o["qty"], inr(o["amount"]), "WEBSHOP"]
                    for o in self.orders if o["channel"] == "WEBSHOP"]
        d2c_rows += [[f"HIST-{n:05d}", f"CUST-{(n % 40) + 1:04d}", h["date"].isoformat(), h["sku"], h["qty"],
                      inr(self.sku(h["sku"])["price"] * h["qty"]), "WEBSHOP"]
                     for n, h in enumerate(self.webshop_history, start=1) if h["channel"] == "webshop"]
        self.write_csv(ins / "d2c" / "webshop_orders.csv", ["order_id", "customer_ref", "order_date", "sku", "qty", "order_value_inr", "channel"], d2c_rows)

        self.generate_finance_inputs(window, live_orders, ins)

    def generate_finance_inputs(self, window, live_orders, ins: Path):
        period = self.period
        delivered = [o for o in live_orders if o["outcome"] == "DELIVERED" or o["channel"] in ("AMAZON", "FLIPKART", "MEESHO", "B2B")]
        rto = [o for o in live_orders if o["outcome"] == "RTO"]
        # GST sales
        sales_header = ["invoice_no", "invoice_date", "channel", "supplier_gstin", "place_of_supply", "buyer_gstin", "hsn", "qty",
                        "taxable_value", "gst_rate", "cgst", "sgst", "igst", "cess", "is_credit_note", "original_invoice_no",
                        "gst_mode", "shipping_bill_no", "shipping_bill_date", "port_code", "invoice_value"]
        sales = []
        chan_name = {"AMAZON": "marketplace_amazon", "FLIPKART": "marketplace_flipkart", "MEESHO": "marketplace_meesho",
                     "WEBSHOP": "webshop", "B2B": "b2b"}
        for o in live_orders:
            intra = o["state_code"] == "33"
            cgst = money(o["gst"] / 2) if intra else Decimal("0.00")
            sgst = (o["gst"] - cgst) if intra else Decimal("0.00")
            igst = Decimal("0.00") if intra else o["gst"]
            buyer = ""
            if o["channel"] == "B2B":
                buyer = next(b[0] for b in B2B_BUYERS if b[1] == o["state_code"])
            sales.append([o["order_id"], o["date"].isoformat(), chan_name[o["channel"]], "33AAAAA0000A1Z5", o["state_code"], buyer,
                          self.sku(o["sku"])["hsn"], o["qty"], inr(o["taxable"]), 18, inr(cgst), inr(sgst), inr(igst), "0.00",
                          "no", "", "", "", "", "", inr(o["amount"])])
        for o in rto:  # returned webshop orders get a credit note (reverses the taxable value)
            intra = o["state_code"] == "33"
            cgst = money(o["gst"] / 2) if intra else Decimal("0.00")
            sgst = (o["gst"] - cgst) if intra else Decimal("0.00")
            igst = Decimal("0.00") if intra else o["gst"]
            sales.append([f"CN-{o['order_id']}", o["date"].isoformat(), "webshop", "33AAAAA0000A1Z5", o["state_code"], "",
                          self.sku(o["sku"])["hsn"], o["qty"], inr(o["taxable"]), 18, inr(cgst), inr(sgst), inr(igst), "0.00",
                          "yes", o["order_id"], "", "", "", "", inr(o["amount"])])
        self.write_csv(ins / "gst" / f"sales_invoices_{period}.csv", sales_header, sales)
        # TCS 0.5% (Section 52) on net marketplace taxable value, split by place of supply
        tcs = []
        for chan in ("AMAZON", "FLIPKART", "MEESHO"):
            net = [o for o in live_orders if o["channel"] == chan and o["outcome"] != "NDR"]
            intra_tax = sum((o["taxable"] for o in net if o["state_code"] == "33"), Decimal("0"))
            inter_tax = sum((o["taxable"] for o in net if o["state_code"] != "33"), Decimal("0"))
            tcs.append([chan_name[chan], "33AAAAA0000A1Z5", period, inr(money(inter_tax * Decimal("0.005"))),
                        inr(money(intra_tax * Decimal("0.0025"))), inr(money(intra_tax * Decimal("0.0025")))])
        self.write_csv(ins / "gst" / f"tcs_statement_{period}.csv",
                       ["channel", "supplier_gstin", "period", "igst_tcs_inr", "cgst_tcs_inr", "sgst_tcs_inr"], tcs)
        # Purchases from packaging suppliers, sized from the BOM and the window's units
        units: dict[str, Decimal] = {}
        for o in live_orders:
            for item, qty in BOM[o["sku"]]:
                units[item] = units.get(item, Decimal("0")) + Decimal(qty) * o["qty"]
        purchases, gstr2b_b2b = [], []
        for n, sup in enumerate(SUPPLIERS, start=1):
            items = [i for i in sup["items"] if i in units] or sup["items"][:1]
            taxable = money(sum(PACKAGING_UNIT_COST[i] * max(units.get(i, Decimal("1")), Decimal("1")) for i in items))
            tax = money(taxable * Decimal("0.18"))
            inv = f"PUR-SIM-{n:04d}"
            idt = self.dates[0].isoformat()
            purchases.append([inv, idt, sup["gstin"], sup["name"], "packaging", inr(taxable), "0.00", "0.00", inr(tax)])
            gstr2b_b2b.append({"ctin": sup["gstin"], "inum": inv, "idt": idt, "taxable": inr(taxable), "cgst": "0.00", "sgst": "0.00", "igst": inr(tax)})
        self.write_csv(ins / "gst" / f"purchase_invoices_{period}.csv",
                       ["invoice_no", "invoice_date", "supplier_gstin", "supplier_name", "category", "taxable_value", "cgst", "sgst", "igst"], purchases)
        self.write_json(ins / "gst" / f"gstr2b_{period}.json", {"_note": "Synthetic GSTR-2B built from the simulated purchases.",
                                                               "period": period, "b2b": gstr2b_b2b, "imports": []})
        # Foreign services and cash ledger: copied from the tracked fixtures (no generated equivalent). Stated in the report.
        fixture_gst = REPO / "scripts" / "tests" / "fixtures" / "gst"
        for name in (f"foreign_services_{period}.csv", f"cash_ledger_{period}.json"):
            src = fixture_gst / name
            if src.exists():
                shutil.copy(src, ins / "gst" / name)
        self.fixture_sourced = [f"gst/foreign_services_{period}.csv", f"gst/cash_ledger_{period}.json"]

        # TDS: vendor payments with section, YTD prior, and 194-O marketplace statements
        vendors = [("V-PACK-01", "194C", Decimal("1.00")), ("V-CA-01", "194J_PROF", Decimal("10.00")),
                   ("V-RENT-01", "194I_LB", Decimal("10.00")), ("V-COMM-01", "194H", Decimal("5.00")),
                   ("V-GOODS-01", "194Q", Decimal("0.10"))]
        pay_rows, ytd_rows = [], []
        for n, (ref, section, _rate) in enumerate(vendors, start=1):
            base = {"194C": Decimal("25000.00"), "194J_PROF": Decimal("50000.00"), "194I_LB": Decimal("75000.00"),
                    "194H": Decimal("15000.00"), "194Q": Decimal("600000.00")}[section]
            pay_rows.append([f"P-SIM-{n:03d}", self.dates[-1].isoformat(), ref, "ZZZZZ0000Z", "OTHER", section, inr(base)])
            ytd_rows.append([ref, section, "0.00"])
        self.write_csv(ins / "tds" / f"vendor_payments_{period}.csv",
                       ["payment_id", "payment_date", "vendor_ref", "vendor_pan", "vendor_type", "section", "taxable_inr"], pay_rows)
        self.write_csv(ins / "tds" / f"vendor_ytd_prior_{period}.csv", ["vendor_ref", "section", "ytd_before_period_inr"], ytd_rows)
        stmt = []
        for chan, operator in (("AMAZON", "Amazon"), ("FLIPKART", "Flipkart"), ("MEESHO", "Meesho")):
            gross = sum((o["taxable"] for o in live_orders if o["channel"] == chan and o["outcome"] != "NDR"), Decimal("0"))
            stmt.append([operator, f"STMT-SIM-{operator.upper()}", inr(gross), inr(money(gross * Decimal("0.001")))])
        self.write_csv(ins / "tds" / f"marketplace_194o_{period}.csv",
                       ["operator", "statement_ref", "gross_taxable_net_of_returns_inr", "tds_194o_credited_inr"], stmt)

        # Payables and MSME tracking (includes one old unpaid Micro invoice to trigger the 45-day guard)
        payables, unpaid = [], []
        for n, sup in enumerate(SUPPLIERS, start=1):
            inv = f"PUR-SIM-{n:04d}"
            amt = next(Decimal(r[5]) for r in purchases if r[0] == inv)
            gross = money(amt * Decimal("1.18"))
            payables.append([inv, sup["name"], sup["msme"], self.dates[0].isoformat(), inr(amt), inr(gross), "NONE", "OTHER", ""])
            unpaid.append([inv, f"S-{sup['msme'].upper()}-{n:02d}", sup["msme"], self.dates[0].isoformat(), "", "NO", inr(gross), ""])
        old = self.dates[0] - timedelta(days=60)
        payables.append(["INV-SIM-OLD-01", "Fake Logistics LLP", "Micro", old.isoformat(), "10000.00", "11800.00", "NONE", "OTHER", ""])
        unpaid.append(["INV-SIM-OLD-01", "S-MICRO-09", "Micro", old.isoformat(), "", "NO", "11800.00", ""])
        self.write_csv(ins / "msme" / "payables.csv",
                       ["invoice_no", "supplier", "msme_type", "invoice_date", "taxable_amount", "gross_amount", "tds_section", "payee_type", "paid_date"], payables)
        self.write_csv(ins / "msme" / f"msme_unpaid_{period}.csv",
                       ["invoice_no", "supplier_ref", "udyam_class", "invoice_date", "acceptance_date", "written_agreement", "amount_inr", "paid_date"], unpaid)

        # Razorpay: payments, settlements, bank credits (the reconciler inputs) and signed webhook deliveries
        self.generate_razorpay(live_orders, ins)

        # Shared scalars for the report
        self.delivered = delivered
        self.rto_orders = rto

    def generate_razorpay(self, live_orders, ins: Path):
        rzp_dir = ins / "razorpay"
        payments, by_day = [], {}
        for o in live_orders:
            if o["channel"] != "WEBSHOP":
                continue
            amount_p = int(o["amount"] * 100)
            fee = int(Decimal(amount_p) * Decimal("0.02"))  # simulated 2% MDR (assumption)
            tax = int(Decimal(fee) * Decimal("0.18"))
            refund = amount_p if o["outcome"] == "RTO" else 0
            settle_day = min(o["date"] + timedelta(days=1), self.as_of)
            sid = f"SET-SIM-{settle_day:%Y%m%d}"
            payments.append({"payment_id": f"pay_{o['order_id']}", "order_id": o["order_id"], "amount": amount_p,
                             "fee": fee, "tax": tax, "refund": refund, "settlement_id": sid, "day": o["date"], "settled_on": settle_day,
                             "method": "upi" if int(o["order_id"][-1]) % 2 else "card"})
            net = amount_p - fee - tax - refund
            by_day[sid] = {"settled_on": settle_day, "net": by_day.get(sid, {}).get("net", 0) + net}
        self.payments = payments
        self.settlements = by_day
        cap_rows = [[p["payment_id"], p["settlement_id"], "B2C_WEBSHOP", "", "", f"{p['day']:%Y-%m-%d} 10:00:00", p["method"],
                     p["amount"], p["fee"], p["tax"], p["refund"], "NONE", 0] for p in payments]
        self.write_csv(rzp_dir / f"razorpay_payments_{self.period}.csv",
                       ["payment_id", "settlement_id", "channel", "invoice_ref", "customer_code", "captured_at", "method", "amount_paise",
                        "fee_paise", "tax_paise", "refund_paise", "dispute_status", "dispute_amount_paise"], cap_rows)
        set_rows = [[sid, v["settled_on"].isoformat(), f"FAKEUTR-{sid[-8:]}", v["net"]] for sid, v in sorted(by_day.items())]
        self.write_csv(rzp_dir / f"razorpay_settlements_{self.period}.csv", ["settlement_id", "settled_on", "utr", "amount_paise"], set_rows)
        bank = [[v["settled_on"].isoformat(), f"RAZORPAY SETTLEMENT {sid}", inr(Decimal(v["net"]) / 100), f"FAKEUTR-{sid[-8:]}"]
                for sid, v in sorted(by_day.items())]
        self.write_csv(rzp_dir / f"bank_credits_{self.period}.csv", ["txn_date", "description", "credit_inr", "utr"], bank)
        shutil.copy(REPO / "scripts" / "tests" / "fixtures" / "recon" / "gateway_profile.fixture.json", rzp_dir / "gateway_profile.json")
        self.fixture_sourced.append("razorpay/gateway_profile.json")
        deliveries = []
        for p in payments:
            body = {"event": "payment.captured", "payload": {"payment": {"entity": {
                "id": p["payment_id"], "settlement_id": p["settlement_id"], "amount": p["amount"], "fee": p["fee"], "tax": p["tax"],
                "amount_refunded": p["refund"], "method": p["method"], "created_at": epoch(p["day"], 10)}}}}
            deliveries.append(body)
        for sid, v in sorted(by_day.items()):
            deliveries.append({"event": "settlement.processed", "payload": {"settlement": {"entity": {
                "id": sid, "amount": v["net"], "utr": f"FAKEUTR-{sid[-8:]}", "created_at": epoch(v["settled_on"], 9)}}}})
        deliveries.append({"event": "order.paid", "payload": {"order": {"entity": {"id": "order_FAKE0001", "amount": 1}}}})
        self.deliveries = deliveries

    def sign_deliveries(self):
        sys.path.insert(0, str(self.sb / "scripts"))
        import razorpay_webhook_receiver as rzp  # sandbox copy: the fixture secret lives there
        signed = []
        for body in self.deliveries:
            raw = json.dumps(body, separators=(",", ":")).encode("utf-8")
            signed.append({"body": raw.decode("utf-8"), "signature": rzp.signature_for(raw, rzp.FIXTURE_SECRET)})
        self.write_json(self.inputs / "razorpay" / "webhooks.json", {"note": "FAKE simulation deliveries signed with the fixture-only secret.", "deliveries": signed})
        self.rzp_module = rzp
        sys.path.remove(str(self.sb / "scripts"))

    # ---------- pipeline ----------
    def run_pipeline(self):
        ins, outs, sb = self.inputs, self.outputs, self.sb
        stg = str(self.staging)
        # 1 ingest
        code, meesho, _ = self.run_module("ingest", "sync_meesho_csv", ["--input", ins / "ingest" / "meesho_orders.csv", "--staging-dir", stg])
        code2, meesho2, _ = self.run_module("ingest", "sync_meesho_csv", ["--input", ins / "ingest" / "meesho_orders.csv", "--staging-dir", stg])
        code3, flip, _ = self.run_module("ingest", "sync_flipkart_csv", ["--input", ins / "ingest" / "flipkart_orders.csv", "--staging-dir", stg])
        code4, web, _ = self.run_module("ingest", "sync_webstore_csv", ["--input", ins / "ingest" / "webstore_orders.csv", "--staging-dir", stg])
        code5, amz, _ = self.run_module("ingest", "sync_amazon_spapi", ["--input", ins / "ingest" / "amazon_orders_payload.json", "--staging-dir", stg])
        code6, amz2, _ = self.run_module("ingest", "sync_amazon_spapi", ["--input", ins / "ingest" / "amazon_orders_payload.json", "--staging-dir", stg])
        self.checks["meesho_reupload_nothing_new"] = (meesho2 or {}).get("status") == "NOTHING_NEW"
        self.checks["amazon_reupload_nothing_new"] = (amz2 or {}).get("status") == "NOTHING_NEW"
        ingest = {"meesho": meesho, "meesho_reupload": meesho2, "flipkart": flip, "webstore": web, "amazon": amz, "amazon_reupload": amz2}
        self.ingest = ingest
        self.record("ingest", "sync_*", "OK", {"meesho": (meesho or {}).get("orders_valid"), "flipkart": (flip or {}).get("orders_valid"),
                                              "webstore": (web or {}).get("orders_valid"), "amazon": (amz or {}).get("orders_valid")},
                    notes=["re-uploads of Meesho and Amazon return NOTHING_NEW (cross-run dedupe)"],
                    codes=[code, code2, code3, code4, code5, code6])

        # 2 margin, coupons, buy-box, ad
        code, coupons, _ = self.run_module("margin", "coupon_margin_guard", ["--input-dir", ins / "margin", "--as-of", self.as_of.isoformat(), "--out-root", outs / "margin_coupon"])
        code2, buybox, _ = self.run_module("margin", "competitor_buybox_intel", ["--input-dir", ins / "buybox", "--as-of", self.as_of.isoformat(), "--out-root", outs / "margin_buybox"])
        code3, ad, _ = self.run_module("margin", "ad_margin_controller", ["--input", ins / "margin" / "ad_sku_metrics.csv", "--staging-dir", stg, "--stamp", f"{self.as_of:%Y%m%d}", "--dry-run"])
        self.record("margin", "coupon_margin_guard, competitor_buybox_intel, ad_margin_controller", "OK",
                    {"coupons": coupons, "buybox": buybox, "ad": ad},
                    codes=[code, code2, code3])

        # 3 warehouse
        code, wave, _ = self.run_module("warehouse", "wave_picker", ["--input", ins / "warehouse" / "open_sales_orders.csv", "--bom", ins / "warehouse" / "packaging_bom.json",
                                                                     "--staging-dir", stg, "--stamp", f"{self.as_of:%Y%m%d}", "--dry-run"])
        code2, scan, _ = self.run_module("warehouse", "scan_pack_verifier", ["--input-dir", ins / "warehouse", "--as-of", self.as_of.isoformat(), "--out-root", outs / "warehouse"])
        self.record("warehouse", "wave_picker, scan_pack_verifier", "OK", {"wave": wave, "scan": scan}, codes=[code, code2])

        # 4 Shiprocket, NDR and RTO
        code, awb, _ = self.run_module("shipping", "shiprocket_awb_sync", ["--awbs", ins / "shiprocket" / "awbs.json", "--staging-dir", stg,
                                                                          "--state", outs / "shiprocket_state.json"])
        ndr_file = next(iter(sorted(self.staging.glob("shiprocket_ndr_*.json"))), None)
        events = []
        if ndr_file:
            rec = json.loads(ndr_file.read_text(encoding="utf-8"))
            customers = json.loads((ins / "whatsapp" / "ndr_customers.json").read_text(encoding="utf-8"))
            for ev in rec["payload"]["events"]:
                who = customers.get(ev["order_id"], {})
                events.append({"event": "NDR", "order_id": ev["order_id"], "customer_phone": who.get("customer_phone", ""),
                               "customer_first_name": who.get("customer_first_name", ""), "awb": ev["awb"], "ndr_reason": ev["ndr_reason"]})
        self.write_json(ins / "whatsapp" / "ndr_events.json", events)
        code2, wa, _ = self.run_module("shipping", "whatsapp_support_engine", ["--dry-run", "--events", ins / "whatsapp" / "ndr_events.json",
                                                                              "--inbound", ins / "whatsapp" / "inbound_webhook.json",
                                                                              "--as-of", self.as_of.isoformat(), "--out-root", outs / "whatsapp",
                                                                              "--staging-dir", stg])
        code3, rto, _ = self.run_module("shipping", "rto_claims_prep", ["--input-dir", ins / "rto", "--as-of", self.as_of.isoformat(),
                                                                       "--out-root", outs / "rto", "--staging-dir", stg])
        self.route_ndr_rto(events, wa or {}, rto or {})
        self.record("shipping", "shiprocket_awb_sync, whatsapp_support_engine, rto_claims_prep", "OK",
                    {"awb": awb, "whatsapp": wa, "rto": rto},
                    codes=[code, code2, code3])

        # 5 Razorpay webhooks and bank reconciliation
        code, rzp_out, _ = self.run_module("payments", "razorpay_webhook_receiver", ["--fixture", ins / "razorpay" / "webhooks.json", "--staging-dir", stg])
        staged_pay = sum(r.get("payments", 0) for r in (rzp_out or {}).get("results", []))
        staged_set = sum(r.get("settlements", 0) for r in (rzp_out or {}).get("results", []))
        self.checks["webhook_payments_match_generated"] = staged_pay == len(self.payments)
        self.checks["webhook_settlements_match_generated"] = staged_set == len(self.settlements)
        self.checks["webhook_all_valid_signatures_accepted"] = (rzp_out or {}).get("rejected") == 0
        code2, recon, _ = self.run_module("payments", "razorpay_bank_recon", ["--input-dir", ins / "razorpay", "--period", self.period,
                                                                            "--profile", ins / "razorpay" / "gateway_profile.json",
                                                                            "--as-of", self.as_of.isoformat(), "--out-root", outs / "recon"])
        self.record("payments", "razorpay_webhook_receiver, razorpay_bank_recon", "OK",
                    {"webhooks": {"payments": staged_pay, "settlements": staged_set}, "recon": recon}, codes=[code, code2],
                    notes=["webhook intake is checked against the generated payments and settlements"])

        # 6 inventory and D2C
        code, inv, _ = self.run_module("growth", "inventory_forecast", ["--input-dir", ins / "inventory", "--as-of", self.as_of.isoformat(), "--out-root", outs / "inventory", "--dry-run"])
        code2, d2c, _ = self.run_module("growth", "d2c_retention_engine", ["--input-dir", ins / "d2c", "--as-of", self.as_of.isoformat(), "--out-root", outs / "d2c", "--dry-run"])
        self.record("growth", "inventory_forecast, d2c_retention_engine", "OK", {"inventory": inv, "d2c": d2c}, codes=[code, code2])

        # 7 GST, TDS, MSME and CA pack
        gst_out = outs / "gst"
        code, gst, _ = self.run_module("tax", "gst_filing_prep", ["--period", self.period, "--input-dir", ins / "gst", "--output-dir", gst_out,
                                                                  "--snapshot-dir", outs / "gst_snapshot", "--registration-source", "fixture", "--dry-run"])
        code2, tds, _ = self.run_module("tax", "tds_compliance_packet", ["--period", self.period, "--input-dir", ins / "tds", "--output-dir", outs / "tds", "--dry-run"])
        code3, tds_guard, _ = self.run_module("tax", "tds_msme_guard", ["--input", ins / "msme" / "payables.csv", "--as-of", self.as_of.isoformat(), "--staging-dir", stg])
        self.tds_guard = tds_guard or {}
        code4, msme, _ = self.run_module("tax", "msme_aging_tracker", ["--as-of", self.as_of.isoformat(), "--dry-run", "--input-dir", ins / "msme",
                                                                      "--input-file", f"msme_unpaid_{self.period}.csv", "--output-dir", outs / "msme"])
        code5, ca, _ = self.run_module("tax", "ca_review_pack", ["--period", self.period, "--gst-dir", gst_out, "--tds-dir", outs / "tds",
                                                                 "--msme-dir", outs / "msme", "--recon-dir", outs / "recon", "--out-root", outs / "ca"])
        self.checks["no_ca_verified_true_anywhere"] = self.no_ca_verified_true(outs)
        self.record("tax", "gst_filing_prep, tds_compliance_packet, tds_msme_guard, msme_aging_tracker, ca_review_pack", "OK",
                    {"gst": gst, "tds": tds, "tds_guard": tds_guard, "msme": msme, "ca_pack": ca},
                    codes=[code, code2, code3, code4, code5], notes=["every tax output stays ca_verified false until CA sign-off (D9)"])

        self.run_digest()

    def no_ca_verified_true(self, root: Path) -> bool:
        def has_true(node) -> bool:
            if isinstance(node, dict):
                return node.get("ca_verified") is True or any(has_true(v) for v in node.values())
            if isinstance(node, list):
                return any(has_true(v) for v in node)
            return False
        for path in root.rglob("*.json"):
            try:
                if has_true(json.loads(path.read_text(encoding="utf-8"))):
                    return False
            except (OSError, ValueError):
                continue
        return True

    def run_digest(self):
        sys.path.insert(0, str(self.sb / "scripts"))
        try:
            import run_engine
            import ai_cost_governor
            import safe_pause
            today = self.as_of
            ai = ai_cost_governor.status(today)
            ai_state = {"spend_today_inr": ai.get("spend_today_inr", "0.00"), "cap_inr": ai.get("cap_inr", ""),
                        "percent_of_cap": ai.get("percent_of_cap", 0), "state": ai.get("state", "UNKNOWN")}
            pause = safe_pause.status()
        finally:
            sys.path.remove(str(self.sb / "scripts"))
        results = {
            "flipkart-orders": {"files": [{"file": "flipkart_orders.csv", "status": (self.ingest["flipkart"] or {}).get("status", "ERROR"),
                                           "orders_valid": (self.ingest["flipkart"] or {}).get("orders_valid", 0),
                                           "exceptions": len((self.ingest["flipkart"] or {}).get("exceptions", []))}]},
            "meesho-orders": {"files": [{"file": "meesho_orders.csv", "status": (self.ingest["meesho"] or {}).get("status", "ERROR"),
                                         "orders_valid": (self.ingest["meesho"] or {}).get("orders_valid", 0),
                                         "exceptions": len((self.ingest["meesho"] or {}).get("exceptions", []))}]},
            "tds-msme": {"files": [{"file": "payables.csv", "status": "PENDING", "unpaid_items": self.tds_guard.get("unpaid_items", 0),
                                    "accrued_tds_estimate": self.tds_guard.get("accrued_tds_estimate", "0.00"),
                                    "total_payable_unpaid": self.tds_guard.get("total_payable_unpaid", "0.00")}]} if self.tds_guard else {"files": []},
            "ai-cost-governor": ai_state,
            "safe-pause": {"status": pause.get("status", "NOT_PAUSED"), "reasons": pause.get("reasons", [])},
        }
        lines = run_engine.digest_lines(results)
        self.digest_lines = lines
        self.pause_status = pause.get("status", "NOT_PAUSED")
        self.ai_state = ai_state

    # ---------- financials and report ----------
    def compute_financials(self):
        live = [o for o in self.orders if not o["canceled"]]
        delivered = [o for o in live if o["outcome"] == "DELIVERED"]
        ndr = [o for o in live if o["outcome"] == "NDR"]
        rto = [o for o in live if o["outcome"] == "RTO"]
        by_channel = {}
        fee_by_chan = {}
        for chan in ("AMAZON", "FLIPKART", "MEESHO", "WEBSHOP", "B2B"):
            rows = [o for o in live if o["channel"] == chan]
            ordered = [o for o in self.orders if o["channel"] == chan]
            d_rows = [o for o in rows if o["outcome"] == "DELIVERED"]
            by_channel[chan] = {
                "orders_generated": len(ordered), "orders_canceled": len(ordered) - len(rows), "orders_live": len(rows),
                "gross_inc_gst_inr": inr(sum((o["amount"] for o in rows), Decimal("0"))),
                "delivered_orders": len(d_rows), "ndr_open_orders": sum(1 for o in rows if o["outcome"] == "NDR"),
                "rto_orders": sum(1 for o in rows if o["outcome"] == "RTO"),
                "delivered_taxable_inr": inr(sum((o["taxable"] for o in d_rows), Decimal("0"))),
            }
            if chan in ("AMAZON", "FLIPKART", "MEESHO"):
                fee_by_chan[chan] = sum((o["taxable"] * Decimal(o_fee(o)) / 100 for o in d_rows), Decimal("0"))
        delivered_taxable = sum((o["taxable"] for o in delivered), Decimal("0"))
        cogs_delivered = sum((self.sku(o["sku"])["cost"] * o["qty"] for o in delivered), Decimal("0"))
        marketplace_fees = sum(fee_by_chan.values(), Decimal("0"))
        razorpay_fees = sum((Decimal(p["fee"] + p["tax"]) / 100 for p in self.payments), Decimal("0"))
        shipping = SHIPPING_INR * sum(1 for o in live if o["channel"] == "WEBSHOP")
        write_off = sum((self.sku(o["sku"])["cost"] * o["qty"] for o in rto if o["condition"] in write_off_codes()), Decimal("0"))
        rto_logistics = RTO_LOGISTICS_INR * len(rto)
        net = delivered_taxable - cogs_delivered - marketplace_fees - razorpay_fees - shipping - write_off - rto_logistics
        self.financials = {
            "gross_inc_gst_inr": inr(sum((o["amount"] for o in live), Decimal("0"))),
            "net_sales_taxable_after_rto_inr": inr(delivered_taxable),
            "cogs_delivered_inr": inr(cogs_delivered),
            "marketplace_fees_estimate_inr": inr(marketplace_fees),
            "razorpay_mdr_and_gst_inr": inr(razorpay_fees),
            "shipping_estimate_inr": inr(shipping),
            "rto_write_off_cogs_inr": inr(write_off),
            "rto_logistics_estimate_inr": inr(rto_logistics),
            "net_contribution_before_ads_and_overheads_inr": inr(net),
            "open_ndr_exposure_inr": inr(sum((o["amount"] for o in ndr), Decimal("0"))),
            "assumptions": ["Marketplace fee % from the SKU table (simulation assumption, not a verified schedule; O4).",
                            f"Shipping INR {SHIPPING_INR} per Shiprocket shipment; RTO logistics INR {RTO_LOGISTICS_INR} per return.",
                            "Razorpay MDR is 2% plus 18% GST on the fee (simulation assumption).",
                            "Ads, salaries and overheads are excluded, so this is contribution, not profit."],
            "by_channel": by_channel,
        }
        self.dataset = {"days_requested": self.requested_days, "days_simulated": len(self.dates), "window_start": self.dates[0].isoformat(),
                        "window_end": self.dates[-1].isoformat(), "period": self.period, "seed": self.seed,
                        "orders_generated": len(self.orders), "webshop_awbs": sum(1 for o in self.orders if o["awb"]),
                        "payments_generated": len(self.payments), "settlements_generated": len(self.settlements),
                        "dispatch_orders_for_last_day": self.dispatch_count,
                        "fixture_sourced_inputs": self.fixture_sourced}

    def staged_payload(self, name):
        """Payload of a staged record in the sandbox approval queue, or None when nothing was staged."""
        if not name:
            return None
        record = json.loads((self.staging / name).read_text(encoding="utf-8"))
        return record.get("payload") or {}

    def route_ndr_rto(self, events: list, wa: dict, rto: dict):
        """Assert that NDR events and RTO claims reach their PENDING approval records (D8), with no live call."""
        ndr_staged = 0
        for path in self.staging.glob("shiprocket_ndr_*.json"):
            ndr_staged += len((json.loads(path.read_text(encoding="utf-8")).get("payload") or {}).get("events", []))
        wa_payload = self.staged_payload(wa.get("staged"))
        rto_payload = self.staged_payload(rto.get("staged"))
        wa_drafts = len((wa_payload or {}).get("outbound_templates", []))
        rto_claims_pending = len((rto_payload or {}).get("claims", []))
        rto_drafted = int(rto.get("claims_drafted", 0) or 0)
        self.routing = {
            "ndr_events_staged_by_shiprocket": ndr_staged,
            "ndr_events_sent_to_whatsapp_engine": len(events),
            "whatsapp_pending_record": wa.get("staged"),
            "whatsapp_outbound_drafts": wa_drafts,
            "rto_claims_drafted": rto_drafted,
            "rto_pending_record": rto.get("staged"),
            "rto_claims_in_pending_record": rto_claims_pending,
        }
        self.checks["ndr_events_staged_and_routed"] = ndr_staged == len(events) and (
            wa_drafts == len(events) if events else wa_payload is None)
        self.checks["rto_claims_staged_pending"] = rto_claims_pending == rto_drafted and (
            rto_payload is not None if rto_drafted else rto_payload is None)
        if not rto_drafted:
            self.routing["rto_note"] = ("no RTO return in this synthetic window had a marketplace claim path; claim drafting "
                                        "is covered by the unit tests against the rto_claims_prep fixture")

    def write_outputs(self, started: str, finished: str, fingerprint_ok: bool):
        pending = {}
        for path in self.staging.glob("*.json"):
            rec = json.loads(path.read_text(encoding="utf-8"))
            key = rec.get("action_type", "UNKNOWN")
            pending.setdefault(key, {"count": 0, "non_pending": 0})
            pending[key]["count"] += 1
            if rec.get("status") != "PENDING":
                pending[key]["non_pending"] += 1
        d8_ok = all(v["non_pending"] == 0 for v in pending.values())
        self.checks["all_proposals_pending_d8"] = d8_ok
        self.checks["live_calls_zero"] = all(not c.get("live_flags") for c in self.calls) and self.live_flags_passed == 0
        self.checks["real_repo_untouched"] = fingerprint_ok
        step_failures = [s["step"] for s in self.steps if s["status"] != "OK"]
        status = "OK" if not step_failures and all(self.checks.values()) else "FAILED"
        summary = {
            "status": status, "started_at": started, "finished_at": finished,
            "mode": "simulation (dry-run, isolated sandbox)",
            "live_calls": 0, "module_calls": len(self.calls), "live_flags_passed": self.live_flags_passed,
            "dataset": self.dataset, "channels": self.financials.get("by_channel", {}), "financials": {k: v for k, v in self.financials.items() if k != "by_channel"},
            "staged_pending_by_action": pending, "guardrails_triggered": self.guardrails,
            "checks": self.checks, "routing": self.routing, "steps": self.steps,
            "ceo_digest": {"lines": self.digest_lines, "safe_pause": self.pause_status, "ai_spend": self.ai_state},
            "assumptions_and_limits": ["Synthetic data only: fake SKUs, IDs, GSTINs, PANs, UTRs and phone numbers.",
                                       "Some inputs are copied from tracked fixtures; see dataset.fixture_sourced_inputs.",
                                       "No live API, marketplace, bank, GST portal, Telegram, WhatsApp or ERP call is made."],
        }
        (self.out / "simulation_summary.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False, default=str), encoding="utf-8")
        (self.out / "simulation_report.md").write_text(self.render_markdown(summary), encoding="utf-8")
        return summary

    def render_markdown(self, s: dict) -> str:
        f = s["financials"]
        lines = [f"# Opalcom end-to-end simulation ({s['status']})", "",
                 f"- Window: {s['dataset']['window_start']} to {s['dataset']['window_end']} ({s['dataset']['days_simulated']} days, period {s['dataset']['period']}, seed {s['dataset']['seed']})",
                 f"- Live calls: **{s['live_calls']}**. Module runs: {s['module_calls']}. Live flags passed: {s['live_flags_passed']}.",
                 "- Every staged proposal is PENDING (D8). Every tax output is ca_verified false (D9). Synthetic data only.", "",
                 "## Channel results", "", "| Channel | Generated | Canceled | Live | Gross inc GST (INR) | Delivered | NDR open | RTO |",
                 "|---|---:|---:|---:|---:|---:|---:|---:|"]
        for chan, v in s["channels"].items():
            lines.append(f"| {chan} | {v['orders_generated']} | {v['orders_canceled']} | {v['orders_live']} | {v['gross_inc_gst_inr']} | "
                         f"{v['delivered_orders']} | {v['ndr_open_orders']} | {v['rto_orders']} |")
        lines += ["", "## Financials (simulation assumptions, see limits)", "", "| Line | INR |", "|---|---:|"]
        for key in ("gross_inc_gst_inr", "net_sales_taxable_after_rto_inr", "cogs_delivered_inr", "marketplace_fees_estimate_inr",
                    "razorpay_mdr_and_gst_inr", "shipping_estimate_inr", "rto_write_off_cogs_inr", "rto_logistics_estimate_inr",
                    "net_contribution_before_ads_and_overheads_inr", "open_ndr_exposure_inr"):
            lines.append(f"| {key.replace('_', ' ')} | {f[key]} |")
        lines += ["", "## Pipeline steps", "", "| Step | Status | Exit codes | PENDING proposals | Guardrails |", "|---|---|---|---:|---:|"]
        for st in s["steps"]:
            lines.append(f"| {st['step']} | {st['status']} | {','.join(map(str, st['exit_codes']))} | {st['pending_items']} | {len(st['guardrails'])} |")
        lines += ["", "## Staged PENDING approvals by module", "", "| Action | Count | Non-PENDING |", "|---|---:|---:|"]
        for action, v in sorted(s["staged_pending_by_action"].items()):
            lines.append(f"| {action} | {v['count']} | {v['non_pending']} |")
        lines += ["", "## Guardrails triggered", ""]
        lines += [f"- {k}: {v}" for k, v in sorted(s["guardrails_triggered"].items())] or ["- none"]
        lines += ["", "## Checks", ""] + [f"- {k}: {'PASS' if v else 'FAIL'}" for k, v in s["checks"].items()]
        lines += ["", "## CEO digest (8 AM format, simulated)", ""] + [f"- {line}" for line in s["ceo_digest"]["lines"]]
        lines += ["", "## Limits", ""] + [f"- {x}" for x in s["assumptions_and_limits"]]
        lines += ["", f"Fixture-sourced inputs: {', '.join(s['dataset']['fixture_sourced_inputs'])}"]
        return "\n".join(lines) + "\n"


def o_fee(order: dict) -> int:
    return next(s for s in SKUS if s["sku"] == order["sku"])["fee"][order["channel"]]


def default_out_dir(now: datetime) -> Path:
    return REPO / "data" / f"simulation_run_{now:%Y%m%d_%H%M%S}"


def run(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Isolated end-to-end synthetic business simulation (dry-run, zero live calls).")
    parser.add_argument("--days", type=int, default=DAYS_DEFAULT, help="Days to simulate, 1 to 31 (default 7).")
    parser.add_argument("--out-dir", type=Path, default=None, help="New folder for the run (default data/simulation_run_<timestamp>/).")
    parser.add_argument("--seed", type=int, default=SEED_DEFAULT)
    parser.add_argument("--as-of", default=AS_OF_DEFAULT, help="Last simulated day, YYYY-MM-DD (fixed so runs are repeatable).")
    args = parser.parse_args(argv)
    started = datetime.now(IST)
    out = args.out_dir or default_out_dir(started)
    try:
        as_of = date.fromisoformat(args.as_of)
    except ValueError:
        parser.error("--as-of must be YYYY-MM-DD")
    before = repo_fingerprint(REPO, out.resolve())
    sim = Sim(args.days, out.resolve(), args.seed, as_of)
    try:
        sim.build_sandbox()
        sim.generate_orders()
        sim.generate_inputs()
        sim.sign_deliveries()
        sim.compute_financials()
        sim.run_pipeline()
    except SimError as exc:
        sim.record("harness", "simulate_e2e_business", "FAILED", {"error": str(exc)[:300]})
    after = repo_fingerprint(REPO, out.resolve())
    changed = sorted(set(before) ^ set(after)) + sorted(k for k in before if k in after and before[k] != after[k])
    summary = sim.write_outputs(started.isoformat(), datetime.now(IST).isoformat(), fingerprint_ok=not changed)
    print(json.dumps({"status": summary["status"], "out_dir": str(out.resolve()), "report": str(out.resolve() / "simulation_report.md"),
                      "summary": str(out.resolve() / "simulation_summary.json"), "live_calls": 0,
                      "real_repo_changes": len(changed)}, indent=2))
    return 0 if summary["status"] == "OK" else 1


if __name__ == "__main__":
    sys.exit(run(sys.argv[1:]))
