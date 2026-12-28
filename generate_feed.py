"""
Automated Google Merchant Center Product Reviews XML (v2.4) Generator.

Fetches published reviews from the Judge.me REST API (or a local CSV export),
filters out ineligible/affiliated/duplicate reviews, maps Nuataaq product GTINs,
validates against Google's official product_reviews_2.4.xsd, and writes the
output XML for GitHub Pages + Google Merchant Center Scheduled Fetch.

Environment variables (store in GitHub Actions Secrets):
  JUDGEME_API_TOKEN  - Judge.me Private API token (required for --api mode)
  SHOPIFY_DOMAIN     - Default: nuataaq.myshopify.com
  EXCLUDED_EMAILS    - Comma/newline-separated emails to exclude (kept in secrets, not git)
"""

import argparse
import csv
import hashlib
import json
import os
import re
import sys
import urllib.parse
import urllib.request
from collections import Counter
from datetime import datetime, timezone
from lxml import etree

XSI_NS = "http://www.w3.org/2001/XMLSchema-instance"
VC_NS = "http://www.w3.org/2007/XMLSchema-versioning"
SCHEMA_URL = "http://www.google.com/shopping/reviews/schema/product/2.4/product_reviews.xsd"
JUDGEME_API_URL = "https://api.judge.me/api/v1/reviews"

# Nuataaq Shopify / Google Merchant Center product catalog
PRODUCTS = {
    "carabiner-bottle-34-oz-dw": {
        "external_id": "7971114746105",
        "name": "Carabiner Bottle - 34 oz Vacuum Insulated Recycled Stainless Steel",
        "url": "https://www.nuataaq.com/products/carabiner-bottle-34-oz-dw",
        "brand": "Nuataaq",
        "gtins": ["850073629024", "850073629000", "850073629031", "850073629017"],
        "mpns": ["2396944", "3057312", "8667949", "4325596"],
        "skus": ["2396944", "3057312", "8667949", "4325596"],
    },
    "24-oz-carabiner-water-bottle": {
        "external_id": "10071071228153",
        "name": "Carabiner Bottle - 24 oz Vacuum Insulated Recycled Stainless Steel",
        "url": "https://www.nuataaq.com/products/24-oz-carabiner-water-bottle",
        "brand": "Nuataaq",
        "gtins": ["850073629055", "850073629062", "850073629079", "850073629086"],
        "mpns": ["8955265", "7945039", "7244618", "1435862"],
        "skus": ["8955265", "7945039", "7244618", "1435862"],
    },
    "34-oz-titanium-carabiner-bottle": {
        "external_id": "10071075979513",
        "name": "Carabiner Bottle Titanium - 34 oz Ultralight Single Wall",
        "url": "https://www.nuataaq.com/products/34-oz-titanium-carabiner-bottle",
        "brand": "Nuataaq",
        "gtins": ["850073629093"],
        "mpns": ["3708962"],
        "skus": ["3708962"],
    },
}

EXTERNAL_ID_TO_HANDLE = {meta["external_id"]: handle for handle, meta in PRODUCTS.items()}

COUNTRY_MAP = {
    "united states": "US",
    "united kingdom": "GB",
    "canada": "CA",
    "mexico": "MX",
    "australia": "AU",
    "germany": "DE",
    "france": "FR",
    "japan": "JP",
}

EXCLUDED_SOURCES = {"amazon", "import", "csv-import", "aliexpress", "etsy"}
JUDGEME_NATIVE_ELIGIBLE_SOURCES = {
    "web",
    "new-rre-flow",
    "shop-app",
    "email",
    "qr-code",
    "klaviyo",
}
EXCLUDED_DOMAINS = {"nuataaq.com"}
ANONYMOUS_IMPORT_EMAILS = {"support+anonymous@judge.me"}
# Review IDs explicitly disapproved by Google Merchant Center (keeps future feeds at 0 issues).
# Both metaobject_handle and REST API fallback ID (jm-{id}) are listed because Judge.me's
# REST API omits metaobject_handle.
DEFAULT_EXCLUDED_REVIEW_IDS = {
    "review-4624dabd-20a2-41a0-9002-b5c639a1ee3b",
    "jm-869359841",
}


def load_excluded_emails() -> set[str]:
    raw = os.environ.get("EXCLUDED_EMAILS", "")
    emails = set()
    for token in raw.replace("\n", ",").replace(";", ",").split(","):
        cleaned = token.strip().lower()
        if cleaned:
            emails.add(cleaned)
    return emails


