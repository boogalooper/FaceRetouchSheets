"""Export full-resolution face and neck crops into retouch sheets."""
import io
import math
import os
import tempfile
from dataclasses import dataclass, field, replace
from pathlib import Path
from urllib.parse import quote

import numpy as np
from PIL import Image, ImageCms, ImageOps

OUTPUT = "_face_retouch"
LIMIT = 12000
SHEET_FORMATS = ("jpg", "tif")
DEFAULT_SHEET_FORMAT = "jpg"
NECK_MARGIN = 0.85
TOP_MARGIN = 0.20
CROP_MODES = ("faces", "group")
DETECTOR_THRESHOLD = 0.45
DETECTION_TILE = 1400
MIN_FACE_SIZE = 35
GAP = 16
EXTENSIONS = {".psd", ".tif", ".tiff", ".jpg", ".jpeg"}
SRGB = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB"))


@dataclass
class Patch:
    path: str
    image_size: tuple
    rect: tuple
    number: int
    file: Path
    x: int = 0
    y: int = 0

    @property
    def size(self):
        x1, y1, x2, y2 = self.rect
        return x2 - x1, y2 - y1


@dataclass
class Shelf:
    y: int
    height: int
    next_x: int = 0


@dataclass
class Sheet:
    shelves: list = field(default_factory=list)
    patches: list = field(default_factory=list)
    width: int = 0
    height: int = 0

    def add(self, patch, shelf):
        width, height = patch.size
        patch.x, patch.y = shelf.next_x, shelf.y
        shelf.next_x += width + GAP
        self.width = max(self.width, patch.x + width)
        self.height = max(self.height, patch.y + height)
        self.patches.append(patch)


def read_image(path):
    if path.suffix.lower() == ".psd":
        try:
            from psd_tools import PSDImage
            from psd_tools.constants import Resource
        except ImportError as exc:
            raise ValueError("Для PSD установите psd-tools в окружение программы.") from exc

        psd = PSDImage.open(path)
        if psd.depth not in (8, 16):
            raise ValueError("PSD: поддерживаются 8 и 16 бит/канал.")
        if not psd.has_preview():
            raise ValueError("PSD: сохраните файл с максимальной совместимостью, чтобы записать композит.")
        image = psd.topil(apply_icc=False)
        profile = psd.image_resources.get_data(Resource.ICC_PROFILE)
        if image is None or image.size != psd.size:
            raise ValueError("PSD: full-size composite unavailable")
    else:
        with Image.open(path) as source:
            if getattr(source, "n_frames", 1) != 1:
                raise ValueError("multi-page TIFF is unsupported")
            profile = source.info.get("icc_profile")
            image = ImageOps.exif_transpose(source)
    if image.mode not in ("RGB", "RGBA"):
        raise ValueError(f"expected RGB document, got {image.mode}")
    if image.mode == "RGBA" and image.getchannel("A").getextrema()[0] != 255:
        raise ValueError("transparent composite: provide a visible opaque background")
    image = image.convert("RGB")
    if profile:
        image = ImageCms.profileToProfile(
            image, ImageCms.ImageCmsProfile(io.BytesIO(profile)), SRGB,
            renderingIntent=ImageCms.Intent.RELATIVE_COLORIMETRIC, outputMode="RGB",
        )
    return image


def tile_starts(length, tile):
    if length <= tile:
        return [0]
    count = math.ceil((length - tile) / (tile * 0.72)) + 1
    return [round(i * (length - tile) / (count - 1)) for i in range(count)]


def intersection(a, b):
    return max(0, min(a[2], b[2]) - max(a[0], b[0])) * max(0, min(a[3], b[3]) - max(a[1], b[1]))


