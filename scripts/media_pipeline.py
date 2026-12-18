"""Generate marketplace-ready product images from raw masters and upload them to MinIO (PRD media module).

Input:  data/media_raw/<SKU>/*.jpg|jpeg|png|webp   (sorted by file name; the first file is the hero image)
Output (per SKU):
  <SKU>_amazon_main.jpg       2000x2000 sRGB JPEG, #FFFFFF padding, < 5 MB
  amazon_gallery_NN.jpg       2000x2000 sRGB JPEG, #FFFFFF padding, one per extra raw image (max 8)
  <SKU>_flipkart_1.jpg        1500x1500 sRGB JPEG, #FFFFFF padding, < 5 MB   (confirmed 2026-12-18)
  <SKU>_meesho_1.jpg          1080x1080 sRGB JPEG, < 1 MB
  <SKU>_web_1.webp            1200x1200 WebP, < 250 KB   (confirmed 2026-12-18)

Upload: MinIO bucket opalcom-media, keys skus/<SKU>/<file>. Credentials come from .env
(MINIO_ENDPOINT, MINIO_ROOT_USER, MINIO_ROOT_PASSWORD). Placeholders are refused.

--dry-run writes the derivatives and a manifest to data/staging_approvals/media_preview/<SKU>/ and uploads nothing.
Without --dry-run, the script uploads. This is media storage only: no marketplace listing is changed.
"""
from __future__ import annotations

import argparse
import io
import json
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path

from PIL import Image, ImageCms

from common import DEFAULT_STAGING_DIR, REPO_ROOT, load_env, now_ist
from send_digest import is_placeholder

RAW_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp"}
SKU_PATTERN = re.compile(r"^[A-Za-z0-9._-]+$")
BUCKET = "opalcom-media"
WHITE = (255, 255, 255)
MAX_GALLERY = 8
DEFAULT_RAW_DIR = REPO_ROOT / "data" / "media_raw"
DEFAULT_PREVIEW_DIR = DEFAULT_STAGING_DIR / "media_preview"


class MediaError(RuntimeError):
    pass


@dataclass(frozen=True)
class Spec:
    key: str
    size: int
    fmt: str  # "JPEG" or "WEBP"
    max_bytes: int | None


SPEC_AMAZON = Spec("amazon_main", 2000, "JPEG", 5 * 1024 * 1024)
SPEC_FLIPKART = Spec("flipkart_1", 1500, "JPEG", 5 * 1024 * 1024)  # confirmed 2026-12-18: 1500px, under 5 MB
SPEC_MEESHO = Spec("meesho_1", 1080, "JPEG", 1024 * 1024)
SPEC_WEB = Spec("web_1", 1200, "WEBP", 250 * 1024)


def validate_sku(sku: str) -> str:
    if not SKU_PATTERN.fullmatch(sku):
        raise MediaError(f"SKU {sku!r} may only contain letters, digits, '.', '_' and '-'")
    return sku


def list_raw(raw_dir: Path, sku: str) -> list[Path]:
    folder = raw_dir / validate_sku(sku)
    if not folder.is_dir():
        raise MediaError(f"no raw folder for SKU {sku}: {folder}")
    files = sorted(p for p in folder.iterdir() if p.is_file() and p.suffix.lower() in RAW_EXTENSIONS)
    if not files:
        raise MediaError(f"no raw images (jpg, jpeg, png, webp) in {folder}")
    return files


def to_srgb(img: Image.Image) -> Image.Image:
    """Return an RGB image in sRGB. Embedded ICC profiles are converted; untagged images are taken as sRGB."""
    icc = img.info.get("icc_profile")
    if icc:
        try:
            src = ImageCms.ImageCmsProfile(io.BytesIO(icc))
            dst = ImageCms.createProfile("sRGB")
            return ImageCms.profileToProfile(img, src, dst, outputMode="RGB")
        except ImageCms.PyCMSError as exc:
            raise MediaError(f"could not convert embedded colour profile to sRGB: {type(exc).__name__}") from None
    return img.convert("RGB")


