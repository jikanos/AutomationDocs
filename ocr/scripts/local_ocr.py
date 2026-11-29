"""Process local PDFs and images, publishing a result only after all pages pass."""

import argparse
import csv
import errno
import hashlib
import io
import json
import math
import os
import shutil
import sys
from collections import Counter
from contextlib import contextmanager
from functools import partial
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import uuid4

import pymupdf as pdf
import tesserocr
from PIL import Image, ImageOps


EXTENSIONS = {".pdf", ".png", ".jpg", ".jpeg", ".bmp", ".tif", ".tiff"}
DPI = 300
MAX_RENDER_PIXELS = 30_000_000
MIN_ORIENTATION_CONFIDENCE = 15
MIN_MEAN_CONFIDENCE = 80
LOW_WORD_CONFIDENCE = 50
MAX_LOW_WORD_FRACTION = 0.20
MAX_REVISION = 100


class ReviewRequired(Exception):
    def __init__(self, reason, **details):
        super().__init__(reason)
        self.details = details


class RevisionLimitReached(ReviewRequired):
    pass


def write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def write_diagnostic(path, data):
    with NamedTemporaryFile(dir=path.parent, delete=False) as file:
        temporary = Path(file.name)
    try:
        write_json(temporary, data)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def read_native_text(page):
    votes = Counter()
    text_parts = []
    # Plain text and line directions come from the same layout, without decoding images.
    for block in page.get_text("dict", flags=pdf.TEXTFLAGS_TEXT)["blocks"]:
        for line in block.get("lines", []):
            text = "".join(span["text"] for span in line["spans"]).strip()
            if not text:
                continue
            text_parts.append(text)
            x, y = line["dir"]
            angle = math.degrees(math.atan2(y, x)) + page.rotation
            nearest = round(angle / 90) * 90
            direction = nearest % 360 if abs(angle - nearest) <= 8 else None
            votes[direction] += sum(character.isalnum() for character in text)

    text = "\n".join(text_parts)
    if not votes.total():
        return None
    if votes.total() < 24 and any(pdf.Rect(image["bbox"]).get_area() >= page.rect.get_area() * 0.8
                                  for image in page.get_image_info()):
        return None
    if text.count("\ufffd") / len(text) > 0.02 or any("\ue000" <= char <= "\uf8ff" for char in text):
        return None
    direction, weight = votes.most_common(1)[0]
    if direction is None or weight / votes.total() < 0.75:
        raise ReviewRequired("Неоднозначное направление встроенного текста")
    return text, (-direction) % 360


def render_scan(page):
    max_scale = math.sqrt(MAX_RENDER_PIXELS / page.rect.get_area())
    dpi = min(DPI, int(72 * max_scale))
    if dpi < 150:
        raise ReviewRequired("Размер страницы не позволяет получить читаемое изображение")
    pixmap = page.get_pixmap(dpi=dpi, colorspace=pdf.csRGB, alpha=False)
    return Image.frombytes("RGB", (pixmap.width, pixmap.height), pixmap.samples), dpi


def is_blank(image):
    darkest, lightest = image.convert("L").getextrema()
    return darkest >= 240 and lightest - darkest <= 8


def text_rows(engine):
    fields = "level page_num block_num par_num line_num word_num left top width height conf text".split()
    rows = csv.DictReader(io.StringIO(engine.GetTSVText(0)), fieldnames=fields,
                          delimiter="\t", quoting=csv.QUOTE_NONE)
    lines = {}
    words = []
    for row in rows:
        text = (row.get("text") or "").strip()
        if row["level"] != "5" or not text:
            continue
        key = (row["block_num"], row["par_num"], row["line_num"])
        lines.setdefault(key, []).append(text)
        box = tuple(int(row[field]) for field in ("left", "top", "width", "height"))
        words.append((text, box, float(row["conf"])))
    return "\n".join(" ".join(line) for line in lines.values()), words


def detect_orientation(image, dpi, orientation_engine):
    orientation_engine.SetImage(image)
    orientation_engine.SetSourceResolution(dpi)
    return orientation_engine.DetectOrientationScript()


def estimate_deskew(image, dpi, engine):
    engine.SetImage(image)
    engine.SetSourceResolution(dpi)
    layout = engine.AnalyseLayout()
    angle = math.degrees(layout.Orientation()[3]) if layout else 0.0
    return angle if abs(angle) >= 0.3 else 0.0