def merge_overlapping(rectangles, check_cancel):
    """Merge enclosing rectangles to a fixed point; edge contact is not overlap."""
    merged = []
    for rect in rectangles:
        check_cancel()
        rect = tuple(rect)
        index = 0
        while index < len(merged):
            check_cancel()
            other = merged[index]
            if intersection(rect, other) > 0:
                rect = (min(rect[0], other[0]), min(rect[1], other[1]),
                        max(rect[2], other[2]), max(rect[3], other[3]))
                merged.pop(index)
                # The enlarged rectangle can now overlap an earlier one.
                index = 0
            else:
                index += 1
        merged.append(rect)
    return sorted(merged, key=lambda rect: (rect[1], rect[0], rect[3], rect[2]))


def duplicate(a, b):
    common = intersection(a, b)
    area_a = (a[2] - a[0]) * (a[3] - a[1])
    area_b = (b[2] - b[0]) * (b[3] - b[1])
    return common >= 0.48 * (area_a + area_b - common)


def detect_faces(image, detector, tile, check_cancel):
    bgr = np.asarray(image)[:, :, ::-1]
    width, height = image.size
    regions = [(0, 0, width, height)]
    if tile and max(width, height) > tile:
        regions.extend((x, y, min(x + tile, width), min(y + tile, height))
                       for y in tile_starts(height, tile)
                       for x in tile_starts(width, tile))
    candidates = []
    for x, y, right, bottom in regions:
        check_cancel()
        rows, _ = detector.detect(np.ascontiguousarray(bgr[y:bottom, x:right]), max_num=0)
        if rows is None:
            continue
        for a, b, c, d, score in rows:
            if not np.isfinite([a, b, c, d, score]).all() or c <= a or d <= b:
                continue
            margin = max(4, min(c - a, d - b) * 0.08)
            if ((x and a <= margin) or (y and b <= margin)
                    or (right < width and c >= right - x - margin)
                    or (bottom < height and d >= bottom - y - margin)):
                continue
            rect = (max(0, x + a), max(0, y + b), min(width, x + c), min(height, y + d))
            if rect[2] > rect[0] and rect[3] > rect[1]:
                candidates.append((float(score), rect))
    faces = []
    for _, rect in sorted(candidates, reverse=True):
        if not any(duplicate(rect, existing) for existing in faces):
            faces.append(rect)
    return sorted(faces, key=lambda rect: (rect[1], rect[0]))


def filter_small_faces(boxes, min_size):
    if len(boxes) < 2 or not min_size:
        return boxes
    areas = [(x2 - x1) * (y2 - y1) for x1, y1, x2, y2 in boxes]
    minimum = max(areas) * (min_size / 100) ** 2
    return [box for box, area in zip(boxes, areas) if area >= minimum]


def face_and_neck(box, image_size, neck, top=TOP_MARGIN):
    x1, y1, x2, y2 = box
    width, height = x2 - x1, y2 - y1
    side = max(width * 0.32, height * 0.14)
    return (
        max(0, math.floor(x1 - side)), max(0, math.floor(y1 - height * top)),
        min(image_size[0], math.ceil(x2 + side)), min(image_size[1], math.ceil(y2 + height * neck)),
    )


def _pack_shelves(patches, max_width, max_height, check_cancel):
    sheets = []
    for patch in sorted(patches, key=lambda patch: patch.size[::-1], reverse=True):
        check_cancel()
        width, height = patch.size
        options = [(max_width - shelf.next_x - width, index, shelf.y, sheet, shelf)
                   for index, sheet in enumerate(sheets) for shelf in sheet.shelves
                   if height <= shelf.height and shelf.next_x + width <= max_width]
        if options:
            *_, sheet, shelf = min(options)
        else:
            sheet = next((page for page in sheets if page.height + GAP + height <= max_height), None)
            if sheet is None:
                sheet = Sheet()
                sheets.append(sheet)
            shelf = Shelf(sheet.height + GAP if sheet.shelves else 0, height)
            sheet.shelves.append(shelf)
        sheet.add(patch, shelf)
    return sheets


