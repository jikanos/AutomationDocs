import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZipFile

from build_cloud_zip import build_archive


class CloudZipTests(unittest.TestCase):
    def test_exact_files_and_contents(self):
        root = Path(__file__).resolve().parents[1]
        sources = (
            "document_analyzer.py",
            "analyzer_core/__init__.py",
            "analyzer_core/ai_studio.py",
            "analyzer_core/contract.py",
            "analyzer_core/filenames.py",
            "analyzer_core/reclassify.py",
            "analyzer_core/document_types.json",
        )
        with TemporaryDirectory() as folder:
            path = Path(folder) / "analyzer.zip"
            build_archive(path)
            with ZipFile(path) as archive:
                self.assertCountEqual(archive.namelist(), [*sources, "RootCA.pem", "requirements.txt"])
                for name in sources:
                    self.assertEqual(archive.read(name), (root / name).read_bytes())
                ca = root.parent / "receiver" / "RootCA.pem"
                self.assertEqual(archive.read("RootCA.pem"), ca.read_bytes())
                self.assertEqual(archive.read("requirements.txt"), b"pymongo>=4.15,<5\n")

    def test_existing_archive_is_preserved(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "analyzer.zip"
            path.write_bytes(b"existing")
            with self.assertRaises(FileExistsError):
                build_archive(path)
            self.assertEqual(path.read_bytes(), b"existing")
