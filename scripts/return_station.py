"""Return unboxing evidence and weight-dispute station (build spec §4).

Input: a scanned return AWB and a local unboxing capture (MP4 or JPG/JPEG).
Steps:
1. validate the AWB, the file type, the size and the file name;
2. upload the evidence to MinIO bucket opalcom-media under returns/<AWB>/<file> (boto3);
3. stage a PENDING ERPNext Return Inspection Log and a PENDING claim draft (Amazon Safe-T, Flipkart SPF,
   Meesho Claims, or a courier weight dispute), each with the evidence reference attached.

Dry-run: no upload and no ERP write. The evidence reference is a mock: URL, and the claim draft is labelled
mock: true.

Evidence is not public by default. A public link is returned only when RETURN_EVIDENCE_PUBLIC_BASE_URL is set
to a real base URL in .env. Otherwise the reference is the internal s3:// key.
UNVERIFIED: the ERPNext doctype and field names for Return Inspection Log are not checked against the live ERP.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from pathlib import Path

from approval_store import ApprovalError, require_live, stage_pending
from common import DEFAULT_STAGING_DIR, REPO_ROOT, load_env, now_ist
from media_pipeline import BUCKET, MediaError, minio_client, ensure_bucket

AWB_RE = re.compile(r"^[A-Za-z0-9]{6,30}$")
SAFE_CHARS = re.compile(r"[^A-Za-z0-9._-]+")
LIMITS = {".mp4": 200 * 1024 * 1024, ".jpg": 10 * 1024 * 1024, ".jpeg": 10 * 1024 * 1024}
CLAIM_TYPES = {"amazon": "Amazon Safe-T", "flipkart": "Flipkart SPF", "meesho": "Meesho Claims", "courier": "Courier weight dispute"}
EXIT_REFUSED = 3


class ReturnError(RuntimeError):
    pass


def validate(awb: str, media: Path, channel: str) -> dict:
    if not AWB_RE.match(awb or ""):
        raise ReturnError("AWB must be 6 to 30 letters or digits")
    if channel not in CLAIM_TYPES:
        raise ReturnError(f"channel must be one of {sorted(CLAIM_TYPES)}")
    ext = media.suffix.lower()
    if ext not in LIMITS:
        raise ReturnError("evidence must be an MP4, JPG or JPEG file")
    if not media.is_file():
        raise ReturnError(f"evidence file not found: {media.name}")
    size = media.stat().st_size
    if size == 0 or size > LIMITS[ext]:
        raise ReturnError(f"evidence size {size} bytes is outside the allowed range for {ext}")
    base = SAFE_CHARS.sub("_", media.name).strip("._")
    if not base:
        raise ReturnError("evidence file name has no usable characters")
    return {"awb": awb, "file_name": base, "size_bytes": size, "sha256": hashlib.sha256(media.read_bytes()).hexdigest(),
            "content_type": "video/mp4" if ext == ".mp4" else "image/jpeg"}


def evidence_reference(key: str, env: dict, dry_run: bool) -> dict:
    if dry_run:
        return {"reference": f"mock://{BUCKET}/{key}", "public": False, "mock": True}
    base = (env.get("RETURN_EVIDENCE_PUBLIC_BASE_URL") or "").strip()
    if base and not base.upper().startswith(("CHANGE_ME", "YOUR_")) and base.startswith("https://"):
        return {"reference": f"{base.rstrip('/')}/{key}", "public": True, "mock": False}
    return {"reference": f"s3://{BUCKET}/{key}", "public": False, "mock": False}


def run_station(awb: str, media: Path, channel: str, *, dry_run: bool, env: dict, staging_dir: Path, client=None) -> dict:
    meta = validate(awb, media, channel)
    key = f"returns/{awb}/{meta['file_name']}"
    if not dry_run:
        client = client or minio_client(env)
        ensure_bucket(client)
        with media.open("rb") as fh:
            client.put_object(Bucket=BUCKET, Key=key, Body=fh, ContentType=meta["content_type"])
    evidence = evidence_reference(key, env, dry_run)
    stamp = now_ist().strftime("%Y%m%d")
    inspection = {
        "doctype": "Return Inspection Log", "awb": awb, "evidence_key": key, "evidence": evidence,
        "sha256": meta["sha256"], "size_bytes": meta["size_bytes"], "captured_at": stamp, "field_names_verified": False,
    }
    claim = {
        "claim_type": CLAIM_TYPES[channel], "awb": awb, "evidence_attached": evidence["reference"],
        "file_by": "at least 12 hours before the 48h to 72h marketplace deadline", "mock": dry_run,
        "status": "DRAFT_NOT_SUBMITTED",
    }
    p1 = stage_pending(staging_dir, f"return_inspection_{awb}.json", "return_inspection_log", inspection)
    p2 = stage_pending(staging_dir, f"claim_draft_{channel}_{awb}.json", "return_claim_draft", claim)
    return {"awb": awb, "channel": channel, "evidence": evidence, "uploaded": not dry_run,
            "staged": [str(p1), str(p2)], "sha256": meta["sha256"]}


def run(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="Upload return evidence and stage inspection and claim drafts (PENDING).")
    parser.add_argument("--awb", required=True)
    parser.add_argument("--media", type=Path, required=True)
    parser.add_argument("--channel", choices=sorted(CLAIM_TYPES), required=True)
    parser.add_argument("--staging-dir", type=Path, default=DEFAULT_STAGING_DIR)
    parser.add_argument("--live", action="store_true", help="Upload to MinIO. Needs OPALCOM_LIVE_ENABLED=1.")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    load_env(REPO_ROOT / ".env")
    try:
        dry_run = not args.live
        if args.live and args.dry_run:
            raise ReturnError("choose one: --dry-run or --live")
        if args.live:
            require_live(True)
        env = dict(os.environ)
        result = run_station(args.awb, args.media, args.channel, dry_run=dry_run, env=env, staging_dir=args.staging_dir)
    except (ReturnError, MediaError, ApprovalError, OSError, ValueError) as exc:
        print(json.dumps({"status": "REFUSED", "reason": str(exc)}, indent=2))
        return EXIT_REFUSED
    result.update({"status": "PENDING", "dry_run": dry_run})
    print(json.dumps(result, indent=2, ensure_ascii=False, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(run(sys.argv[1:]))
