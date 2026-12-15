"""Build the Gmail receiver deployment archive without local settings or test files."""

import argparse
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    args = parser.parse_args()
    root = Path(__file__).resolve().parent
    modules = ("__init__", "diagnostics", "filters", "gmail", "object_storage",
               "ocr_queue", "pipeline", "storedoc")
    files = ["receiver.py", "requirements.txt", "RootCA.pem"]
    files.extend(f"receiver_core/{module}.py" for module in modules)
    contents = [(name, (root / name).read_bytes()) for name in files]
    with ZipFile(args.archive, "x", ZIP_DEFLATED) as archive:
        for name, data in contents:
            archive.writestr(name, data)


if __name__ == "__main__":
    main()