def load_excluded_review_ids() -> set[str]:
    ids = set(DEFAULT_EXCLUDED_REVIEW_IDS)
    raw = os.environ.get("EXCLUDED_REVIEW_IDS", "")
    for token in raw.replace("\n", ",").replace(";", ",").split(","):
        cleaned = token.strip()
        if cleaned:
            ids.add(cleaned)
    return ids


def parse_timestamp(raw: str) -> str:
    raw = (raw or "").strip()
    if not raw:
        raise ValueError("Missing review timestamp")
    # Handle ISO-8601 offsets like 2026-01-01T00:00:00+00:00 or Z
    try:
        iso = raw.replace(" UTC", "+00:00").replace("Z", "+00:00")
        dt = datetime.fromisoformat(iso)
        if dt.tzinfo is not None:
            dt = dt.astimezone(timezone.utc)
        return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S UTC", "%Y-%m-%d %H:%M:%S"):
        try:
            dt = datetime.strptime(raw, fmt)
            return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        except ValueError:
            continue
    raise ValueError(f"Unrecognized timestamp format: {raw!r}")


def parse_country(location: str) -> str | None:
    if not location:
        return None
    parts = [p.strip().lower() for p in location.split(",") if p.strip()]
    if not parts:
        return None
    return COUNTRY_MAP.get(parts[-1])


def stable_reviewer_id(email: str, name: str) -> str:
    base = email.strip().lower() or name.strip().lower()
    return "rev-" + hashlib.sha256(base.encode("utf-8")).hexdigest()[:12]


def clean_title(title: str, body: str) -> str | None:
    title = (title or "").strip()
    if not title:
        return None
    if len(title) >= 80 and body.startswith(title):
        return None
    return title


def resolve_handle(product_handle: str, product_id: str) -> str | None:
    h = (product_handle or "").strip()
    if h in PRODUCTS:
        return h
    pid = str(product_id or "").strip()
    if pid in EXTERNAL_ID_TO_HANDLE:
        return EXTERNAL_ID_TO_HANDLE[pid]
    return None


def fetch_judgeme_api_reviews(shop_domain: str, api_token: str) -> list[dict]:
    normalized = []
    page = 1
    per_page = 100

    while True:
        params = urllib.parse.urlencode(
            {
                "shop_domain": shop_domain,
                "api_token": api_token,
                "per_page": per_page,
                "page": page,
            }
        )
        url = f"{JUDGEME_API_URL}?{params}"
        req = urllib.request.Request(
            url,
            headers={
                "Accept": "application/json",
                "User-Agent": "NuataaqGoogleReviewsSync/1.0",
            },
        )
        with urllib.request.urlopen(req, timeout=30) as resp:
            payload = json.loads(resp.read().decode("utf-8"))

        batch = payload.get("reviews") or []
        if not batch:
            break

        for r in batch:
            reviewer = r.get("reviewer") or {}
            pictures = []
            for pic in r.get("pictures") or []:
                if pic.get("hidden"):
                    continue
                urls = pic.get("urls") or {}
                u = (urls.get("original") or urls.get("huge") or "").strip()
                if u.startswith(("http://", "https://")):
                    pictures.append(u)

            verified_raw = str(r.get("verified") or "").strip().lower()
            source = str(r.get("source") or "").strip().lower()
            is_verified = (
                verified_raw in ("buyer", "confirmed-buyer", "shipment", "verified")
                or source in ("new-rre-flow", "shop-app")
            )

            review_id = str(r.get("metaobject_handle") or "").strip()
            if not review_id:
                review_id = f"jm-{r['id']}"

            is_hidden = bool(r.get("hidden", False))
            is_published = r.get("published", True)
            curated = str(r.get("curated") or "").strip().lower()

            normalized.append(
                {
                    "review_id": review_id,
                    "title": str(r.get("title") or ""),
                    "body": str(r.get("body") or ""),
                    "rating": str(r.get("rating") or ""),
                    "timestamp": parse_timestamp(str(r.get("created_at") or "")),
                    "source": source,
                    "curated": curated,
                    "published": (not is_hidden) and bool(is_published),
                    "verified": is_verified,
                    "reviewer_name": str(reviewer.get("name") or ""),
                    "reviewer_email": str(reviewer.get("email") or ""),
                    "product_handle": str(r.get("product_handle") or ""),
                    "product_id": str(r.get("product_external_id") or ""),
                    "location": str(r.get("location") or ""),
                    "pictures": pictures,
                }
            )

        if len(batch) < per_page:
            break
        page += 1
        if page > 100:
            break

    return normalized