def fit_on_white(img: Image.Image, size: int) -> tuple[Image.Image, bool]:
    """Scale the image to fit a size x size square and centre it on pure white. Returns (canvas, upscaled)."""
    w, h = img.size
    ratio = min(size / w, size / h)
    new_w, new_h = max(1, round(w * ratio)), max(1, round(h * ratio))
    scaled = img.resize((new_w, new_h), Image.Resampling.LANCZOS)
    canvas = Image.new("RGB", (size, size), WHITE)
    canvas.paste(scaled, ((size - new_w) // 2, (size - new_h) // 2))
    return canvas, ratio > 1


def encode(img: Image.Image, spec: Spec) -> tuple[bytes, int | None]:
    """Encode, lowering quality until the file fits max_bytes. Returns (bytes, quality)."""
    qualities = [95, 90, 85, 80, 75, 70, 65, 60] if spec.fmt == "JPEG" else [90, 80, 70, 60, 50, 40]
    last = b""
    for q in qualities:
        buf = io.BytesIO()
        kwargs = {"quality": q, "optimize": True} if spec.fmt == "JPEG" else {"quality": q, "method": 6}
        if spec.fmt == "JPEG":
            kwargs["icc_profile"] = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes()
        img.save(buf, format=spec.fmt, **kwargs)
        last = buf.getvalue()
        if spec.max_bytes is None or len(last) <= spec.max_bytes:
            return last, q
    raise MediaError(f"{spec.key} cannot be made under {spec.max_bytes} bytes even at the lowest quality")


def build_outputs(sku: str, raw_files: list[Path]) -> list[dict]:
    """Return one dict per output file: name, bytes, width, height, format, quality, upscaled, source."""
    outputs: list[dict] = []

    def add(name: str, spec: Spec, source: Path) -> None:
        with Image.open(source) as opened:
            srgb = to_srgb(opened)
        canvas, upscaled = fit_on_white(srgb, spec.size)
        data, quality = encode(canvas, spec)
        outputs.append({
            "file": name, "bytes": data, "width": spec.size, "height": spec.size,
            "format": spec.fmt, "quality": quality, "upscaled": upscaled, "source": source.name,
        })

    add(f"{sku}_amazon_main.jpg", SPEC_AMAZON, raw_files[0])
    for index, source in enumerate(raw_files[1:MAX_GALLERY + 1], start=1):
        add(f"amazon_gallery_{index:02d}.jpg", SPEC_AMAZON, source)
    add(f"{sku}_flipkart_1.jpg", SPEC_FLIPKART, raw_files[0])
    add(f"{sku}_meesho_1.jpg", SPEC_MEESHO, raw_files[0])
    add(f"{sku}_web_1.webp", SPEC_WEB, raw_files[0])
    return outputs


def manifest_entry(out: dict) -> dict:
    return {k: v for k, v in out.items() if k != "bytes"} | {"bytes_size": len(out["bytes"])}


def write_preview(sku: str, outputs: list[dict], preview_dir: Path) -> dict:
    folder = preview_dir / validate_sku(sku)
    folder.mkdir(parents=True, exist_ok=True)
    for out in outputs:
        (folder / out["file"]).write_bytes(out["bytes"])
    manifest = {
        "sku": sku, "status": "PREVIEW_ONLY", "generated_at": now_ist().isoformat(),
        "files": [manifest_entry(o) for o in outputs],
    }
    (folder / "manifest.json").write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")
    return {"sku": sku, "written_to": str(folder), "file_count": len(outputs)}


def minio_client(env: dict):
    """Build the S3 client for MinIO. Imported lazily so dry-runs do not need boto3."""
    endpoint = env.get("MINIO_ENDPOINT", "")
    user = env.get("MINIO_ROOT_USER", "")
    password = env.get("MINIO_ROOT_PASSWORD", "")
    if not endpoint or is_placeholder(endpoint) or is_placeholder(user) or is_placeholder(password):
        raise MediaError("MinIO settings are blank or placeholders; set MINIO_ENDPOINT, MINIO_ROOT_USER, MINIO_ROOT_PASSWORD in .env")
    import boto3  # noqa: PLC0415

    return boto3.client(
        "s3", endpoint_url=endpoint, aws_access_key_id=user, aws_secret_access_key=password,
        region_name="us-east-1",
    )


def ensure_bucket(client) -> None:
    from botocore.exceptions import ClientError  # noqa: PLC0415

    try:
        client.head_bucket(Bucket=BUCKET)
    except ClientError:
        client.create_bucket(Bucket=BUCKET)


def upload(sku: str, outputs: list[dict], client) -> list[str]:
    ensure_bucket(client)
    keys = []
    for out in outputs:
        key = f"skus/{validate_sku(sku)}/{out['file']}"
        client.put_object(
            Bucket=BUCKET, Key=key, Body=out["bytes"],
            ContentType="image/webp" if out["format"] == "WEBP" else "image/jpeg",
        )
        keys.append(key)
    return keys


def discover_skus(raw_dir: Path) -> list[str]:
    if not raw_dir.is_dir():
        return []
    return sorted(p.name for p in raw_dir.iterdir() if p.is_dir() and SKU_PATTERN.fullmatch(p.name))


def process(
    skus: list[str], *, raw_dir: Path, preview_dir: Path, dry_run: bool, client_factory=minio_client, env: dict | None = None
) -> dict:
    results = []
    for sku in skus:
        raw = list_raw(raw_dir, sku)
        outputs = build_outputs(sku, raw)
        entry = {"sku": sku, "files": [manifest_entry(o) for o in outputs]}
        if dry_run:
            entry["preview"] = write_preview(sku, outputs, preview_dir)
        else:
            client = client_factory(env if env is not None else {})
            entry["uploaded_keys"] = upload(sku, outputs, client)
        results.append(entry)
    return {
        "mode": "dry-run" if dry_run else "live-upload",
        "bucket": BUCKET,
        "skus": results,
    }


def run(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Make marketplace images from raw masters and upload to MinIO.")
    parser.add_argument("--sku", action="append", help="SKU to process (repeatable). Default: every folder in the raw dir.")
    parser.add_argument("--raw-dir", type=Path, default=DEFAULT_RAW_DIR)
    parser.add_argument("--preview-dir", type=Path, default=DEFAULT_PREVIEW_DIR)
    parser.add_argument("--dry-run", action="store_true", help="Write previews locally; upload nothing.")
    args = parser.parse_args(argv)
    load_env(REPO_ROOT / ".env")
    try:
        skus = [validate_sku(s) for s in args.sku] if args.sku else discover_skus(args.raw_dir)
        if not skus:
            raise MediaError(f"no SKU folders found in {args.raw_dir}")
        result = process(
            skus, raw_dir=args.raw_dir, preview_dir=args.preview_dir, dry_run=args.dry_run, env=dict(os.environ),
        )
    except (MediaError, OSError) as exc:
        print(json.dumps({"status": "REJECTED", "reason": str(exc)}, indent=2))
        return 2
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(run(sys.argv[1:]))
