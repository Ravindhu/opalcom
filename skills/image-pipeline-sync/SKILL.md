---
name: image-pipeline-sync
description: Use when new or changed product photos need marketplace and webshop renditions. Validates raw SKU images, renders 1600 px marketplace, 1200 px gallery and 800 px WebP thumbnails, stages a PENDING packet for promoter review, and only after APPROVED builds ERPNext Website Item and marketplace image payloads. Dry-run only.
---

# Image Pipeline Sync (MinIO to ERPNext and marketplace feeds)

## Purpose

Turn raw SKU photos into marketplace-ready renditions, get the promoter's approval on the packet, and then prepare the
image URLs that ERPNext and the marketplaces would receive. Nothing is uploaded to MinIO, saved to ERPNext or pushed to a
marketplace in this build. Every output is a staging file (D8). The promoter approves by changing a SKU's status to
`APPROVED` in the packet file.

## Source folder convention

Raw images are read from one folder per SKU:

```
<input-dir>/<SKU>/main.jpg             required (main.jpeg, main.png, main.webp also accepted)
<input-dir>/<SKU>/gallery_1.jpg        optional, up to 8, read in numeric order (gallery_2 before gallery_10)
```

- SKU names may contain only letters, digits, `.`, `_` and `-`. Anything else is refused.
- The planned MinIO source bucket is `opalcom-raw-images` as `<SKU>/main.jpg` and `<SKU>/gallery_N.jpg`. Live MinIO
  reads are not built. The dry-run reads a local folder, by default `scripts/tests/fixtures/image_sync/raw`. Pass
  `--input-dir` for real input (a git-ignored folder such as `data/media_raw/`).
- The planned approved bucket is `opalcom-approved-media`, keyed `<SKU>/<rendition file>`. Upload is not built. The packet
  records each rendition's planned key as `minio_upload: NOT_RUN_DRY_RUN`.

## Quality gates

- **Hard fail** (SKU rejected, no renditions): the main image's longest side is below 1000 px, the file cannot be read,
  or the main image is missing (`REJECTED_MISSING_MAIN`). A gallery image that fails the size check is dropped with its
  reason, and the SKU still goes forward.
- **Soft flag** (SKU stays PENDING, the flag is shown to the promoter): the image is not RGB (converted to sRGB), or the
  main image's border is not near-white. Near-white means at least 95% of sampled border pixels have every channel at 250 or
  higher. A grey backdrop, for example, gets `MAIN_BACKGROUND_NOT_WHITE_REVIEW`.
- Renditions are padded on pure `#FFFFFF`, so the marketplace background is white even when the source is not.

## Renditions (owner request, 2026-12-25)

| Role | File | Size | Format | Limit |
|---|---|---|---|---|
| Marketplace main | `main_marketplace.jpg` | 1600 x 1600 | JPEG, sRGB | under 2 MB |
| Gallery | `gallery_hi_res_NN.jpg` | 1200 x 1200 | JPEG, sRGB | none |
| Webshop thumbnail | `webshop_thumb.webp` | 800 x 800 | WebP | none |

**Open decision (must be made before any live feed):** these sizes are the owner's request and are NOT verified against
marketplace documentation. They differ from the confirmed specs in `scripts/media_pipeline.py`: Amazon 2000 px, Flipkart
1500 px (confirmed 2026-12-18), Meesho 1080 px. The 1600 px main image is above the confirmed Flipkart size. The owner
chooses one spec set, and the other pipeline is updated to match. Until then, treat the renditions here as draft.

## Workflow (D8 approval gate)

1. **Build (dry-run, default):**
   `python3 scripts/image_sync_pipeline.py --dry-run --input-dir <folder> [--sku SKU ...] [--as-of YYYY-MM-DD]`
   Writes renditions to `data/staging_approvals/image_sync_renditions/<SKU>/` and the packet
   `data/staging_approvals/image_sync_<YYYYMMDD>.json`. Every SKU starts `PENDING`.
2. **Review:** the promoter opens the packet, checks each SKU's `review_flags` and `rejected` lists, and looks at the
   renditions. To approve a SKU, the promoter changes its `status` to `APPROVED`. Nothing else changes approval state.
3. **Apply (after approval only):**
   `python3 scripts/image_sync_pipeline.py --apply-approved --packet <packet.json> --base-url https://<public host>/opalcom-approved-media`
   - Only items with `status: APPROVED` are processed. Every other item is listed as skipped with its status.
   - Each rendition's SHA-256 is checked against the packet. A mismatch refuses that SKU.
   - The base URL must be `https://`. A placeholder (`CHANGE_ME`, `TODO`, `[REPLACE`) or example host refuses the step (exit 2).
   - Output, all PENDING_EXECUTION and not sent:
     - `data/staging_approvals/erp_website_items_<YYYYMMDD>.json`: ERPNext Website Item payloads (`website_image` and
       `website_item_images`).
     - `data/staging_approvals/marketplace_feeds/amazon_images_<YYYYMMDD>.csv`: `main_product_image_locator` and
       `other_product_image_locator_1` to `_8`.
     - `data/staging_approvals/marketplace_feeds/flipkart_images_<YYYYMMDD>.csv`: `image_url`.
     - `data/staging_approvals/marketplace_feeds/meesho_images_<YYYYMMDD>.csv`: `image_urls`, comma-separated.
     - `data/staging_approvals/image_sync_apply_<YYYYMMDD>.json`: the summary with `approved`, `skipped` and `refused`.
4. **Live push:** `--live` exits 3 in every mode. ERPNext, MinIO and marketplace writes are not built, and they need a
   separate owner decision (CLAUDE.md §2A, AGENTS §12).

## Unverified items (CA or owner sign-off before reliance)

- Renditions sizes and formats above, and their conflict with the confirmed specs in `media_pipeline.py`.
- Amazon field names (`main_product_image_locator`, `other_product_image_locator_1` to `_8`), Flipkart `image_url`, and
  the Meesho `image_urls` separator. None is checked against current marketplace feed templates.
- ERPNext Website Item fields (`website_image`, `website_item_images`). The payload is marked `UNVERIFIED` and is not
  checked against a staging site.
- Whether the public base URL serves the approved bucket. The URL is only as good as the hosting that sits in front of it.

## Do not

- Do not change an item's status to `APPROVED` in code. Only the promoter does that.
- Do not pass `--live`, or write a placeholder into `--base-url`.
- Do not upload to MinIO or call the ERPNext or marketplace APIs from this skill.
- Do not commit anything from `data/media_raw/` or `data/staging_approvals/`.
- Do not use real SKU photos or identifiers in fixtures. The fixtures are synthetic images with no metadata.