def rotate_skew(image, angle):
    return image.rotate(angle, resample=Image.Resampling.BICUBIC, expand=True, fillcolor="white")


def prepare_scan(image, dpi, engine, orientation_engine):
    orientation = detect_orientation(image, dpi, orientation_engine)
    confidence = orientation["orient_conf"] if orientation else 0
    first_deskew = 0.0
    if confidence < MIN_ORIENTATION_CONFIDENCE:
        first_deskew = estimate_deskew(image, dpi, engine)
        if 0 < abs(first_deskew) <= 12:
            image = rotate_skew(image, first_deskew)
            orientation = detect_orientation(image, dpi, orientation_engine)
            confidence = orientation["orient_conf"] if orientation else 0
        if confidence < MIN_ORIENTATION_CONFIDENCE:
            raise ReviewRequired("Не удалось уверенно определить ориентацию",
                                 orientation_confidence=round(confidence, 2) if orientation else None)

    angle_ccw = orientation["orient_deg"]
    if angle_ccw:
        image = image.rotate(angle_ccw, expand=True)

    deskew = estimate_deskew(image, dpi, engine)
    if abs(first_deskew + deskew) > 12:
        raise ReviewRequired("Слишком большой или неоднозначный наклон",
                             estimated_deskew_ccw=round(first_deskew + deskew, 2))
    if deskew:
        image = rotate_skew(image, deskew)
        engine.SetImage(image)
        engine.SetSourceResolution(dpi)

    return image, dict(rotation_clockwise=(-angle_ccw) % 360,
                       deskew_counterclockwise=round(first_deskew + deskew, 2),
                       orientation_confidence=round(confidence, 2))


def recognize_scan(image, dpi, engine, orientation_engine, layout_engine=None):
    if layout_engine is None:
        layout_engine = engine
    image, geometry = prepare_scan(image, dpi, layout_engine, orientation_engine)
    if layout_engine is not engine:
        engine.SetImage(image)
        engine.SetSourceResolution(dpi)
    engine.Recognize()
    text, words = text_rows(engine)
    if not words or not any(character.isalnum() for character in text):
        raise ReviewRequired("На непустой странице не найден читаемый текст")
    mean_confidence = engine.MeanTextConf()
    low_fraction = sum(word[2] < LOW_WORD_CONFIDENCE for word in words) / len(words)
    if mean_confidence < MIN_MEAN_CONFIDENCE or low_fraction > MAX_LOW_WORD_FRACTION:
        raise ReviewRequired("Низкая уверенность распознавания", mean_confidence=mean_confidence,
                             low_confidence_fraction=round(low_fraction, 3))

    details = dict(method="ocr", text=text, mean_confidence=mean_confidence, **geometry)
    return image, words, details


def add_scan_page(output, image, dpi, words, font):
    scale = 72 / dpi
    page = output.new_page(width=image.width * scale, height=image.height * scale)
    stream = io.BytesIO()
    image.save(stream, format="PNG")
    page.insert_image(page.rect, stream=stream.getvalue())
    if not words:
        return

    font_name = "OCRText"
    page.insert_font(fontname=font_name, fontbuffer=font.buffer)
    layer = page.new_shape()
    for word, (left, top, width, height), _ in words:
        size = height * scale / (font.ascender - font.descender)
        word_width = font.text_length(word, fontsize=size)
        if word_width <= 0 or width <= 0:
            raise ReviewRequired("Не удалось разместить слово в текстовом слое")
        origin = pdf.Point(left * scale, top * scale + size * font.ascender)
        stretch = pdf.Matrix(width * scale / word_width, 1)
        # Keep the OCR word boundary even when adjacent word boxes almost touch.
        layer.insert_text(origin, word + " ", fontname=font_name, fontsize=size, render_mode=3,
                          morph=(origin, stretch))
    layer.commit()


