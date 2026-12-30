import unittest

from entity_resolution.resolve import clear_code, core, model_key, resolve, summarize


def vendor(i, name="Venfit", reg=None):
    return dict(id=i, name=name, reg=reg, mall=str(i))


def item(i, model, owner=1, config=None, role="manufacturer"):
    return dict(
        id=i, model=model, config=config, roles=[(role, owner)] if owner else [], mall=str(i)
    )


class VendorTest(unittest.TestCase):
    def test_legal_boundaries(self):
        for name in ("(주)벤 핏테크", "㈜벤핏테크", "벤핏테크주식회사", "주식회사 벤-핏테크"):
            self.assertEqual(core(name), "벤핏테크")
        for suffix in ("Co., Ltd.", "Co.,Ltd.", "INC.", "Corp.", "Ltd.", "LLC", "GmbH", "K.K."):
            self.assertEqual(core("Ven-Fit " + suffix), "venfit")
        self.assertNotEqual(core("Mexico"), "mexi")
        self.assertNotEqual(core("Venfit Inc. Korea"), "venfit")

    def test_generic_and_prefix(self):
        for name in (
            "한국",
            "대한",
            "삼성",
            "폐전선탈피기",
            "모터",
            "밸브",
            "케이블",
            "SMC",
            "12345",
        ):
            rows = [vendor(1, name), vendor(2, "(주)" + name), vendor(3, name + "산업")]
            resolve(rows, [])
            self.assertEqual([v["master"] for v in rows], [1, 2, 3])

    def test_review_only(self):
        rows = [
            vendor(i + 1, name)
            for i, name in enumerate(("오토닉스", "Autonics", "Autonix", "Autonics Corp."))
        ]
        review = resolve(rows, [])["vendor"]
        self.assertEqual([r["master"] for r in rows], [1, 2, 3, 2])
        self.assertEqual({r["reason"] for r in review}, {"transliteration", "similar_spelling"})
        self.assertEqual(summarize(rows)["cross_mall_pairs"], 1)

    def test_registration_conflict_no_bridge(self):
        rows = [vendor(1, reg="123-45-67890"), vendor(2), vendor(3, reg="222-22-22222")]
        self.assertEqual(resolve(rows, [])["vendor"][0]["reason"], "registration_conflict")
        self.assertEqual([r["master"] for r in rows], [1, 2, 3])


class ProductTest(unittest.TestCase):
    def test_exact_only_and_order_invariance(self):
        items = [
            item(i + 1, m)
            for i, m in enumerate(("TV-500", " tv 500 ", "TV500", "TV500A", "SJ-25MT", "SJ-50M"))
        ]
        items[1]["roles"] = [("brand", 2)]
        for batch in (items, items[::-1]):
            resolve([vendor(2, "Venfit Inc."), vendor(1)], batch)
            self.assertEqual([i["master"] for i in items], [1, 1, 1, 4, 5, 6])
            self.assertEqual(summarize(batch)["cross_mall_pairs"], 3)

    def test_no_code_or_weak_code(self):
        for m in (
            None,
            "밸브",
            "모터",
            "케이블",
            "22222",
            "M5",
            "PRO ECO",
            "Valve 100",
            "SA516-70",
        ):
            self.assertFalse(clear_code(m))
            rows = [item(1, m), item(2, m)]
            resolve([vendor(1)], rows)
            self.assertEqual(rows[1]["master"], 2)
        self.assertEqual(model_key("SL-6-1"), model_key("SL-61"))
        self.assertFalse(clear_code("SL-6-1"))

    def test_ambiguous_never_bridges(self):
        rows = [
            item(1, "SP-10"),
            item(2, "SP10"),
            item(3, "SP10", None),
            item(4, "SP10", 2),
            item(5, "SP10", role="seller"),
            item(6, "SP10", config="20L"),
            item(7, "SP10"),
        ]
        rows[-1]["roles"].append(("brand", 2))
        review = resolve([vendor(1), vendor(2, "Other")], rows)["product"]
        self.assertEqual([r["master"] for r in rows], [1, 1, 3, 4, 5, 6, 7])
        self.assertEqual(
            set(review[0]["reasons"]),
            {
                "unknown_maker_or_brand",
                "different_configuration",
                "different_maker_or_brand",
                "conflicting_roles",
            },
        )

    def test_generic_maker_blocked(self):
        rows = [item(1, "TV500"), item(2, "TV500")]
        resolve([vendor(1, "폐전선탈피기")], rows)
        self.assertEqual([r["master"] for r in rows], [1, 2])