def load_csv_reviews(csv_path: str) -> list[dict]:
    normalized = []
    with open(csv_path, encoding="utf-8-sig", newline="") as f:
        for r in csv.DictReader(f):
            source = (r.get("source") or "").strip().lower()
            curated = (r.get("curated") or "").strip().lower()
            status = (r.get("status") or "Published").strip().lower()
            pic_raw = (r.get("picture_urls") or "").strip()
            pictures = [
                u.strip()
                for u in pic_raw.split(",")
                if u.strip().startswith(("http://", "https://"))
            ]
            handle = (r.get("metaobject_handle") or "").strip()
            if not handle:
                key = f"{r.get('review_date','')}|{r.get('reviewer_email','').strip().lower()}|{r.get('product_handle','').strip()}"
                handle = "review-" + hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]

            normalized.append(
                {
                    "review_id": handle,
                    "title": r.get("title") or "",
                    "body": r.get("body") or "",
                    "rating": str(r.get("rating") or ""),
                    "timestamp": parse_timestamp(r.get("review_date") or ""),
                    "source": source,
                    "curated": curated,
                    "published": status in ("", "published"),
                    "verified": source in ("new-rre-flow", "shop-app"),
                    "reviewer_name": r.get("reviewer_name") or "",
                    "reviewer_email": r.get("reviewer_email") or "",
                    "product_handle": r.get("product_handle") or "",
                    "product_id": r.get("product_id") or "",
                    "location": r.get("location") or "",
                    "pictures": pictures,
                }
            )
    return normalized


