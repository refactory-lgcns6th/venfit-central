"""Compare a Phase 6 JSONL packet with the original Komachine 139014 L1 tables."""

import json
import sqlite3
import sys
from pathlib import Path

from lxml.html import fragment_fromstring

DB = Path(__file__).resolve().parents[1] / "outputs/phase1.sqlite"
VENDOR = "현대산업기계(주)"


def check(ok, message):
    if not ok:
        raise ValueError(message)


def location(e):
    return dict(document=e["document_id"], l1=e["evidence_id"], path=e["locator"]["path"])


def original_table(e):
    doc = fragment_fromstring(e["raw_value"], create_parent="div")
    top, middle, bottom, *rows = doc.xpath("./table/tbody/tr")
    # The two Max. bore columns split into DE and DA. Dimensions has seven columns.
    heads = [
        [top[1]],
        [top[2]],
        [top[3]],
        [top[4], middle[0], bottom[0]],
        [top[4], middle[0], bottom[1]],
        [top[4], middle[1]],
        *([top[5], h] for h in middle[2:]),
        [top[6]],
        [top[7]],
    ]
    labels = [" / ".join(h.text_content() for h in group) for group in heads]
    check(len(rows) == 18 and len(set(labels)) == len(heads) == 15, "original table changed")
    tree = doc.getroottree()

    def cell(node):
        return dict(location(e), xpath=tree.getpath(node))

    table = {}
    for r, row in enumerate(rows, 4):
        model = row[0].text_content()
        check(len(row) == 16 and model not in table, model)
        table[model] = {
            name: (
                row[c - 1].text_content(),
                r,
                c,
                cell(row[0]),
                cell(row[c - 1]),
                [cell(h) for h in heads[c - 2]],
            )
            for c, name in enumerate(labels, 2)
        }
    return table


def verify(packet):
    with sqlite3.connect(DB.as_uri() + "?mode=ro", uri=True) as db:
        ((url, revision, sha, l1),) = db.execute(
            "SELECT url, revision, sha256, l1 FROM versions WHERE listing='komachine:139014'"
        )
    check(
        packet["source"]
        == dict(mall="komachine", listing_id="139014", url=url, revision=revision, sha256=sha),
        "source mismatch",
    )
    records = json.loads(l1)["evidence"]
    (company_id,) = (e["raw_value"] for e in records if e["rule_id"] == "company_key")
    check(company_id == 15933, "L1 company mismatch")
    review = dict(
        company_id=company_id,
        label="제조사",
        name=VENDOR,
        role_code="manufacturer",
        sha256=sha,
        url=url,
    )
    stocks = {e["raw_value"]: location(e) for e in records if e["rule_id"] == "stock_entry"}
    tables = {
        e["evidence_id"]: original_table(e) for e in records if e["rule_id"] == "description_html"
    }
    items = packet["items"]
    check(
        len(items) == len(stocks) == len({i["item_ref"] for i in items}) == 18
        and {i["raw_model_name"] for i in items} == stocks.keys(),
        "model coverage or duplicates",
    )
    check(
        len(tables) == 2 and all(t.keys() == stocks.keys() for t in tables.values()),
        "L1 model mismatch",
    )
    for item in items:
        model = item["raw_model_name"]
        evidence = {e["ref"]: e for e in item["evidence"]}
        check(len(evidence) == len(item["evidence"]) == 17, f"{model} evidence count")

        def cite(record, value, *, evidence=evidence, model=model):
            ref = record["evidence_ref"]
            e = evidence.pop(ref)
            loc = json.loads(e["locator"])
            check(
                record["decision"] == "confirmed"
                and e["excerpt"] == value
                and e["observation_id"] == record.get("observation_id", ref)
                and e["captured_at"]
                and e["s3_uri"].endswith(f"/{revision}/{sha}")
                and loc["revision"] == revision
                and loc["sha256"] == sha,
                f"{model} evidence {ref}",
            )
            return loc

        check(cite(item, model)["location"] == stocks[model], f"{model} stock")
        (vendor,) = item["suppliers"]
        check(
            (vendor["raw_vendor_name"], vendor["role_code"]) == (VENDOR, "manufacturer"),
            f"{model} vendor",
        )
        company = cite(vendor, VENDOR)
        check(
            company["company_id"] == company_id
            and company["role_review"] == review
            and company["location"]
            == dict(
                document="0-next-0", l1="e26", path="/props/pageProps/product/company/i18n/0/name"
            ),
            f"{model} manufacturer evidence",
        )
        names = [s["product_spec"]["spec_name"] for s in item["specs"]]
        check(len(set(names)) == len(names) == 15, f"{model} spec count or duplicates")
        for name, spec in zip(names, item["specs"], strict=False):
            raw = spec["product_spec"]["raw_value"]
            loc = cite(spec, raw)
            expected = tables[loc["location"]["l1"]][model][name]
            check(
                (raw, loc["row"], loc["col"], loc["model"], loc["location"], loc["headers"])
                == expected,
                f"{model} {name} value or cell mismatch",
            )


if __name__ == "__main__":
    with Path(sys.argv[1]).open(encoding="utf-8") as stream:
        (target,) = (
            p
            for p in map(json.loads, stream)
            if p["source"]["mall"] == "komachine" and p["source"]["listing_id"] == "139014"
        )
    verify(target)
    print(
        "komachine:139014 OK | 18 models | 270 specs | 18 manufacturer links | 306 evidence records"
    )
