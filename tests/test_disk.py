import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from deploy import disk


class DiskTest(unittest.TestCase):
    def test_key_length(self):
        for n in (0, 63, 65, 4096):
            with self.assertRaises(SystemExit):
                disk.read_key(io.BytesIO(bytes(n)))
        self.assertEqual(disk.read_key(io.BytesIO(bytes(range(64)))), bytes(range(64)))

    def test_existing_data_untouched(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "data"
            image = Path(tmp) / "image"
            with patch.object(disk, "TARGET", target), patch.object(disk, "IMAGE", image):
                target.mkdir()
                (target / "db").write_bytes(b"keep")
                with self.assertRaises(FileExistsError):
                    disk.prepare(1)
                self.assertFalse(image.exists())
                image.write_bytes(b"keep")
                with self.assertRaises(SystemExit):
                    disk.prepare(1)
                self.assertEqual(image.read_bytes(), b"keep")
                self.assertEqual((target / "db").read_bytes(), b"keep")

    def test_wrong_key_never_formats(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(disk, "TARGET", Path(tmp)), \
                patch.object(disk, "check_path"), patch.object(disk, "run", side_effect=OSError) as run:
            with self.assertRaises(OSError):
                disk.mount(bytes(64), False, None)
            self.assertEqual(run.call_count, 1)
            self.assertEqual(run.call_args.args[:2], ("cryptsetup", "open"))
            self.assertNotIn(bytes(64), run.call_args.args)

    def test_mount_failure_closes_mapping(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(disk, "TARGET", Path(tmp)), \
                patch.object(disk, "check_path"), patch.object(disk, "run", side_effect=[None, OSError, None]) as run:
            with self.assertRaises(OSError):
                disk.mount(bytes(64), False, None)
            self.assertEqual([c.args[:2] for c in run.call_args_list],
                             [("cryptsetup", "open"), ("mount", "-t"), ("cryptsetup", "close")])
