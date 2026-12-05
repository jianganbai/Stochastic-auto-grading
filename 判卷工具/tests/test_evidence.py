"""Synthetic coverage for run-local supplemental evidence snapshots."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import common
import evidence


class EvidenceCaptureTest(unittest.TestCase):
    def setUp(self):
        (common.ROOT / 'tmp').mkdir(exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=common.ROOT / 'tmp')
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.run = self.root / 'opaque-run'
        self.run.mkdir()
        self.original = self.root / 'readable-name.TXT'
        self.original.write_bytes(b'original synthetic evidence')

    def test_hash_matches_copied_bytes_if_original_changes_after_read(self):
        original_read = Path.read_bytes
        expected = common.sha(self.original)

        def mutate_after_read(path):
            data = original_read(path)
            if path == self.original:
                path.write_bytes(b'edited between capture and write')
            return data

        with patch.object(Path, 'read_bytes', mutate_after_read):
            snapshot = evidence.capture(self.run, self.original, expected)
        saved = common.resolve(snapshot['path'])
        self.assertEqual(saved, self.run / 'evidence' / 'sha256' / (expected + '.txt'))
        self.assertEqual(saved.read_bytes(), b'original synthetic evidence')
        self.assertEqual(snapshot['sha256'], common.sha(saved))
        self.assertEqual(snapshot['source_path'], common.rel(self.original))
        self.assertEqual(evidence.capture(self.run, saved, expected)['path'], snapshot['path'])
        self.assertEqual(evidence.capture_bindings(self.run, {snapshot['path']: expected}),
                         ({snapshot['path']: expected}, {}))

    def test_hash_mismatch_leaves_no_capture_and_corruption_is_never_overwritten(self):
        expected = common.sha(self.original)
        with self.assertRaisesRegex(ValueError, 'evidence SHA-256 mismatch'):
            evidence.capture(self.run, self.original, '0' * 64)
        self.assertFalse((self.run / 'evidence').exists())
        with self.assertRaisesRegex(ValueError, 'evidence SHA-256 must be'):
            evidence.capture_bindings(self.run, {common.rel(self.original): None})

        snapshot = evidence.capture(self.run, self.original, expected)
        saved = common.resolve(snapshot['path'])
        saved.write_bytes(b'broken managed copy')
        with self.assertRaisesRegex(ValueError, 'immutable file already exists'):
            evidence.capture(self.run, self.original, expected)
        with self.assertRaisesRegex(ValueError, 'invalid managed evidence snapshot'):
            evidence.capture(self.run, saved)
        self.assertEqual(saved.read_bytes(), b'broken managed copy')