def build_xml(
    reviews: list[dict],
    excluded_emails: set[str],
    excluded_review_ids: set[str] | None = None,
) -> tuple[etree._Element, dict]:
    skipped = Counter()
    eligible = []
    excluded_ids = excluded_review_ids if excluded_review_ids is not None else set(DEFAULT_EXCLUDED_REVIEW_IDS)

    for r in reviews:
        source = r["source"]
        email = r["reviewer_email"].strip().lower()
        body = r["body"].strip()
        handle = resolve_handle(r["product_handle"], r["product_id"])

        if r["review_id"] in excluded_ids:
            skipped["excluded_flagged_review_id"] += 1
            continue
        if source in EXCLUDED_SOURCES or email in ANONYMOUS_IMPORT_EMAILS:
            skipped["marketplace_or_anonymous_import"] += 1
            continue
        if r["curated"] != "ok" or not r["published"]:
            skipped["spam_hidden_or_unpublished"] += 1
            continue
        if not handle:
            skipped["store_only_or_unmapped_product"] += 1
            continue
        if not body:
            skipped["empty_body"] += 1
            continue
        email_domain = email.split("@")[-1] if "@" in email else ""
        if email in excluded_emails or email_domain in EXCLUDED_DOMAINS:
            skipped["excluded_affiliated_email"] += 1
            continue

        eligible.append((handle, email, r))

    # Deduplicate per (reviewer_email, product_handle); keep preferred non-shareable or newest
    deduped: dict[tuple[str, str], tuple[str, dict]] = {}
    for handle, email, r in eligible:
        key = (email or r["reviewer_name"].strip().lower(), handle)
        if key in deduped:
            skipped["duplicate_reviewer_product"] += 1
            prev_r = deduped[key][1]
            prev_score = (prev_r["source"] != "shareable-link", prev_r["timestamp"])
            curr_score = (r["source"] != "shareable-link", r["timestamp"])
            if curr_score > prev_score:
                deduped[key] = (handle, r)
        else:
            deduped[key] = (handle, r)

    final_items = sorted(deduped.values(), key=lambda x: x[1]["timestamp"])

    nsmap = {"vc": VC_NS, "xsi": XSI_NS}
    feed = etree.Element(
        "feed",
        nsmap=nsmap,
        attrib={f"{{{XSI_NS}}}noNamespaceSchemaLocation": SCHEMA_URL},
    )
    etree.SubElement(feed, "version").text = "2.4"

    publisher = etree.SubElement(feed, "publisher")
    etree.SubElement(publisher, "name").text = "Nuataaq"

    reviews_el = etree.SubElement(feed, "reviews")
    by_product = Counter()
    by_source = Counter()

    for handle, r in final_items:
        prod = PRODUCTS[handle]
        name = r["reviewer_name"].strip()
        email = r["reviewer_email"].strip().lower()
        body = r["body"].strip()
        title = clean_title(r["title"], body)
        rating = r["rating"].strip()
        country = parse_country(r["location"])

        rev = etree.SubElement(reviews_el, "review")
        etree.SubElement(rev, "review_id").text = r["review_id"]

        reviewer = etree.SubElement(rev, "reviewer")
        if name:
            etree.SubElement(reviewer, "name").text = name
        else:
            etree.SubElement(reviewer, "name", is_anonymous="true").text = "Anonymous"
        etree.SubElement(reviewer, "reviewer_id").text = stable_reviewer_id(email, name)

        etree.SubElement(rev, "review_language").text = "en"
        if country:
            etree.SubElement(rev, "review_country").text = country

        etree.SubElement(rev, "review_timestamp").text = r["timestamp"]
        if title:
            etree.SubElement(rev, "title").text = title
        etree.SubElement(rev, "content").text = body

        etree.SubElement(rev, "review_url", type="group").text = prod["url"]

        if r["pictures"]:
            imgs_el = etree.SubElement(rev, "reviewer_images")
            for u in r["pictures"]:
                img_el = etree.SubElement(imgs_el, "reviewer_image")
                etree.SubElement(img_el, "url").text = u

        ratings_el = etree.SubElement(rev, "ratings")
        etree.SubElement(ratings_el, "overall", min="1", max="5").text = rating

        products_el = etree.SubElement(rev, "products")
        product_el = etree.SubElement(products_el, "product")
        pids = etree.SubElement(product_el, "product_ids")

        gtins_el = etree.SubElement(pids, "gtins")
        for g in prod["gtins"]:
            etree.SubElement(gtins_el, "gtin").text = g

        mpns_el = etree.SubElement(pids, "mpns")
        for m in prod["mpns"]:
            etree.SubElement(mpns_el, "mpn").text = m

        skus_el = etree.SubElement(pids, "skus")
        for s in prod["skus"]:
            etree.SubElement(skus_el, "sku").text = s

        brands_el = etree.SubElement(pids, "brands")
        etree.SubElement(brands_el, "brand").text = prod["brand"]

        etree.SubElement(product_el, "product_name").text = prod["name"]
        etree.SubElement(product_el, "product_url").text = prod["url"]

        etree.SubElement(rev, "is_spam").text = "false"
        if r["verified"]:
            etree.SubElement(rev, "is_verified_purchase").text = "true"
        etree.SubElement(rev, "is_incentivized_review").text = "false"

        if r["source"] in ("new-rre-flow", "shop-app") or r["verified"]:
            etree.SubElement(rev, "collection_method").text = "post_fulfillment"
        elif r["source"] == "web":
            etree.SubElement(rev, "collection_method").text = "unsolicited"

        by_product[handle] += 1
        by_source[r["source"]] += 1

    # Count reviews eligible under Judge.me's own native Google Shopping rules
    # (published product reviews with text from Judge.me-eligible sources, excluding shareable-link & amazon)
    judgeme_native_eligible = 0
    for r in reviews:
        handle = resolve_handle(r["product_handle"], r["product_id"])
        email = r["reviewer_email"].strip().lower()
        if (
            handle
            and r["curated"] == "ok"
            and r["published"]
            and r["body"].strip()
            and r["source"] in JUDGEME_NATIVE_ELIGIBLE_SOURCES
            and email not in ANONYMOUS_IMPORT_EMAILS
        ):
            judgeme_native_eligible += 1

    stats = {
        "schema_version": 1,
        "schedule": "weekly",
        "feed_valid": True,
        "total_input_reviews": len(reviews),
        "included_reviews": len(final_items),
        "google_feed_reviews": len(final_items),
        "google_feed_threshold": 50,
        "google_feed_ok": len(final_items) >= 50,
        "judgeme_native_eligible": judgeme_native_eligible,
        "judgeme_native_threshold": 50,
        "judgeme_native_ready": judgeme_native_eligible >= 50,
        "by_product": dict(by_product),
        "by_source": dict(by_source),
        "skipped": dict(skipped),
        "generated_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    return feed, stats


def write_status_artifacts(public_dir: str, stats: dict) -> None:
    status_path = os.path.join(public_dir, "status.json")
    with open(status_path, "w", encoding="utf-8") as f:
        json.dump(stats, f, indent=2)

    rows_html = "".join(
        f"<li><code>{k}</code>: <strong>{v}</strong></li>"
        for k, v in sorted(stats["by_product"].items())
    )
    html = f"""<!doctype html>
<html lang="en">
<head><meta charset="utf-8"><title>Nuataaq Google Product Reviews Feed</title></head>
<body style="font-family:system-ui,sans-serif;max-width:640px;margin:2rem auto;padding:0 1rem;line-height:1.5">
  <h1>Nuataaq Google Product Reviews Feed (v2.4)</h1>
  <p><strong>Schedule:</strong> Weekly (Mondays 09:00 UTC)</p>
  <p><strong>Status:</strong> Validated against Google Product Reviews v2.4 XSD</p>
  <p><strong>Last Updated (UTC):</strong> {stats['generated_utc']}</p>
  <p><strong>Google Feed Reviews:</strong> {stats['google_feed_reviews']} / {stats['google_feed_threshold']}</p>
  <p><strong>Judge.me Native Eligible:</strong> {stats['judgeme_native_eligible']} / {stats['judgeme_native_threshold']} ({'READY TO SWITCH' if stats['judgeme_native_ready'] else 'BUILDING'})</p>
  <ul>{rows_html}</ul>
  <p><a href="google_product_reviews_feed.xml">Download XML Feed</a> · <a href="status.json">Status JSON</a></p>
</body>
</html>
"""
    with open(os.path.join(public_dir, "index.html"), "w", encoding="utf-8") as f:
        f.write(html)


def main() -> None:
    parser = argparse.ArgumentParser(description="Build & validate Nuataaq Google Product Reviews XML v2.4.")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--api", action="store_true", help="Fetch live reviews from Judge.me API")
    mode.add_argument("--csv", help="Load reviews from a local Judge.me CSV export")
    parser.add_argument("--out-dir", default="public", help="Output directory for XML and status page")
    parser.add_argument(
        "--xsd",
        default=os.path.join(os.path.dirname(__file__), "schema", "product_reviews_2.4.xsd"),
        help="Path to Google product_reviews_2.4.xsd",
    )
    parser.add_argument(
        "--min-reviews",
        type=int,
        default=50,
        help="Safety floor: abort if fewer than this many eligible reviews are produced",
    )
    args = parser.parse_args()

    excluded_emails = load_excluded_emails()
    excluded_review_ids = load_excluded_review_ids()

    if args.api:
        api_token = os.environ.get("JUDGEME_API_TOKEN", "").strip()
        shop_domain = os.environ.get("SHOPIFY_DOMAIN", "nuataaq.myshopify.com").strip()
        if not api_token:
            print("ERROR: JUDGEME_API_TOKEN environment variable is required for --api mode.", file=sys.stderr)
            sys.exit(1)
        reviews = fetch_judgeme_api_reviews(shop_domain, api_token)
    else:
        reviews = load_csv_reviews(args.csv)

    feed, stats = build_xml(reviews, excluded_emails, excluded_review_ids)
    xml_bytes = etree.tostring(feed, pretty_print=True, xml_declaration=True, encoding="UTF-8")

    # Safety floor check (prevents overwriting live feed if API returns partial/empty result)
    if stats["included_reviews"] < args.min_reviews:
        print(
            f"ERROR: Only {stats['included_reviews']} eligible reviews produced (minimum required: {args.min_reviews}). Aborting publish.",
            file=sys.stderr,
        )
        print("Stats:", json.dumps(stats, indent=2), file=sys.stderr)
        sys.exit(1)

    # PII safety check: never leak raw email addresses into the public XML
    if re.search(rb"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", xml_bytes):
        print("ERROR: Detected email address pattern in generated XML; refusing to publish.", file=sys.stderr)
        sys.exit(1)

    # Official Google v2.4 XSD validation
    if not os.path.exists(args.xsd):
        print(f"ERROR: XSD schema not found at {args.xsd}", file=sys.stderr)
        sys.exit(1)
    schema = etree.XMLSchema(etree.parse(args.xsd))
    doc = etree.fromstring(xml_bytes)
    if not schema.validate(doc):
        print("ERROR: XSD validation failed:", file=sys.stderr)
        for err in schema.error_log:
            print(" ", err, file=sys.stderr)
        sys.exit(1)

    os.makedirs(args.out_dir, exist_ok=True)
    xml_path = os.path.join(args.out_dir, "google_product_reviews_feed.xml")
    with open(xml_path, "wb") as f:
        f.write(xml_bytes)
    write_status_artifacts(args.out_dir, stats)

    print(f"SUCCESS: Wrote {xml_path} ({len(xml_bytes):,} bytes) and passed official Google v2.4 XSD validation.")
    print("Stats:", json.dumps(stats, indent=2))


if __name__ == "__main__":
    main()
