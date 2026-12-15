"""Build three opt-in ZIPs using the original Cloud Functions allowlists."""
import subprocess
import sys
import uuid
from pathlib import Path
from zipfile import ZipFile, ZIP_DEFLATED

HERE = Path(__file__).resolve().parent
SOURCES = {
    "receiver-gmail": ("receiver", "receiver.py"),
    "ocr-storedoc": ("ocr/scripts", "storedoc_ocr.py"),
    "document-analyzer": ("analyzer", "document_analyzer.py"),
}


def build(dest):
    dest.mkdir(parents=True, exist_ok=True)
    for service, (folder, entry) in SOURCES.items():
        base = dest / f".base-{uuid.uuid4().hex}.zip"
        try:
            builder = HERE.parent / folder / "build_cloud_zip.py"
            subprocess.run([sys.executable, "-B", str(builder), str(base)], check=True)
            with ZipFile(base) as archive:
                files = {name: archive.read(name) for name in archive.namelist()}
        finally:
            base.unlink(missing_ok=True)
        files[entry] += (
            f"\nfrom ad_metrics import instrument as _instrument\n"
            f"handler = _instrument(handler, {service!r})\n"
        ).encode()
        files["ad_metrics.py"] = (HERE / "ad_metrics.py").read_bytes()
        files["requirements.txt"] += b"\n" + (HERE / "requirements.txt").read_bytes()
        with ZipFile(dest / (service + ".zip"), "x", ZIP_DEFLATED) as out:
            for name, data in files.items():
                out.writestr(name, data)


if __name__ == "__main__":
    build(Path(sys.argv[1]))
