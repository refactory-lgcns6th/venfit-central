import json
import unittest
from pathlib import Path
from unittest.mock import patch

from l4 import company_completion as c
from l4 import v2


class CompanyCompletion(unittest.TestCase):
    def setUp(self):
        self.key = "komachine:7"
        self.review = dict(
            name="Test Co.",
            role_code="manufacturer",
            label="제조사",
            url="https://example.org/7",
            company_id=9,
            sha256="a" * 64,
        )
        self.src = dict(
            listing=self.key,
            listing_id="7",
            path="example.html",
            mall="komachine",
            url=self.review["url"],
            revision="r",
            sha256=self.review["sha256"],
        )
        self.sample = dict(source=self.src, restored=True, block=None, capture={"a" * 64: "date"})
        self.item = dict(item_ref="i", decision="confirmed", suppliers=[], evidence=[])
        self.row = dict(source=self.src, items=[self.item])
        product = dict(id=7, company=dict(id=9, i18n=[dict(locale="ko", name="Test Co.")]))
        self.docs = [
            dict(
                document_id="0",
                l0_ref="sample",
                document_type="json",
                data=dict(props=dict(pageProps=dict(product=product))),
            )
        ]

    def test_review_must_match_exact_source_and_company(self):
        self.assertFalse(c.complete_company(self.row, self.sample, Path()))
        with patch.object(c, "documents", return_value=self.docs):
            for other in [
                dict(sha256="b" * 64),
                dict(company_id=8),
                dict(name="Other"),
                dict(label="판매사"),
                dict(url="wrong"),
            ]:
                with patch.dict(c.REVIEWS, {self.key: dict(self.review, **other)}):
                    self.assertEqual(
                        c.complete_company(self.row, self.sample, Path())[
                            "company_review_mismatch"
                        ],
                        1,
                    )
        self.assertFalse(self.item["suppliers"])

    def test_company_literal_alone_cannot_prove_manufacturer(self):
        sample = dict(sources={"1": dict(kind="company_name", text="Test Co.")}, protected_roles=[])
        quote = dict(loc="1", verbatim_excerpt="Test Co.")
        claim = dict(
            kind="vendor",
            parent="s",
            reason="manufacturer",
            role="manufacturer",
            uncertainties=[],
            facts=[dict(quote, field="vendor_name")],
            evidence=[dict(quote, use="support")],
        )
        with self.assertRaisesRegex(ValueError, "company_role_unproven"):
            v2.validate_claim(sample, ["1"], claim, {"s": {}})

    def test_role_does_not_duplicate_or_replace_conflicts(self):
        with (
            patch.object(c, "documents", return_value=self.docs),
            patch.dict(c.REVIEWS, {self.key: self.review}),
        ):
            for _ in range(2):
                c.complete_company(self.row, self.sample, Path())
            (supplier,) = self.item["suppliers"]
            (proof,) = self.item["evidence"]
            self.assertEqual(json.loads(proof["locator"])["role_review"], self.review)
            supplier["raw_vendor_name"] = "Other"
            self.assertEqual(
                c.complete_company(self.row, self.sample, Path())["manufacturer_conflict"], 1
            )
            self.assertEqual(supplier["raw_vendor_name"], "Other")