def _pack_rectangles(patches, width, height, order, limit, check_cancel):
    """MaxRects without rotation; virtual trailing gap permits edge placement."""
    pages = []
    spaces = []
    if order == "area":
        key = lambda p: (p.size[0] * p.size[1], max(p.size), p.size[1])
    else:
        key = lambda p: (max(p.size), min(p.size), p.size[1])
    for original in sorted(patches, key=key, reverse=True):
        check_cancel()
        patch = replace(original)
        w, h = patch.size
        w, h = w + GAP, h + GAP
        best = None
        for page_index, free in enumerate(spaces):
            for x, y, fw, fh in free:
                if w <= fw and h <= fh:
                    score = (min(fw - w, fh - h), max(fw - w, fh - h),
                             page_index, y, x)
                    if best is None or score < best[0]:
                        best = (score, page_index, x, y)
        if best is None:
            if len(pages) >= limit:
                return None
            page_index, x, y = len(pages), 0, 0
            pages.append(Sheet())
            spaces.append([(0, 0, width + GAP, height + GAP)])
        else:
            _, page_index, x, y = best
        patch.x, patch.y = x, y
        page = pages[page_index]
        page.patches.append(patch)
        page.width = max(page.width, x + w - GAP)
        page.height = max(page.height, y + h - GAP)
        split = []
        for fx, fy, fw, fh in spaces[page_index]:
            check_cancel()
            if x >= fx + fw or x + w <= fx or y >= fy + fh or y + h <= fy:
                split.append((fx, fy, fw, fh))
                continue
            if x > fx:
                split.append((fx, fy, x - fx, fh))
            if x + w < fx + fw:
                split.append((x + w, fy, fx + fw - x - w, fh))
            if y > fy:
                split.append((fx, fy, fw, y - fy))
            if y + h < fy + fh:
                split.append((fx, y + h, fw, fy + fh - y - h))
        # Free rectangles may overlap; discard only contained/duplicate ones.
        unique = list(dict.fromkeys(split))
        free = []
        for i, (fx, fy, fw, fh) in enumerate(unique):
            check_cancel()
            if not any(i != j and ox <= fx and oy <= fy and
                       ox + ow >= fx + fw and oy + oh >= fy + fh
                       for j, (ox, oy, ow, oh) in enumerate(unique)):
                free.append((fx, fy, fw, fh))
        spaces[page_index] = free
    return pages


def _packing_score(sheets):
    areas = [sheet.width * sheet.height for sheet in sheets]
    densities = [sum(p.size[0] * p.size[1] for p in s.patches) / area
                 for s, area in zip(sheets, areas)]
    return len(sheets), sum(areas), -min(densities, default=1)


def pack(patches, max_width, max_height, check_cancel, progress=None):
    """Keep the baseline, search tighter layouts, minimize count then total area."""
    if not patches:
        return []
    if any(p.size[0] > max_width or p.size[1] > max_height for p in patches):
        raise ValueError("Фрагмент превышает максимальный размер листа.")
    best = _pack_shelves([replace(p) for p in patches], max_width, max_height, check_cancel)
    best_score = _packing_score(best)
    min_width = max(p.size[0] for p in patches)
    min_height = max(p.size[1] for p in patches)
    pixel_area = sum(p.size[0] * p.size[1] for p in patches)
    bounds = [(max_width, max_height)]
    for factor in (.95, .9, .8, .7, .6, .5, .4, .3, .2):
        w = max(min_width, round(max_width * factor))
        h = max(min_height, round(max_height * factor))
        bounds.extend(((w, max_height), (max_width, h), (w, h)))
    bounds = list(dict.fromkeys(bounds))
    best_bound = (max_width, max_height)
    tried = set()

    def try_bounds(candidates):
        nonlocal best, best_score, best_bound
        for width, height in candidates:
            check_cancel()
            if (width, height) in tried:
                continue
            tried.add((width, height))
            if width * height * len(best) < pixel_area:
                continue
            if progress:
                progress(0, 0, f"Уплотнение листов · вариант {len(tried)}")
            # Shelf layouts can outperform MaxRects for similarly sized portraits.
            candidate = _pack_shelves([replace(p) for p in patches], width, height, check_cancel)
            score = _packing_score(candidate)
            if score < best_score:
                best, best_score, best_bound = candidate, score, (width, height)
            for order in ("area", "side"):
                candidate = _pack_rectangles(patches, width, height, order, len(best), check_cancel)
                if candidate is not None:
                    score = _packing_score(candidate)
                    if score < best_score:
                        best, best_score, best_bound = candidate, score, (width, height)

    try_bounds(bounds)
    for step in (.05, .02):
        bw, bh = best_bound
        try_bounds([(min(max_width, max(min_width, round(bw * (1 + dx)))),
                     min(max_height, max(min_height, round(bh * (1 + dy)))))
                    for dx in (-step, 0, step) for dy in (-step, 0, step)])
    return best


