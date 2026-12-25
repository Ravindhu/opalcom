"""AI Studio photo pre-processor (dry-run). Takes raw product photos from raw_studio_uploads/<SKU>/, isolates the product
from its background, places it centred on pure #FFFFFF, checks exposure and contrast, and writes a clean main.jpg plus a
listing brief (listing_brief_<SKU>.json) with one prompt per gallery slot. Output goes to staging, ready for
image_sync_pipeline.py.

Dry-run only. No generative image tool is called, and nothing is uploaded. Every output is PENDING under D8. The brief
prompts use only facts the promoter supplies; none are invented. --live exits 3 (CLAUDE.md §2A, D8).
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path

from PIL import Image, ImageChops, ImageStat

sys.path.insert(0, str(Path(__file__).resolve().parent))
from common import DEFAULT_STAGING_DIR, REPO_ROOT, now_ist  # noqa: E402
from image_sync_pipeline import border_white_fraction  # noqa: E402
from media_pipeline import MediaError, Spec, encode, fit_on_white, to_srgb, validate_sku  # noqa: E402
from gst_filing_prep import write_json  # noqa: E402

EXIT_REFUSED = 3
STATUS = "PENDING"
LIVE_REFUSAL = "live upload is not built: studio outputs stay in staging and feed image_sync_pipeline.py (CLAUDE.md §2A, D8)."
EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp"}
MIN_LONG_SIDE = 1000
SUBJECT_THRESHOLD = 40        # per-pixel difference from the background colour that counts as product
GALLERY_SLOTS = 4
DEFAULT_INPUT = REPO_ROOT / "scripts" / "tests" / "fixtures" / "growth_ops" / "studio" / "raw_studio_uploads"
STAGING_ROOT = DEFAULT_STAGING_DIR


class StudioError(RuntimeError):
    pass


def border_points(rgb: Image.Image) -> list[tuple[int, int, int]]:
    w, h = rgb.size
    px = rgb.load()
    step = max(1, (2 * (w + h)) // 2000)
    pts = [px[x, 0] for x in range(0, w, step)] + [px[x, h - 1] for x in range(0, w, step)]
    pts += [px[0, y] for y in range(0, h, step)] + [px[w - 1, y] for y in range(0, h, step)]
    return pts


def background_colour(points: list[tuple[int, int, int]]) -> tuple[int, int, int]:
    return tuple(sorted(p[i] for p in points)[len(points) // 2] for i in range(3))


def subject_mask(rgb: Image.Image, background: tuple[int, int, int]) -> Image.Image:
    diff = ImageChops.difference(rgb, Image.new("RGB", rgb.size, background)).convert("L")
    return diff.point(lambda v: 255 if v > SUBJECT_THRESHOLD else 0)


def brief(sku: str, facts: list[str]) -> dict:
    fact_text = "; ".join(facts) if facts else "none supplied yet"
    slots = []
    for n in range(1, GALLERY_SLOTS + 1):
        kind = "INFOGRAPHIC" if n % 2 else "LIFESTYLE"
        if kind == "INFOGRAPHIC":
            prompt = ("Clean white background, product centred, up to three callouts that show only the supplied facts. "
                      f"Supplied facts: {fact_text}.")
        else:
            prompt = ("Product in a neutral, uncluttered setting with natural light. No faces, no claims, "
                      f"no text beyond the supplied facts. Supplied facts: {fact_text}.")
        slots.append({"slot": f"gallery_{n}", "type": kind, "prompt": prompt, "status": STATUS})
    return {"sku": sku, "status": STATUS, "note": "Template prompts. The promoter reviews them before any image tool is used.",
            "supplied_facts": facts, "slots": slots}


def process_sku(sku: str, folder: Path, out_dir: Path, facts: list[str]) -> dict:
    validate_sku(sku)
    item = {"sku": sku, "status": STATUS, "review_flags": [], "rejected": None, "main": None}
    files = sorted(p for p in folder.iterdir() if p.is_file() and p.suffix.lower() in EXTENSIONS) if folder.is_dir() else []
    if not files:
        item["status"], item["rejected"] = "REJECTED_NO_IMAGE", "no raw image in the SKU folder"
        return item
    if len(files) > 1:
        item["review_flags"].append(f"EXTRA_RAW_FILES_IGNORED:{len(files) - 1}")
    try:
        with Image.open(files[0]) as opened:
            opened.load()
            rgb = to_srgb(opened)
    except (OSError, MediaError, ValueError) as exc:
        item["status"], item["rejected"] = "REJECTED_QUALITY", f"unreadable image: {type(exc).__name__}"
        return item
    if max(rgb.size) < MIN_LONG_SIDE:
        item["status"], item["rejected"] = "REJECTED_QUALITY", f"longest side below {MIN_LONG_SIDE} px"
        return item
    background = background_colour(border_points(rgb))
    mask = subject_mask(rgb, background)
    box = mask.getbbox()
    if box is None:
        item["status"], item["rejected"] = "REJECTED_NO_SUBJECT", "no product found against the background"
        return item
    isolated = Image.composite(rgb, Image.new("RGB", rgb.size, (255, 255, 255)), mask)
    pad = int(0.05 * max(box[2] - box[0], box[3] - box[1]))
    crop_box = (max(0, box[0] - pad), max(0, box[1] - pad), min(rgb.size[0], box[2] + pad), min(rgb.size[1], box[3] + pad))
    crop = isolated.crop(crop_box)
    side = min(2000, max(MIN_LONG_SIDE, round(max(crop.size) * 1.1)))
    canvas, upscaled = fit_on_white(crop, side)
    if upscaled:
        item["review_flags"].append(f"UPSCALED_TO_{side}_PX")
    subject_lum = ImageStat.Stat(isolated.convert("L"), mask=mask).mean[0]
    if subject_lum < 60:
        item["review_flags"].append("UNDER_EXPOSED_REVIEW")
    elif subject_lum > 225:
        item["review_flags"].append("OVER_EXPOSED_REVIEW")
    if ImageStat.Stat(canvas.convert("L")).stddev[0] < 25:
        item["review_flags"].append("LOW_CONTRAST_REVIEW")
    if border_white_fraction(canvas) < 0.98:
        item["review_flags"].append("BACKGROUND_NOT_WHITE_REVIEW")
    data, quality = encode(canvas, Spec("studio_main", side, "JPEG", 5 * 1024 * 1024))
    sku_out = out_dir / sku
    sku_out.mkdir(parents=True, exist_ok=True)
    (sku_out / "main.jpg").write_bytes(data)
    item["main"] = {"file": "main.jpg", "width": side, "height": side, "bytes": len(data), "quality": quality,
                    "source": files[0].name, "subject_mean_luminance": round(subject_lum, 1)}
    write_json(sku_out / f"listing_brief_{sku}.json", brief(sku, facts))
    return item


def run(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="AI Studio photo pre-processor (dry-run).")
    parser.add_argument("--dry-run", action="store_true", help="Process into staging and write PENDING outputs (the default).")
    parser.add_argument("--live", action="store_true", help="Refused: nothing is uploaded from this script.")
    parser.add_argument("--input-dir", type=Path, default=DEFAULT_INPUT)
    parser.add_argument("--sku", action="append", default=None)
    parser.add_argument("--facts", type=Path, default=None, help="Optional JSON map of SKU to supplied facts.")
    parser.add_argument("--as-of", default=None)
    parser.add_argument("--out-root", type=Path, default=STAGING_ROOT)
    args = parser.parse_args(argv)
    if args.live:
        print(json.dumps({"status": "REFUSED", "reason": LIVE_REFUSAL}, indent=2))
        return EXIT_REFUSED
    as_of = date.fromisoformat(args.as_of) if args.as_of else now_ist().date()
    facts_map = json.loads(args.facts.read_text(encoding="utf-8")) if args.facts else {}
    names = args.sku or sorted(p.name for p in args.input_dir.iterdir() if p.is_dir())
    out_dir = args.out_root / "studio_prep"
    items = [process_sku(s, args.input_dir / s, out_dir, facts_map.get(s, [])) for s in names]
    packet = {"packet": "studio_prep", "as_of": as_of.isoformat(), "status": STATUS, "mode": "dry-run", "live_effect": "none",
              "output_folder": str(out_dir), "next_step": "image_sync_pipeline.py --input-dir <output_folder>",
              "warnings": ["Nothing is uploaded. Listing prompts are templates for promoter review (D8)."],
              "counts": {s: sum(1 for i in items if i["status"] == s) for s in sorted({i["status"] for i in items})},
              "items": items}
    args.out_root.mkdir(parents=True, exist_ok=True)
    path = args.out_root / f"studio_prep_{as_of:%Y%m%d}.json"
    write_json(path, packet)
    print(json.dumps({"status": STATUS, "packet": str(path), "counts": packet["counts"]}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(run())
