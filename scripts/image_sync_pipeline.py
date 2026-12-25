"""Product image pipeline: validate raw SKU images, render marketplace and webshop renditions, stage a PENDING packet,
and (after promoter approval) build the ERPNext Website Item and marketplace image payloads.

STRUCTURAL TEMPLATE. Renditions sizes and marketplace image field names are NOT verified against live marketplace or
ERPNext documentation. Dry-run only. Nothing is uploaded to MinIO, sent to ERPNext, or pushed to a marketplace.
--live exits 3 (CLAUDE.md §2A, D8).

Input (repo-relative by default):
  scripts/tests/fixtures/image_sync/raw/<SKU>/main.<jpg|jpeg|png|webp>   required
  scripts/tests/fixtures/image_sync/raw/<SKU>/gallery_<N>.<ext>          optional, up to 8, read in numeric order

Stage 1 (default, --dry-run): validate and render.
  Hard fail:  longest side < 1000 px, unreadable file, or missing main image. The SKU is rejected.
  Soft flag:  non-RGB mode (converted to sRGB), or a main image whose border is not near-white. The SKU stays PENDING
              and the flag is shown to the promoter.
  Writes renditions to data/staging_approvals/image_sync_renditions/<SKU>/ and a packet
  data/staging_approvals/image_sync_<YYYYMMDD>.json with every SKU status PENDING. Nothing is approved.

Stage 2 (--apply-approved --packet PATH --base-url URL): runs only after the promoter sets an item's status to APPROVED
  in the packet file. Each rendition's SHA-256 is rechecked against the packet. Only approved items with a verified main
  rendition produce payloads, written as PENDING_EXECUTION to data/staging_approvals/:
    erp_website_items_<YYYYMMDD>.json    ERPNext Website Item payloads (not saved)
    marketplace_feeds/amazon_images_<YYYYMMDD>.csv, flipkart_images_<YYYYMMDD>.csv, meesho_images_<YYYYMMDD>.csv
  A placeholder or non-https --base-url refuses the apply step.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import re
import sys
from dataclasses import dataclass
from datetime import date
from pathlib import Path

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import DEFAULT_STAGING_DIR, REPO_ROOT, now_ist  # noqa: E402
from media_pipeline import (  # noqa: E402
    SPEC_AMAZON, SPEC_FLIPKART, SPEC_MEESHO, MediaError, Spec, encode, fit_on_white, to_srgb, validate_sku,
)
from gst_filing_prep import write_json  # noqa: E402

EXIT_REFUSED = 3
STATUS = "PENDING"
LIVE_REFUSAL = (
    "live mode is not built: MinIO uploads, ERPNext writes and marketplace pushes stay refused until the owner "
    "approves a live run (CLAUDE.md §2A, D8). Use --dry-run or --apply-approved, which write staging files only."
)
MIN_LONG_SIDE = 1000
WHITE_THRESHOLD = 250          # a border pixel counts as white when every channel is at least this value
WHITE_FRACTION_MIN = 0.95      # below this share of white border pixels, the main image gets a background flag
MAX_GALLERY = 8
IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp"}
GALLERY_PATTERN = re.compile(r"^gallery_(\d+)$")
BUCKET_RAW = "opalcom-raw-images"        # MinIO source bucket (live read not built; dry-run reads local fixtures)
BUCKET_APPROVED = "opalcom-approved-media"  # MinIO target for approved renditions (upload not built)
DEFAULT_INPUT = REPO_ROOT / "scripts" / "tests" / "fixtures" / "image_sync" / "raw"
STAGING_ROOT = DEFAULT_STAGING_DIR
RENDITION_DIR_NAME = "image_sync_renditions"
FEEDS_DIR_NAME = "marketplace_feeds"

# Channel mains reuse the confirmed specs in media_pipeline.py (single source of truth):
#   Amazon 2000 px, Flipkart 1500 px (confirmed 2026-12-18), Meesho 1080 px.
# The webshop thumbnail (800 px WebP) and gallery (1200 px JPEG) come from the 2026-12-25 owner request and are NOT
# verified against marketplace or ERPNext documentation.
SPEC_GALLERY = Spec("gallery_hi_res", 1200, "JPEG", None)
SPEC_THUMB = Spec("webshop_thumb", 800, "WEBP", None)
SPEC_WARNING = (
    "Channel mains use media_pipeline.py confirmed specs (Amazon 2000 px, Flipkart 1500 px, Meesho 1080 px). "
    "The 800 px WebP webshop thumbnail and 1200 px gallery are the owner's request, NOT verified against marketplace "
    "or ERPNext documentation. Marketplace image field names are UNVERIFIED."
)
PLACEHOLDER_MARKERS = ("CHANGE_ME", "TODO", "[REPLACE")


class ImageSyncError(RuntimeError):
    pass


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def find_main(folder: Path) -> Path | None:
    for ext in sorted(IMAGE_EXTENSIONS):
        for candidate in (folder / f"main{ext}", folder / f"main{ext.upper()}"):
            if candidate.is_file():
                return candidate
    return None


def find_gallery(folder: Path) -> list[Path]:
    found = []
    for p in folder.iterdir():
        m = GALLERY_PATTERN.match(p.stem)
        if p.is_file() and m and p.suffix.lower() in IMAGE_EXTENSIONS:
            found.append((int(m.group(1)), p))
    return [p for _, p in sorted(found)][:MAX_GALLERY]


def border_white_fraction(rgb: Image.Image) -> float:
    """Share of sampled border pixels that are white (every channel >= WHITE_THRESHOLD)."""
    w, h = rgb.size
    px = rgb.load()
    step = max(1, (2 * (w + h)) // 4000)
    samples = [px[x, 0] for x in range(0, w, step)] + [px[x, h - 1] for x in range(0, w, step)]
    samples += [px[0, y] for y in range(0, h, step)] + [px[w - 1, y] for y in range(0, h, step)]
    white = sum(1 for r, g, b in samples if min(r, g, b) >= WHITE_THRESHOLD)
    return round(white / len(samples), 4)


def assess(path: Path) -> dict:
    """Quality check of one source image. Returns hard_fail reasons and soft review flags."""
    hard, soft = [], []
    try:
        with Image.open(path) as opened:
            opened.load()
            width, height, mode = opened.size[0], opened.size[1], opened.mode
            white = border_white_fraction(to_srgb(opened))
    except (OSError, MediaError, ValueError) as exc:
        return {"file": path.name, "hard_fail": ["UNREADABLE_IMAGE"], "review_flags": [], "error": type(exc).__name__}
    if max(width, height) < MIN_LONG_SIDE:
        hard.append(f"LONGEST_SIDE_BELOW_{MIN_LONG_SIDE}")
    if mode != "RGB":
        soft.append(f"CONVERTED_FROM_{mode}_TO_SRGB")
    return {"file": path.name, "width": width, "height": height, "mode": mode, "border_white_fraction": white,
            "hard_fail": hard, "review_flags": soft}


def render(path: Path, spec: Spec, out_path: Path) -> dict:
    with Image.open(path) as opened:
        srgb = to_srgb(opened)
    canvas, upscaled = fit_on_white(srgb, spec.size)
    data, quality = encode(canvas, spec)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes(data)
    return {"role": spec.key, "file": out_path.name, "width": spec.size, "height": spec.size, "format": spec.fmt,
            "bytes": len(data), "sha256": sha256(data), "quality": quality, "upscaled": upscaled}


def process_sku(sku: str, input_dir: Path, rendition_root: Path) -> dict:
    validate_sku(sku)
    folder = input_dir / sku
    item = {"sku": sku, "status": STATUS, "main_source": "", "review_flags": [], "rejected": [], "renditions": []}
    if not folder.is_dir():
        item["status"] = "REJECTED_MISSING_FOLDER"
        return item
    main = find_main(folder)
    if main is None:
        item["status"] = "REJECTED_MISSING_MAIN"
        return item
    main_q = assess(main)
    item["main_source"] = main.name
    item["main_quality"] = main_q
    if main_q["hard_fail"]:
        item["status"] = "REJECTED_QUALITY"
        item["rejected"].append({"file": main.name, "reasons": main_q["hard_fail"]})
        return item
    if main_q["border_white_fraction"] < WHITE_FRACTION_MIN:
        item["review_flags"].append("MAIN_BACKGROUND_NOT_WHITE_REVIEW")
    item["review_flags"] += [f"{main.name}: {f}" for f in main_q["review_flags"]]

    sku_dir = rendition_root / sku
    short_side = min(main_q["width"], main_q["height"])
    for spec, name in ((SPEC_AMAZON, "amazon_main.jpg"), (SPEC_FLIPKART, "flipkart_1.jpg"), (SPEC_MEESHO, "meesho_1.jpg")):
        rend = render(main, spec, sku_dir / name)
        item["renditions"].append(rend)
        if rend["upscaled"]:
            item["review_flags"].append(f"{spec.key}: upscaled from {short_side} px to {spec.size} px")
    item["renditions"].append(render(main, SPEC_THUMB, sku_dir / "webshop_thumb.webp"))
    for index, source in enumerate(find_gallery(folder), start=1):
        q = assess(source)
        if q["hard_fail"]:
            item["rejected"].append({"file": source.name, "reasons": q["hard_fail"]})
            continue
        item["review_flags"] += [f"{source.name}: {f}" for f in q["review_flags"]]
        rend = render(source, SPEC_GALLERY, sku_dir / f"gallery_hi_res_{index:02d}.jpg")
        item["renditions"].append(rend)
        if rend["upscaled"]:
            item["review_flags"].append(f"{source.name}: upscaled to {SPEC_GALLERY.size} px")
    for rend in item["renditions"]:
        rend["planned_key"] = f"{sku}/{rend['file']}"
    item["minio_upload"] = "NOT_RUN_DRY_RUN"
    return item


def build_packet(input_dir: Path, skus: list[str] | None, as_of: date, out_root: Path) -> tuple[Path, dict]:
    names = skus or sorted(p.name for p in input_dir.iterdir() if p.is_dir())
    rendition_root = out_root / RENDITION_DIR_NAME
    items = [process_sku(s, input_dir, rendition_root) for s in names]
    packet = {
        "packet": "image_sync", "as_of": as_of.isoformat(), "status": STATUS, "mode": "dry-run", "live_effect": "none",
        "approved_bucket": BUCKET_APPROVED, "raw_bucket_default": BUCKET_RAW,
        "warnings": [SPEC_WARNING, "Nothing is uploaded to MinIO in this build (minio_upload NOT_RUN_DRY_RUN)."],
        "counts": {s: sum(1 for i in items if i["status"] == s) for s in sorted({i["status"] for i in items})},
        "items": items,
    }
    out_root.mkdir(parents=True, exist_ok=True)
    path = out_root / f"image_sync_{as_of.strftime('%Y%m%d')}.json"
    write_json(path, packet)
    return path, packet


def base_url_ok(base_url: str) -> bool:
    upper = base_url.upper()
    return base_url.startswith("https://") and not any(marker in upper for marker in PLACEHOLDER_MARKERS) \
        and "EXAMPLE" not in upper and "INVALID" not in upper


def erp_website_item(sku: str, webshop_url: str, gallery_urls: list[str]) -> dict:
    return {
        "doctype": "Website Item",
        "item_code": sku,
        "website_image": webshop_url,
        "website_item_images": [{"image": u} for u in gallery_urls],
        "_status": "PENDING_EXECUTION",
        "_schema": "UNVERIFIED: ERPNext Website Item field names not checked against a staging site",
    }


def marketplace_rows(sku: str, amazon_url: str, flipkart_url: str, meesho_url: str, gallery_urls: list[str]) -> dict[str, dict]:
    amazon = {"sku": sku, "main_product_image_locator": amazon_url}
    for n in range(1, 9):
        amazon[f"other_product_image_locator_{n}"] = gallery_urls[n - 1] if n <= len(gallery_urls) else ""
    return {
        "amazon": amazon,
        "flipkart": {"sku": sku, "image_url": flipkart_url},
        "meesho": {"sku": sku, "image_urls": ",".join([meesho_url, *gallery_urls])},
    }


def apply_approved(packet: dict, base_url: str, out_root: Path, as_of: date) -> dict:
    if not base_url_ok(base_url):
        raise ImageSyncError("--base-url must be an https URL without placeholder or example markers")
    tag = as_of.strftime("%Y%m%d")
    rendition_root = out_root / RENDITION_DIR_NAME
    approved, skipped, refused, erp_rows = [], [], [], []
    feeds = {"amazon": [], "flipkart": [], "meesho": []}
    for item in packet.get("items", []):
        sku = item.get("sku", "")
        if item.get("status") != "APPROVED":
            skipped.append({"sku": sku, "reason": f"status is {item.get('status')!r}; only APPROVED is processed"})
            continue
        renditions = item.get("renditions", [])
        by_role = {r.get("role"): r for r in renditions}
        required = [SPEC_AMAZON.key, SPEC_FLIPKART.key, SPEC_MEESHO.key, SPEC_THUMB.key]
        missing = [role for role in required if role not in by_role]
        if missing:
            refused.append({"sku": sku, "reason": "missing renditions", "missing": missing})
            continue
        bad = []
        for rend in renditions:
            path = rendition_root / sku / rend["file"]
            if not path.is_file() or sha256(path.read_bytes()) != rend["sha256"]:
                bad.append(rend["file"])
        if bad:
            refused.append({"sku": sku, "reason": "rendition missing or SHA-256 mismatch", "files": bad})
            continue
        root = f"{base_url.rstrip('/')}/{sku}"
        url = {role: f"{root}/{by_role[role]['file']}" for role in required}
        gallery_urls = [f"{root}/{r['file']}" for r in renditions if r.get("role") == SPEC_GALLERY.key]
        erp_rows.append(erp_website_item(sku, url[SPEC_THUMB.key], gallery_urls))
        rows = marketplace_rows(sku, url[SPEC_AMAZON.key], url[SPEC_FLIPKART.key], url[SPEC_MEESHO.key], gallery_urls)
        for channel, row in rows.items():
            feeds[channel].append(row)
        approved.append(sku)

    feed_dir = out_root / FEEDS_DIR_NAME
    feed_dir.mkdir(parents=True, exist_ok=True)
    written = {}
    for channel, rows in feeds.items():
        path = feed_dir / f"{channel}_images_{tag}.csv"
        fields = list(rows[0].keys()) if rows else ["sku"]
        with path.open("w", encoding="utf-8", newline="") as fh:
            writer = csv.DictWriter(fh, fieldnames=fields)
            writer.writeheader()
            writer.writerows(rows)
        written[channel] = str(path.relative_to(REPO_ROOT)) if path.is_relative_to(REPO_ROOT) else str(path)
    erp_path = out_root / f"erp_website_items_{tag}.json"
    write_json(erp_path, erp_rows)
    summary = {
        "packet": "image_sync_apply", "as_of": as_of.isoformat(), "status": "PENDING_EXECUTION", "mode": "dry-run",
        "live_effect": "none", "approved": approved, "skipped": skipped, "refused": refused,
        "outputs": {"erp_website_items": str(erp_path), "marketplace_feeds": written},
        "warnings": [SPEC_WARNING, "Marketplace image field names (Amazon, Flipkart, Meesho) are UNVERIFIED.",
                     "Nothing is saved to ERPNext or pushed to a marketplace in this build."],
    }
    write_json(out_root / f"image_sync_apply_{tag}.json", summary)
    return summary


def run(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Product image pipeline (dry-run; promoter approval gate).")
    parser.add_argument("--dry-run", action="store_true", help="Validate and render only (the default).")
    parser.add_argument("--live", action="store_true", help="Refused: MinIO, ERPNext and marketplace writes are not built.")
    parser.add_argument("--input-dir", type=Path, default=DEFAULT_INPUT)
    parser.add_argument("--sku", action="append", default=None, help="Limit to one SKU (repeatable).")
    parser.add_argument("--as-of", default=None, help="YYYY-MM-DD; default today (IST).")
    parser.add_argument("--out-root", type=Path, default=STAGING_ROOT)
    parser.add_argument("--apply-approved", action="store_true", help="Build payloads for APPROVED items in --packet.")
    parser.add_argument("--packet", type=Path, default=None)
    parser.add_argument("--base-url", default=None, help="Public https base for approved renditions.")
    args = parser.parse_args(argv)

    if args.live:
        print(json.dumps({"status": "REFUSED", "reason": LIVE_REFUSAL}, indent=2))
        return EXIT_REFUSED
    as_of = date.fromisoformat(args.as_of) if args.as_of else now_ist().date()
    try:
        if args.apply_approved:
            if not args.packet or not args.base_url:
                print(json.dumps({"status": "REJECTED", "reason": "--apply-approved needs --packet and --base-url"}, indent=2))
                return 2
            packet = json.loads(args.packet.read_text(encoding="utf-8"))
            summary = apply_approved(packet, args.base_url, args.out_root, as_of)
            print(json.dumps({"status": summary["status"], "approved": summary["approved"],
                              "skipped": len(summary["skipped"]), "refused": len(summary["refused"])}, indent=2))
            return 0
        path, packet = build_packet(args.input_dir, args.sku, as_of, args.out_root)
    except (MediaError, ImageSyncError, OSError, ValueError) as exc:
        print(json.dumps({"status": "REJECTED", "reason": f"{type(exc).__name__}: {exc}"}, indent=2))
        return 2
    print(json.dumps({"status": STATUS, "packet": str(path), "counts": packet["counts"],
                      "skus": len(packet["items"])}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(run())