@dataclass(frozen=True)
class RetouchOptions:
    image_format: str = DEFAULT_SHEET_FORMAT
    neck_margin: float = NECK_MARGIN
    max_width: int = LIMIT
    max_height: int = LIMIT
    top_margin: float = TOP_MARGIN
    mode: str = "faces"
    min_face_size: float = MIN_FACE_SIZE


@dataclass(frozen=True)
class RetouchSummary:
    destination: Path
    photos: int
    patches: int
    sheets: int
    no_faces: int
    overlaps: int
    errors: int


def find_sources(root, check_cancel):
    paths = []
    for directory, folders, filenames in os.walk(root, onerror=_raise_scan_error):
        check_cancel()
        folders[:] = sorted(name for name in folders
                            if name.casefold() != OUTPUT.casefold()
                            and not name.startswith(".face-retouch-"))
        paths.extend(path for name in sorted(filenames)
                     if (path := Path(directory) / name).suffix.lower() in EXTENSIONS)
    return paths


def _raise_scan_error(error):
    raise error


def scan(root, options, spool, detector, progress, check_cancel, log):
    patches = []
    report = ["file\tstatus\tfaces\tdetail"]
    counts = {status: 0 for status in ("ok", "merged", "no_faces", "error")}
    sources = find_sources(root, check_cancel)
    for index, path in enumerate(sources, 1):
        check_cancel()
        name = path.relative_to(root).as_posix()
        progress(index - 1, len(sources), f"Анализ · {name}")
        status, count, detail = "error", 0, ""
        try:
            image = read_image(path)
        except Exception as exc:
            detail = " ".join(str(exc).split())
        else:
            boxes = detect_faces(image, detector, DETECTION_TILE, check_cancel)
            detected = len(boxes)
            boxes = filter_small_faces(boxes, options.min_face_size)
            count = len(boxes)
            if detected > count:
                detail = f"Мелких лиц исключено: {detected - count}"
            rectangles = [face_and_neck(box, image.size, options.neck_margin, options.top_margin)
                          for box in boxes]
            if options.mode == "group" and rectangles:
                rectangles = [(min(rect[0] for rect in rectangles),
                               min(rect[1] for rect in rectangles),
                               max(rect[2] for rect in rectangles),
                               max(rect[3] for rect in rectangles))]
            else:
                rectangles = merge_overlapping(rectangles, check_cancel)
            combined = len(rectangles) < len(boxes)
            pending = [
                Patch(name, image.size, rect,
                      number, spool / f"{index}_{number}.tif")
                for number, rect in enumerate(rectangles, 1)
            ]
            oversized = next((patch for patch in pending if patch.size[0] > options.max_width or patch.size[1] > options.max_height), None)
            if oversized:
                width, height = oversized.size
                error = (f"Фрагмент {oversized.number}: {width} × {height}, превышен лимит "
                         f"{options.max_width} × {options.max_height} px")
                detail = f"{detail}; {error}" if detail else error
            else:
                for patch in pending:
                    check_cancel()
                    image.crop(patch.rect).save(patch.file, compression="tiff_adobe_deflate")
                patches.extend(pending)
                status = "merged" if combined else "ok" if pending else "no_faces"
                if combined:
                    merged = f"Лиц: {count}; фрагментов после объединения: {len(pending)}"
                    detail = f"{detail}; {merged}" if detail else merged
        if status != "ok":
            log(f"Листы ретуши: {name} — {status} {detail}".rstrip())
        counts[status] += 1
        report.append(f"{name}\t{status}\t{count}\t{detail}")
    return patches, report, counts, len(sources)


