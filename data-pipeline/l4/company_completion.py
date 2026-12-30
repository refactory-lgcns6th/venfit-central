"""Attach a reviewed role only to the exact product version and linked company."""

from collections import Counter

from l4.v2 import DEV, ROOT, pack, read
from parsers.l1_parser import parse_l1
from scripts.run_l0_to_l2 import documents

REVIEWS = read(ROOT / "mappings/komachine_role_reviews.json")


def complete_company(row, sample, root):
    src = sample["source"]
    key = src["listing"]
    review = REVIEWS.get(key)
    if (
        not row
        or not review
        or sample["block"]
        or not sample["restored"]
        or review["role_code"] in sample.get("protected_roles", ())
    ):
        return Counter()
    sha = src["sha256"]
    if (
        review["sha256"] != sha
        or review["url"] != src["url"]
        or any(src[k] != value for k, value in row["source"].items())
        or (review["role_code"], review["label"]) != ("manufacturer", "제조사")
    ):
        return Counter(company_review_mismatch=1)
    # Historical samples predate the name mapping. Reparse only the reviewed file,
    # checking its bytes via the same L0 reader used by the original batch.
    links = {key: [{"분류": "page", "SHA256": sha, "URL": src["url"]}]}
    files = {sha: {"경로": src["path"]}}
    try:
        docs = list(documents(root, links, files, key, "komachine"))
    except (FileNotFoundError, PermissionError):
        return Counter(company_source_unavailable=1)
    mapped = parse_l1(ROOT / "mappings/komachine.yaml", docs, listing_id=key, strict=True)
    ids = [e for e in mapped["evidence"] if e["rule_id"] == "company_key"]
    names = [
        e
        for e in mapped["evidence"]
        if e["rule_id"] == "company_name" and e.get("raw_value") == review["name"]
    ]
    if (
        str(mapped["listing"]["source_listing_key"]) != src["listing_id"]
        or len(ids) != 1
        or ids[0].get("raw_value") != review["company_id"]
        or len(names) != 1
        or names[0]["document_id"] != ids[0]["document_id"]
    ):
        return Counter(company_review_mismatch=1)
    name = names[0]
    location = dict(
        document=name["document_id"], l1=name["evidence_id"], path=name["locator"]["path"]
    )
    counts = Counter()
    for item in row["items"]:
        existing = [x for x in item["suppliers"] if x["role_code"] == review["role_code"]]
        if existing or item["decision"] != "confirmed":
            if any(x["raw_vendor_name"] != review["name"] for x in existing):
                counts["manufacturer_conflict"] += 1
            continue
        ref = "company." + item["item_ref"]
        locator = dict(
            revision=src["revision"],
            sha256=sha,
            ref=ref,
            location=location,
            mapping=mapped["source"],
            company_id=review["company_id"],
            role_review=review,
        )
        item["evidence"].append(
            dict(
                ref=ref,
                observation_id=ref,
                excerpt=review["name"],
                locator=pack(locator),
                captured_at=sample["capture"][sha],
                s3_uri=DEV + src["revision"] + "/" + sha,
            )
        )
        item["suppliers"].append(
            dict(
                decision="confirmed",
                evidence_ref=ref,
                role_code=review["role_code"],
                raw_vendor_name=review["name"],
            )
        )
        counts["added_suppliers"] += 1
    return counts
