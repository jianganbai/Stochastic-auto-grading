"""Synthetic geometry checks only; not an assignment trial."""
import unittest
import pymupdf as pdf
from annotations import annotation_rect


class GeometryTest(unittest.TestCase):
    def test_visible_box_roundtrip_rotated_nonzero_cropbox(self):
        for angle in (0, 90, 180, 270):
            with self.subTest(rotation=angle), pdf.open() as doc:
                page = doc.new_page(width=600, height=800)
                page.set_cropbox(pdf.Rect(40, 50, 560, 750))
                page.set_rotation(angle)
                rect = annotation_rect(page, [.1, .2, .8, .7])
                mapped = rect * page.rotation_matrix
                expected = pdf.Rect(.1*page.rect.width, .2*page.rect.height, .8*page.rect.width, .7*page.rect.height)
                self.assertTrue(all(abs(a-b) < .001 for a, b in zip(mapped, expected)))


if __name__ == '__main__':
    unittest.main(verbosity=2)