def write_sheets(sheets, directory, image_format, progress, check_cancel):
    manifest = ["FACE_RETOUCH_SHEETS\t1"]
    for index, sheet in enumerate(sheets, 1):
        filename = f"faces_{index:03d}.{image_format}"
        check_cancel()
        progress(index - 1, len(sheets), f"Запись · {filename}")
        with Image.new("RGB", (sheet.width, sheet.height), (112, 112, 112)) as canvas:
            for patch in sheet.patches:
                check_cancel()
                with Image.open(patch.file) as crop:
                    canvas.paste(crop, (patch.x, patch.y))
                row = (quote(patch.path, safe="/"), *patch.image_size, patch.number, *patch.rect,
                       filename, sheet.width, sheet.height, patch.x, patch.y)
                manifest.append("\t".join(str(value) for value in row))
            options = {"quality": 100, "subsampling": 0} if image_format == "jpg" else {"compression": "tiff_adobe_deflate"}
            canvas.save(directory / filename, icc_profile=SRGB.tobytes(), **options)
        progress(index, len(sheets), f"Записан {filename}")
    (directory / "face-map.tsv").write_text("\n".join(manifest) + "\n", encoding="utf-8")


def validate_destination(root):
    if not root.is_dir():
        raise ValueError("Папка фотографий не существует.")
    output = root / OUTPUT
    if output.exists() or output.is_symlink():
        raise FileExistsError(
            f"Папка {output} уже существует. Переместите её за пределы съёмки перед повторным экспортом."
        )
    return output


def validate_sheet_size(width, height):
    if not (type(width) is int and type(height) is int and
            1 <= width <= LIMIT and 1 <= height <= LIMIT):
        raise ValueError(f"Ширина и высота листа должны быть от 1 до {LIMIT} px.")


def export_retouch(root, options, detector, progress, check_cancel, log):
    if options.mode not in CROP_MODES:
        raise ValueError("Неизвестный режим выделения лиц.")
    if options.image_format not in SHEET_FORMATS:
        raise ValueError("Формат листа должен быть JPG или TIF.")
    if not 0 <= options.top_margin <= 3:
        raise ValueError("Отступ сверху должен быть от 0 до 3 высот лица.")
    if not 0 <= options.min_face_size <= 100:
        raise ValueError("Минимальный размер лица должен быть от 0 до 100%.")
    validate_sheet_size(options.max_width, options.max_height)
    output = validate_destination(root)
    with tempfile.TemporaryDirectory(prefix=".face-retouch-", dir=root) as temporary:
        staging = Path(temporary) / "output"
        staging.mkdir()
        progress(0, 0, "Поиск фотографий…")
        patches, report, counts, photo_count = scan(
            root, options, Path(temporary), detector, progress, check_cancel, log
        )
        progress(0, 0, "Раскладка фрагментов…")
        sheets = pack(patches, options.max_width, options.max_height, check_cancel, progress)
        write_sheets(sheets, staging, options.image_format, progress, check_cancel)
        (staging / "scan-report.tsv").write_text("\n".join(report) + "\n", encoding="utf-8-sig")
        check_cancel()
        validate_destination(root)
        staging.rename(output)
    return RetouchSummary(output, photo_count, len(patches), len(sheets),
                          counts["no_faces"], counts["merged"], counts["error"])
