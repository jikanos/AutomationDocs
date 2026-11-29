"""Process local PDFs and images, publishing a result only after all pages pass."""

import argparse
import csv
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
from PIL import Image, ImageOps, UnidentifiedImageError

from yandex_ocr import MAX_FILE_SIZE, MAX_IMAGE_PIXELS, MAX_PAGES, VisionOCR, YandexRejected, YandexUnavailable


EXTENSIONS = {".pdf", ".png", ".jpg", ".jpeg", ".bmp", ".tif", ".tiff"}
VISION_IMAGE_TYPES = {'.png': 'image/png', '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg'}
VISION_LANGUAGES = {'rus': 'ru', 'eng': 'en'}
DPI = 300
MAX_RENDER_PIXELS = 30_000_000
MIN_ORIENTATION_CONFIDENCE = 15
MIN_MEAN_CONFIDENCE = 80
LOW_WORD_CONFIDENCE = 50
MAX_LOW_WORD_FRACTION = 0.20


class ReviewRequired(Exception):
    def __init__(self, reason, **details):
        super().__init__(reason)
        self.details = details


class LocalRecognitionFailed(ReviewRequired):
    pass


class LocalOrientationFailed(LocalRecognitionFailed):
    pass


class CloudRecognitionFailed(ReviewRequired):
    def __init__(self, reason, model=None, **details):
        super().__init__(reason, **details)
        self.model = model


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
        raise LocalOrientationFailed("Неоднозначное направление встроенного текста")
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
            raise LocalOrientationFailed("Не удалось уверенно определить ориентацию",
                                          orientation_confidence=round(confidence, 2) if orientation else None)

    angle_ccw = orientation["orient_deg"]
    if angle_ccw:
        image = image.rotate(angle_ccw, expand=True)

    deskew = estimate_deskew(image, dpi, engine)
    if abs(first_deskew + deskew) > 12:
        raise LocalRecognitionFailed("Слишком большой или неоднозначный наклон",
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
        raise LocalRecognitionFailed("На непустой странице не найден читаемый текст")
    mean_confidence = engine.MeanTextConf()
    low_fraction = sum(word[2] < LOW_WORD_CONFIDENCE for word in words) / len(words)
    if mean_confidence < MIN_MEAN_CONFIDENCE or low_fraction > MAX_LOW_WORD_FRACTION:
        raise LocalRecognitionFailed("Низкая уверенность распознавания", mean_confidence=mean_confidence,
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


def read_image_frame(source_image, index):
    source_image.seek(index)
    oriented = ImageOps.exif_transpose(source_image).convert("RGBA")
    background = Image.new("RGBA", oriented.size, "white")
    return Image.alpha_composite(background, oriented).convert("RGB")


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
        image = read_image_frame(source_image, index)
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


def pdf_text_tokens(text):
    # PDF text extraction may return a soft hyphen for a visible hyphen glyph.
    return Counter(text.replace('\u00ad', '-').casefold().split())


def validate_pdf(path, pages):
    with pdf.open(path) as document:
        if len(document) != len(pages):
            raise RuntimeError("Проверка PDF обнаружила несоответствие числа страниц")
        for page, result in zip(document, pages, strict=True):
            expected = pdf_text_tokens(result['text'])
            if not expected:
                continue
            extracted = pdf_text_tokens(page.get_text())
            if sum((expected & extracted).values()) / expected.total() < 0.95:
                raise LocalRecognitionFailed("Проверка PDF выявила потерю текста", page=page.number + 1)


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
        error_class = type(error) if isinstance(error, LocalRecognitionFailed) else ReviewRequired
        raise error_class(str(error), **details) from error


def cloud_image_input(source_image, count):
    if count > MAX_PAGES:
        raise YandexRejected('Файл превышает лимит Vision OCR в 200 страниц')
    first = read_image_frame(source_image, 0)
    if count == 1:
        if first.width * first.height > MAX_IMAGE_PIXELS:
            raise YandexRejected('Изображение превышает лимит Vision OCR в 20 мегапикселей')
        buffer = io.BytesIO()
        first.save(buffer, format='PNG')
        return buffer.getvalue(), 'image/png'
    with pdf.open() as document:
        add_scan_page(document, first, DPI, [], None)
        for index in range(1, count):
            add_scan_page(document, read_image_frame(source_image, index), DPI, [], None)
        return document.tobytes(garbage=3, deflate=True, no_new_id=True), 'application/pdf'


def is_blank_cloud_scan(image):
    histogram = image.convert('L').histogram()
    pixels = image.width * image.height
    # Allow isolated scanner specks when Vision OCR returned no text.
    return (sum(histogram[:190]) * 100_000 <= pixels
            and sum(histogram[:240]) * 10_000 <= pixels)


def cloud_text_and_lines(annotation):
    lines = [line for block in annotation.get('blocks', []) for line in block.get('lines', [])]
    text = annotation.get('fullText') or annotation.get('full_text') or '\n'.join(
        line.get('text', '') or ' '.join(word['text'] for word in line.get('words', [])) for line in lines
    )
    return text.strip(), lines


def cloud_page(annotation, image, model, *, allow_empty=False):
    text, lines = cloud_text_and_lines(annotation)
    details = dict(method='ocr', engine='Yandex Vision OCR', model=model, text=text, rotation_clockwise=0)
    if model == 'table':
        details['tables'] = annotation.get('tables', [])
    if not text:
        if allow_empty:
            return [], dict(details, method='ocr_no_text')
        if is_blank_cloud_scan(image):
            return [], dict(details, method='blank', text='')
        raise CloudRecognitionFailed('Vision OCR не нашёл читаемый текст на непустой странице')

    scale_x = image.width / int(annotation['width'])
    scale_y = image.height / int(annotation['height'])
    words = []
    for line in lines:
        for word in line.get('words', []):
            value = word['text'].strip()
            if not value:
                continue
            box = word.get('boundingBox') or word.get('bounding_box')
            if not box or not box.get('vertices'):
                raise CloudRecognitionFailed('Vision OCR не вернул координаты слова')
            vertices = box['vertices']
            x = [float(vertex.get('x', 0)) * scale_x for vertex in vertices]
            y = [float(vertex.get('y', 0)) * scale_y for vertex in vertices]
            words.append((value, (min(x), min(y), max(x) - min(x), max(y) - min(y)), None))
    if not words:
        raise CloudRecognitionFailed('Vision OCR не вернул координаты слов')
    return words, details


def rotate_ocr_point(x, y, width, height, clockwise):
    if clockwise == 90:
        return height - y, x
    if clockwise == 180:
        return width - x, height - y
    if clockwise == 270:
        return y, width - x
    return x, y


def rotate_ocr_box(item, width, height, clockwise):
    field = 'boundingBox' if 'boundingBox' in item else 'bounding_box'
    box = item.get(field)
    if not box or not box.get('vertices'):
        return item
    vertices = []
    for vertex in box['vertices']:
        x, y = rotate_ocr_point(int(vertex.get('x', 0)), int(vertex.get('y', 0)), width, height, clockwise)
        vertices.append(dict(vertex, x=str(x), y=str(y)))
    return dict(item, **{field: dict(box, vertices=vertices)})


def orient_cloud_page(annotation, image, words, details):
    clockwise = {'ANGLE_0': 0, 'ANGLE_90': 270, 'ANGLE_180': 180, 'ANGLE_270': 90}[
        annotation.get('rotate') or 'ANGLE_0']
    details['rotation_clockwise'] = clockwise
    if clockwise:
        operation = {90: Image.Transpose.ROTATE_270, 180: Image.Transpose.ROTATE_180,
                     270: Image.Transpose.ROTATE_90}[clockwise]
        rotated = []
        for word, (x, y, width, height), confidence in words:
            x0, y0 = rotate_ocr_point(x, y, *image.size, clockwise)
            x1, y1 = rotate_ocr_point(x + width, y + height, *image.size, clockwise)
            rotated.append((word, (min(x0, x1), min(y0, y1), abs(x1 - x0), abs(y1 - y0)), confidence))
        image, words = image.transpose(operation), rotated

    if details.get('tables'):
        width, height = int(annotation['width']), int(annotation['height'])
        if clockwise:
            tables = []
            for table in details['tables']:
                result = rotate_ocr_box(table, width, height, clockwise)
                if 'cells' in table:
                    result = dict(result, cells=[rotate_ocr_box(cell, width, height, clockwise)
                                                for cell in table['cells']])
                tables.append(result)
            details['tables'] = tables
        details['width'], details['height'] = (height, width) if clockwise in (90, 270) else (width, height)
    return image, words


def build_cloud_result(source, staging, metadata, font, cloud, local_error, expected_sha=None,
                       response_directory=None, model='page'):
    digest = local_error.details['source_sha256']
    if expected_sha is not None and digest != expected_sha:
        raise OSError('SHA-256 оригинала отличается от данных Приёмщика')
    with source.open('rb') as file:
        content = file.read(MAX_FILE_SIZE + 1)
        if len(content) > MAX_FILE_SIZE:
            file.seek(0)
            current_sha = hashlib.file_digest(file, 'sha256').hexdigest()
        else:
            current_sha = hashlib.sha256(content).hexdigest()
    if current_sha != digest:
        raise OSError('Исходный файл изменился до отправки в Vision OCR')
    if len(content) > MAX_FILE_SIZE:
        raise ReviewRequired('Файл превышает лимит Vision OCR в 10 МБ', **local_error.details)

    suffix = source.suffix.lower()
    is_pdf = suffix == '.pdf'
    original = pdf.open(stream=content, filetype='pdf') if is_pdf else Image.open(io.BytesIO(content))
    languages = [VISION_LANGUAGES[language] for language in metadata['languages']]
    page_number = None
    try:
        with original, pdf.open() as output:
            count = len(original) if is_pdf else getattr(original, 'n_frames', 1)
            if is_pdf:
                payload, mime_type = content, 'application/pdf'
            elif count == 1 and suffix in VISION_IMAGE_TYPES:
                if original.width * original.height > MAX_IMAGE_PIXELS:
                    raise YandexRejected('Изображение превышает лимит Vision OCR в 20 мегапикселей')
                payload, mime_type = content, VISION_IMAGE_TYPES[suffix]
            else:
                payload, mime_type = cloud_image_input(original, count)
            annotations = cloud.recognize(payload, mime_type, count, languages, model=model)
            allow_empty = any(cloud_text_and_lines(annotation)[0] for annotation in annotations)
            if response_directory is not None:
                response_directory.mkdir(exist_ok=True)
                write_diagnostic(response_directory / 'yandex-response.json', annotations)
            pages = []
            for index, annotation in enumerate(annotations):
                page_number = index + 1
                if is_pdf:
                    image, dpi = render_scan(original[index])
                else:
                    image, dpi = read_image_frame(original, index), DPI
                words, details = cloud_page(annotation, image, model, allow_empty=allow_empty)
                image, words = orient_cloud_page(annotation, image, words, details)
                try:
                    add_scan_page(output, image, dpi, words, font)
                except ReviewRequired as error:
                    raise CloudRecognitionFailed(str(error)) from error
                pages.append(dict(page=page_number, **details))
            page_number = None
            pdf_path = staging / 'searchable.pdf'
            output.subset_fonts()
            output.save(pdf_path, garbage=3, deflate=True)
    except YandexRejected as error:
        raise ReviewRequired(str(error), **local_error.details) from error
    except CloudRecognitionFailed as error:
        details = dict(source_sha256=digest, page=page_number) | error.details
        raise CloudRecognitionFailed(str(error), model=model, **details) from error
    except ReviewRequired as error:
        details = dict(source_sha256=digest, page=page_number) | error.details
        raise ReviewRequired(str(error), **details) from error
    except (KeyError, TypeError, ZeroDivisionError, ValueError) as error:
        raise YandexUnavailable('Не удалось обработать координаты Vision OCR') from error

    with source.open('rb') as file:
        if hashlib.file_digest(file, 'sha256').hexdigest() != digest:
            raise OSError('Исходный файл изменился во время распознавания Vision OCR')
    return dict(schema_version=1, source=source.name, source_sha256=digest, page_count=len(pages),
                pages=pages, engine='Yandex Vision OCR', model=model, languages=languages,
                local_failure=dict(page=local_error.details.get('page'), reason=str(local_error)))


def build_with_fallback(source, staging, metadata, recognize, font, cloud=None, expected_sha=None,
                        response_directory=None, model='page'):
    try:
        return build_result(source, staging, metadata, recognize, font)
    except LocalRecognitionFailed as error:
        if cloud is None:
            raise
        return build_cloud_result(source, staging, metadata, font, cloud, error, expected_sha, response_directory, model)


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


def ocr_directory(directory):
    result_dir = directory / "ocr_data"
    result_dir.mkdir(exist_ok=True)
    if result_dir.resolve() != directory.resolve() / "ocr_data":
        raise OSError("Папка ocr_data перенаправлена в другое место")
    return result_dir


def begin_revision(directory, occupied, attempt):
    result_dir = ocr_directory(directory)
    numbered = (int(path.name) for path in result_dir.iterdir()
                if path.name.isascii() and path.name.isdecimal())
    revision = max(max(numbered, default=0), max(occupied, default=0)) + 1
    while True:
        destination = result_dir / str(revision)
        try:
            destination.mkdir()
        except FileExistsError:
            revision += 1
        else:
            break
    write_diagnostic(destination / 'attempt.json', dict(attempt, status='processing', revision=revision))
    return revision, destination


def finish_revision(destination, revision, attempt):
    write_diagnostic(destination / 'attempt.json', dict(attempt, revision=revision))


def publish_file(staging, destination, revision, manifest):
    destination.mkdir(exist_ok=True)
    write_json(staging / 'pages.json', dict(manifest, revision=revision))
    (staging / 'searchable.pdf').replace(destination / 'searchable.pdf')
    (staging / 'pages.json').replace(destination / 'pages.json')


def run_file(source, output_dir, engine_metadata, recognize, font, cloud=None):
    local_error = None
    occupied = legacy_revisions(output_dir, [source.name])
    for model in (None, 'page', 'table') if cloud else (None,):
        context = {'source': source.name, 'engine': 'Yandex Vision OCR' if model else 'Tesseract'}
        if model:
            context['model'] = model
        try:
            revision, destination = begin_revision(output_dir, occupied, context)
            try:
                with staging_directory(destination) as staging:
                    if model:
                        manifest = build_cloud_result(source, staging, engine_metadata, font, cloud, local_error,
                                                      response_directory=destination, model=model)
                    else:
                        manifest = build_result(source, staging, engine_metadata, recognize, font)
                    publish_file(staging, destination, revision, manifest)
            except ReviewRequired as error:
                cause = error.__cause__
                status = ('temporary_error' if isinstance(cause, OSError) and not isinstance(cause, UnidentifiedImageError)
                          else 'needs_review')
                finish_revision(destination, revision, dict(context, status=status, reason=str(error), **error.details))
                print(f"{source.name}: {status}, ревизия {revision}. {error}")
                if cloud and not model and isinstance(error, LocalRecognitionFailed):
                    local_error = error
                    continue
                if model == 'page' and isinstance(error, CloudRecognitionFailed):
                    continue
                return None
            except (OSError, ValueError, RuntimeError) as error:
                finish_revision(destination, revision, dict(context, status='temporary_error', reason=str(error)))
                print(f"Ошибка обработки: {source.name}, ревизия {revision}. {error}", file=sys.stderr)
                return None
            finish_revision(destination, revision, dict(context, status='succeeded'))
        except OSError as error:
            print(f"Ошибка обработки: {source.name}. {error}", file=sys.stderr)
            return None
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
    parser.add_argument("--yandex-fallback", action="store_true", help="передать весь файл в Vision OCR при отказе Tesseract")
    args = parser.parse_args()
    try:
        cloud = VisionOCR.from_configuration() if args.yandex_fallback else None
    except ValueError as error:
        parser.error(str(error))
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
        success = [run_file(source, args.output or source.parent, metadata, recognize, font, cloud)
                   for source in sources]
    return 0 if all(success) else 2


if __name__ == "__main__":
    raise SystemExit(main())
