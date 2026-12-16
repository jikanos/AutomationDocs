"""Build the Document Analyzer ZIP for Yandex Cloud Functions."""

import argparse
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile


FILES = (
    "document_analyzer.py",
    "analyzer_core/__init__.py",
    "analyzer_core/ai_studio.py",
    "analyzer_core/contract.py",
    "analyzer_core/filenames.py",
    "analyzer_core/reclassify.py",
    "analyzer_core/document_types.json",
)


def build_archive(destination):
    root = Path(__file__).resolve().parent
    # Read the complete allowlist first so missing inputs leave no partial ZIP.
    contents = {name: (root / name).read_bytes() for name in FILES}
    contents["RootCA.pem"] = (root.parent / "receiver" / "RootCA.pem").read_bytes()
    contents["requirements.txt"] = b"pymongo>=4.15,<5\n"
    with ZipFile(destination, "x", ZIP_DEFLATED) as archive:
        for name, data in contents.items():
            archive.writestr(name, data)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    args = parser.parse_args()
    build_archive(args.archive)


if __name__ == "__main__":
    main()
