"""Build the Yandex Cloud Functions ZIP for the StoreDoc OCR worker."""

import argparse
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    args = parser.parse_args()
    scripts = Path(__file__).resolve().parent
    root = scripts.parents[1]
    requirements = [
        line for line in (scripts / "requirements-storedoc.txt").read_text().splitlines()
        if not line.startswith("boto3")
    ]
    with ZipFile(args.archive, "x", ZIP_DEFLATED) as archive:
        for name in ("storedoc_ocr.py", "yandex_ocr.py", "yandex_credentials.py", "analysis_queue.py",
                     "backfill_analysis.py", "source_queue.py"):
            archive.write(scripts / name, name)
        archive.write(root / "receiver" / "RootCA.pem", "RootCA.pem")
        archive.writestr("requirements.txt", "\n".join(requirements) + "\n")


if __name__ == "__main__":
    main()
