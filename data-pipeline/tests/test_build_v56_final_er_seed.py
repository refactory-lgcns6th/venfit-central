import unittest

from scripts.build_v56_final_er_seed import merge


def row(worker, label="Power", value=10, item=1, unit="W", condition=""):
    return dict(
        worker=worker,
        key=str(worker),
        line=1,
        item_id=item,
        spec_name=label,
        spec_data=dict(value=value, unit=unit, condition=condition),
    )


class MergeTest(unittest.TestCase):
    def test_baseline_priority(self):
        kept, held = merge([row(2), row(0), row(1, value=20)])
        self.assertEqual(kept, [])
        self.assertEqual(held, {"1": "existing_conflict", "2": "existing_duplicate"})

    def test_worker_priority_and_order(self):
        self.assertEqual(merge([row(2), row(1)]), ([row(1)], {"2": "duplicate"}))

    def test_conflicts(self):
        for different in (row(2, value=9), row(2, unit="kW"), row(2, condition="max")):
            self.assertEqual(merge([row(1), different]), ([], {"1": "conflict", "2": "conflict"}))

    def test_bilingual(self):
        self.assertEqual(
            merge([row(1, "소비전력"), row(2, "Power consumption")])[1], {"2": "duplicate"}
        )
        self.assertFalse(
            merge([row(0, "출력파형 Output wave form"), row(1, "Output wave form")])[0]
        )

    def test_distinct_scope(self):
        self.assertEqual(len(merge([row(1), row(2, item=2)])[0]), 2)
        self.assertEqual(len(merge([row(1, "Voltage"), row(2, "Input Voltage")])[0]), 2)