def process_page(output, source_pdf, source_image, index, recognize, font):
    if source_pdf is not None:
        page = source_pdf[index]
        native = read_native_text(page)
        if native:
            text, rotation = native
            output.insert_pdf(source_pdf, from_page=index, to_page=index)
            output[-1].set_rotation((page.rotation + rotation) % 360)
            return dict(method="embedded_text", text=text, rotation_clockwise=rotation)
        image, dpi = render_scan(page)
    else:
        source_image.seek(index)
        oriented = ImageOps.exif_transpose(source_image).convert("RGBA")
        background = Image.new("RGBA", oriented.size, "white")
        image = Image.alpha_composite(background, oriented).convert("RGB")
        dpi = DPI

    if is_blank(image):
        if source_pdf is None:
            add_scan_page(output, image, dpi, [], font)
        else:
            output.insert_pdf(source_pdf, from_page=index, to_page=index)
        return dict(method="blank", text="", rotation_clockwise=0)

    image, words, result = recognize(image, dpi)
    add_scan_page(output, image, dpi, words, font)
    return result


def validate_pdf(path, pages):
    with pdf.open(path) as document:
        if len(document) != len(pages):
            raise RuntimeError("Проверка PDF обнаружила несоответствие числа страниц")
        for page, result in zip(document, pages, strict=True):
            expected = Counter(word.casefold() for word in result["text"].split())
            if not expected:
                continue
            extracted = Counter(word.casefold() for word in page.get_text().split())
            if sum((expected & extracted).values()) / expected.total() < 0.95:
                raise ReviewRequired("Проверка PDF выявила потерю текста", page=page.number + 1)


def build_result(source, staging, engine_metadata, recognize, font):
    page_number = None
    digest = None
    try:
        with source.open("rb") as file:
            digest = hashlib.file_digest(file, "sha256").hexdigest()

        with pdf.open() as output:
            if source.suffix.lower() == ".pdf":
                source_pdf = pdf.open(source)
                source_image = None
                input_context = source_pdf
            else:
                source_pdf = None
                source_image = Image.open(source)
                input_context = source_image

            with input_context:
                if source_pdf is not None and source_pdf.needs_pass:
                    raise ReviewRequired("PDF защищён паролем")
                count = len(source_pdf) if source_pdf is not None else getattr(source_image, "n_frames", 1)
                if not count:
                    raise ReviewRequired("В файле нет страниц")

                pages = []
                for page_number in range(1, count + 1):
                    result = process_page(output, source_pdf, source_image, page_number - 1, recognize, font)
                    pages.append({"page": page_number, **result})

            page_number = None
            pdf_path = staging / "searchable.pdf"
            unchanged_pdf = source_pdf is not None and all(
                page["method"] != "ocr" and page["rotation_clockwise"] == 0 for page in pages
            )
            if unchanged_pdf:
                shutil.copyfile(source, pdf_path)
            else:
                output.subset_fonts()
                output.save(pdf_path, garbage=3, deflate=True)

        validate_pdf(pdf_path, pages)
        with source.open("rb") as file:
            if hashlib.file_digest(file, "sha256").hexdigest() != digest:
                raise ReviewRequired("Исходный файл изменился во время обработки")
        return dict(schema_version=1, source=source.name, source_sha256=digest,
                    page_count=len(pages), pages=pages, **engine_metadata)
    except (ReviewRequired, OSError, RuntimeError, ValueError, Image.DecompressionBombError) as error:
        details = error.details if isinstance(error, ReviewRequired) else {}
        details = dict(page=page_number, source_sha256=digest) | details
        raise ReviewRequired(str(error), **details) from error


def legacy_revisions(directory, filenames):
    occupied = set()
    for filename in filenames:
        legacy = directory / f"{filename}.ocr"
        if not legacy.is_dir():
            continue
        occupied.add(1)
        for entry in legacy.iterdir():
            number = entry.name.removeprefix("rev-")
            if number != entry.name and number.isascii() and number.isdecimal():
                occupied.add(int(number))
    return occupied


@contextmanager
def staging_directory(directory):
    directory = directory.resolve()
    staging = directory / f".ocr-{uuid4().hex}"
    staging.mkdir()
    try:
        yield staging
    finally:
        if staging.is_dir() and staging.resolve().parent == directory:
            shutil.rmtree(staging)


