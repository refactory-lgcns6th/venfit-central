import unittest

from scripts.run_media_ab_pilot30 import lines_from_boxes


class OcrRows(unittest.TestCase):
    def test_blank_then_multiple_lines(self):
        result = {
            "rec_texts": [" ", "B", "A", "C"],
            "rec_boxes": [[0, 0, 8, 1], [20, 1, 25, 11], [0, 2, 5, 12], [0, 20, 3, 30]],
        }
        rows = lines_from_boxes(result)
        self.assertEqual([[cell[0] for cell in row] for row in rows], [["A", "B"], ["C"]])
        self.assertEqual(lines_from_boxes({"rec_texts": [], "rec_boxes": []}), [])