def publish_revision(staging, directory, manifests, occupied):
    result_dir = directory / "ocr_data"
    result_dir.mkdir(exist_ok=True)
    if result_dir.resolve() != directory.resolve() / "ocr_data":
        raise OSError("Папка ocr_data перенаправлена в другое место")
    for revision in range(1, MAX_REVISION + 1):
        destination = result_dir / str(revision)
        if revision in occupied or destination.exists() or destination.is_symlink():
            continue
        for subdirectory, manifest in manifests:
            write_json(staging / subdirectory / "pages.json", dict(manifest, revision=revision))
        try:
            staging.rename(destination)
        except OSError as error:
            if error.errno not in (errno.EEXIST, errno.ENOTEMPTY):
                raise
            # Another process can publish the same revision while this one is being prepared.
        else:
            return revision, destination
    raise RevisionLimitReached(f"В ocr_data заняты все номера ревизий от 1 до {MAX_REVISION}")


def run_file(source, output_dir, engine_metadata, recognize, font):
    diagnostic = output_dir / f"{source.name}.review.json"
    manifest = None
    try:
        with staging_directory(output_dir) as staging:
            manifest = build_result(source, staging, engine_metadata, recognize, font)
            occupied = legacy_revisions(output_dir, [source.name])
            revision, destination = publish_revision(staging, output_dir, [(Path("."), manifest)], occupied)
    except ReviewRequired as error:
        details = dict(page=None, source_sha256=manifest["source_sha256"] if manifest else None) | error.details
        write_diagnostic(diagnostic, dict(status="review_required", source=str(source),
                                         reason=str(error), **details))
        page = details["page"]
        label = f", страница {page}" if page else ""
        print(f"Требуется проверка: {source.name}{label}. {error}. Диагностика: {diagnostic}")
        return None

    diagnostic.unlink(missing_ok=True)
    print(f"Готово, ревизия {revision}: {destination}")
    return destination


def parse_inputs(parser, paths, output_dir):
    files = []
    for path in paths:
        if path.is_dir():
            files.extend(sorted(entry for entry in path.iterdir()
                                if entry.is_file() and entry.suffix.lower() in EXTENSIONS))
        elif path.is_file() and path.suffix.lower() in EXTENSIONS:
            files.append(path)
        else:
            parser.error(f"Файл или формат недоступен: {path}")
    files = list(dict.fromkeys(path.resolve() for path in files))
    if not files:
        parser.error("Нет файлов для обработки")
    if output_dir is not None and len({path.name.casefold() for path in files}) != len(files):
        parser.error("Одинаковые имена файлов из разных папок. Запустите их с разными папками результатов.")
    return files


def ocr_font():
    arial = Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts" / "arial.ttf"
    return pdf.Font(fontfile=str(arial)) if arial.is_file() else pdf.Font("cjk")


def tesseract_metadata(language):
    return dict(engine="Tesseract", engine_version=tesserocr.tesseract_version().splitlines()[0],
                languages=language.split("+"))


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("inputs", type=Path, nargs="+", help="файлы или папки с файлами")
    parser.add_argument("--output", type=Path, help="папка результатов (по умолчанию рядом с оригиналом)")
    parser.add_argument("--tessdata", type=Path, default=Path(os.environ.get("TESSDATA_PREFIX") or "tessdata"),
                        help="папка с моделями Tesseract")
    parser.add_argument("--language", choices=("rus+eng", "rus", "eng"), default="rus+eng")
    args = parser.parse_args()
    sources = parse_inputs(parser, args.inputs, args.output)
    missing = [name for name in [*args.language.split("+"), "osd"]
               if not (args.tessdata / f"{name}.traineddata").is_file()]
    if missing:
        parser.error(f"В {args.tessdata} отсутствуют языковые модели: {', '.join(missing)}")

    if args.output is not None:
        args.output.mkdir(parents=True, exist_ok=True)
    font = ocr_font()
    models = str(args.tessdata.resolve())
    with (tesserocr.PyTessBaseAPI(path=models, lang=args.language, psm=tesserocr.PSM.AUTO) as engine,
          tesserocr.PyTessBaseAPI(path=models, lang="osd", psm=tesserocr.PSM.OSD_ONLY) as orientation):
        recognize = partial(recognize_scan, engine=engine, orientation_engine=orientation)
        metadata = tesseract_metadata(args.language)
        success = [run_file(source, args.output or source.parent, metadata, recognize, font)
                   for source in sources]
    return 0 if all(success) else 2


if __name__ == "__main__":
    raise SystemExit(main())
