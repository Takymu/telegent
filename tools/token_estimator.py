"""Local, dependency-free token estimates for selected documents.

The module never sends file contents anywhere and never calls a model.  Its
public functions return JSON-serializable dictionaries with metadata and token
ranges only; extracted text is deliberately not retained in the result.
"""
import codecs
import math
from pathlib import Path
import re
import unicodedata
import xml.etree.ElementTree as ET
import zipfile


__all__ = ["SCENARIO_NAMES", "estimate_file", "estimate_files"]

SCENARIO_NAMES = ("brief", "normal", "detailed")
DEFAULT_CONTEXT_WINDOW = 128000
DEFAULT_MAX_FILE_BYTES = 64 * 1024 * 1024
DEFAULT_MAX_ARCHIVE_BYTES = 64 * 1024 * 1024

TEXT_EXTENSIONS = {
    ".txt", ".text", ".md", ".markdown", ".mdown", ".rst", ".log",
    ".csv", ".tsv", ".json", ".jsonl", ".ndjson", ".xml", ".yaml",
    ".yml", ".toml", ".ini", ".cfg", ".html", ".htm", ".css", ".js",
    ".py", ".pyi", ".java", ".c", ".h", ".cpp", ".hpp", ".cc", ".cs",
    ".go", ".rs", ".rb", ".php", ".swift", ".kt", ".kts", ".sql",
    ".sh", ".bash", ".ps1", ".bat", ".lua", ".r", ".scala", ".ts",
    ".tsx", ".jsx", ".vue", ".svelte", ".tex",
}
CODE_EXTENSIONS = {
    ".py", ".pyi", ".java", ".c", ".h", ".cpp", ".hpp", ".cc", ".cs",
    ".go", ".rs", ".rb", ".php", ".swift", ".kt", ".kts", ".sql",
    ".sh", ".bash", ".ps1", ".bat", ".lua", ".r", ".scala", ".js",
    ".ts", ".tsx", ".jsx", ".css", ".html", ".htm", ".vue", ".svelte",
}
STRUCTURED_EXTENSIONS = {
    ".csv", ".tsv", ".json", ".jsonl", ".ndjson", ".xml", ".yaml",
    ".yml", ".toml", ".ini", ".cfg",
}
IMAGE_EXTENSIONS = {
    ".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp", ".tif", ".tiff",
    ".svg", ".emf", ".wmf",
}
TEXT_FILE_NAMES = {"license", "readme", "makefile", "dockerfile"}

_SCENARIOS = {
    "brief": {
        "label": "Краткий обзор",
        "read_fraction": (0.20, 0.50),
        "read_passes": (1.0, 1.5),
        "tool_calls": (2, 6),
        "tokens_per_tool_call": (150, 600),
        "single_exchange_tool_tokens": (200, 800),
        "compactions": (0, 1),
        "tokens_per_compaction": (1000, 4000),
        "task_overhead_tokens": (800, 2000),
        "output_tokens": (500, 1500),
    },
    "normal": {
        "label": "Обычная работа",
        "read_fraction": (0.55, 0.95),
        "read_passes": (1.5, 3.5),
        "tool_calls": (5, 15),
        "tokens_per_tool_call": (200, 800),
        "single_exchange_tool_tokens": (300, 1200),
        "compactions": (0, 2),
        "tokens_per_compaction": (1500, 5000),
        "task_overhead_tokens": (1200, 3000),
        "output_tokens": (1500, 5000),
    },
    "detailed": {
        "label": "Подробный разбор",
        "read_fraction": (0.90, 1.00),
        "read_passes": (2.5, 6.0),
        "tool_calls": (10, 30),
        "tokens_per_tool_call": (250, 1000),
        "single_exchange_tool_tokens": (400, 1600),
        "compactions": (1, 4),
        "tokens_per_compaction": (2000, 7000),
        "task_overhead_tokens": (1800, 4500),
        "output_tokens": (4000, 12000),
    },
}

_TOKEN_RE = re.compile(r"\s+|[A-Za-z0-9_]+|[^\W_]+|.", re.DOTALL)
_PAGE_RE = re.compile(rb"/Type\s*/Page(?![A-Za-z])")
_PAGES_COUNT_RE = re.compile(
    rb"/Type\s*/Pages(?![A-Za-z]).{0,1000}?/Count\s+(\d+)", re.DOTALL
)
_PDF_IMAGE_RE = re.compile(rb"/Subtype\s*/Image(?![A-Za-z])")
_NATURAL_NUMBER_RE = re.compile(r"(\d+)")


def _warning(code, message):
    return {"code": code, "message": message}


def _token_range(low, high):
    low = max(0, int(math.ceil(low)))
    high = max(low, int(math.ceil(high)))
    return {"min": low, "max": high}


def _add_ranges(*ranges):
    return {
        "min": sum(item["min"] for item in ranges),
        "max": sum(item["max"] for item in ranges),
    }


def _base_file(path, suffix, size=None):
    return {
        "path": str(path),
        "name": Path(path).name,
        "format": suffix.lstrip(".") or "unknown",
        "size_bytes": size,
        "status": "ok",
        "kind": "unknown",
        "method": "none",
        "source_tokens": {"min": 0, "max": 0},
        "image_tokens": {"min": 0, "max": 0},
        "image_count": 0,
        "warnings": [],
    }


def _error(path, suffix, code, message, size=None, kind="unknown"):
    result = _base_file(path, suffix, size)
    result.update(
        status="error",
        kind=kind,
        error={"code": code, "message": message},
        warnings=[_warning(code, message)],
    )
    return result


def _validate_positive_integer(value, name):
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(name + " должен быть положительным целым числом")


def _decode_text(raw, encoding=None):
    if encoding:
        return raw.decode(encoding, "strict"), encoding, False
    if raw.startswith(codecs.BOM_UTF32_LE) or raw.startswith(codecs.BOM_UTF32_BE):
        return raw.decode("utf-32", "strict"), "utf-32", False
    if raw.startswith(codecs.BOM_UTF16_LE) or raw.startswith(codecs.BOM_UTF16_BE):
        return raw.decode("utf-16", "strict"), "utf-16", False
    if raw.startswith(codecs.BOM_UTF8):
        return raw.decode("utf-8-sig", "strict"), "utf-8-sig", False
    try:
        return raw.decode("utf-8", "strict"), "utf-8", False
    except UnicodeDecodeError:
        try:
            return raw.decode("cp1251", "strict"), "cp1251", True
        except UnicodeDecodeError:
            raise ValueError("decode_error")


def _is_cjk(char):
    code = ord(char)
    return (
        0x3400 <= code <= 0x4DBF
        or 0x4E00 <= code <= 0x9FFF
        or 0x3040 <= code <= 0x30FF
        or 0xAC00 <= code <= 0xD7AF
        or 0xF900 <= code <= 0xFAFF
    )


def _text_tokens(text, structured=False):
    """Approximate words, Unicode scripts and punctuation instead of bytes/4."""
    low = 0.0
    high = 0.0
    for match in _TOKEN_RE.finditer(text):
        part = match.group(0)
        if part.isspace():
            if structured:
                low += 0.03 * part.count("\n")
                high += 0.25 * len(part)
            continue
        if re.fullmatch(r"[A-Za-z0-9_]+", part):
            divisor_low = 5.0 if structured else 6.0
            divisor_high = 2.5 if structured else 3.5
            low += max(1.0, len(part) / divisor_low)
            high += max(1.0, len(part) / divisor_high)
            continue
        if re.fullmatch(r"[^\W_]+", part, re.UNICODE):
            part_low = 0.0
            part_high = 0.0
            for char in part:
                if _is_cjk(char):
                    part_low += 0.7
                    part_high += 1.5
                else:
                    part_low += 1.0 / 3.0
                    part_high += 1.0 / 1.4
            low += max(1.0, part_low)
            high += max(1.0, part_high)
            continue
        category = unicodedata.category(part)
        if category.startswith("M"):
            low += 0.1
            high += 0.5
        elif ord(part) > 0xFFFF or category == "So":
            low += 0.5
            high += 2.0
        elif structured:
            low += 0.35
            high += 1.0
        else:
            low += 0.15
            high += 0.8
    return _token_range(low, high)


def _read_limited(path, maximum):
    with path.open("rb") as handle:
        raw = handle.read(maximum + 1)
    if len(raw) > maximum:
        raise OverflowError("too_large")
    return raw


def _estimate_plain(path, suffix, size, encoding, maximum):
    result = _base_file(path, suffix, size)
    structured = suffix in CODE_EXTENSIONS or suffix in STRUCTURED_EXTENSIONS
    result.update(kind="code" if structured else "text", method="unicode_heuristic")
    try:
        raw = _read_limited(path, maximum)
        text, detected_encoding, assumed = _decode_text(raw, encoding)
    except OverflowError:
        return _error(path, suffix, "too_large", "Файл превышает локальный предел чтения.", size,
                      result["kind"])
    except UnicodeDecodeError:
        return _error(path, suffix, "decode_error",
                      "Не удалось однозначно декодировать текст; содержимое не угадывается.",
                      size, result["kind"])
    except ValueError as exc:
        if str(exc) != "decode_error":
            raise
        return _error(path, suffix, "decode_error",
                      "Не удалось однозначно декодировать текст; содержимое не угадывается.",
                      size, result["kind"])
    except OSError:
        return _error(path, suffix, "read_error", "Не удалось прочитать локальный файл.",
                      size, result["kind"])
    result.update(
        encoding=detected_encoding,
        characters=len(text),
        lines=text.count("\n") + (1 if text else 0),
        source_tokens=_text_tokens(text, structured),
    )
    if assumed:
        result["status"] = "partial"
        result["warnings"].append(_warning(
            "encoding_assumed",
            "UTF-8 не распознан; использована CP1251, поэтому диапазон менее надёжен.",
        ))
    return result


def _natural_member_key(name):
    return [int(part) if part.isdigit() else part
            for part in _NATURAL_NUMBER_RE.split(name)]


def _ooxml_names(kind, names):
    if kind == "docx":
        pattern = re.compile(
            r"word/(?:document|header\d*|footer\d*|footnotes|endnotes|comments)\.xml$"
        )
    else:
        pattern = re.compile(r"ppt/(?:slides/slide\d+|notesSlides/notesSlide\d+)\.xml$")
    return sorted((name for name in names if pattern.fullmatch(name)), key=_natural_member_key)


def _xml_text(raw):
    root = ET.fromstring(raw)
    pieces = []
    for element in root.iter():
        local = element.tag.rsplit("}", 1)[-1]
        if local == "t" and element.text:
            pieces.append(element.text)
        elif local in ("p", "br", "cr"):
            pieces.append("\n")
        elif local == "tab":
            pieces.append("\t")
    return "".join(pieces)


def _estimate_ooxml(path, suffix, size, kind, maximum, archive_maximum):
    result = _base_file(path, suffix, size)
    result.update(kind=kind, method="ooxml_xml")
    text_parts = []
    image_count = 0
    xml_errors = 0
    media_root = "word/media/" if kind == "docx" else "ppt/media/"
    try:
        with zipfile.ZipFile(str(path)) as archive:
            infos = archive.infolist()
            names = [info.filename for info in infos]
            selected = set(_ooxml_names(kind, names))
            selected_infos = [info for info in infos if info.filename in selected]
            if sum(info.file_size for info in selected_infos) > archive_maximum:
                return _error(path, suffix, "archive_too_large",
                              "XML внутри документа превышает локальный предел распаковки.",
                              size, kind)
            for info in infos:
                member = info.filename.lower()
                if member.startswith(media_root) and Path(member).suffix in IMAGE_EXTENSIONS:
                    image_count += 1
            for info in selected_infos:
                try:
                    with archive.open(info) as handle:
                        raw = handle.read(archive_maximum + 1)
                    if len(raw) > archive_maximum:
                        raise OverflowError("archive_too_large")
                    text_parts.append(_xml_text(raw))
                except (ET.ParseError, RuntimeError, OSError, zipfile.BadZipFile):
                    xml_errors += 1
    except (OSError, zipfile.BadZipFile, zipfile.LargeZipFile, RuntimeError):
        return _error(path, suffix, "invalid_archive",
                      "Не удалось прочитать ZIP-структуру DOCX/PPTX.", size, kind)
    except OverflowError:
        return _error(path, suffix, "archive_too_large",
                      "XML внутри документа превышает локальный предел распаковки.",
                      size, kind)
    text = "\n".join(text_parts)
    result.update(
        characters=len(text),
        lines=text.count("\n") + (1 if text else 0),
        source_tokens=_text_tokens(text),
        image_count=image_count,
        image_tokens=_token_range(image_count * 100, image_count * 4000),
    )
    if kind == "pptx":
        result["slides"] = sum(
            1 for name in _ooxml_names(kind, names) if name.startswith("ppt/slides/")
        )
    if image_count:
        result["status"] = "partial"
        result["warnings"].append(_warning(
            "images_not_read",
            "Текст на изображениях не распознаётся; их токены зависят от модели и очень неопределённы.",
        ))
    if xml_errors or not selected_infos:
        result["status"] = "partial"
        result["warnings"].append(_warning(
            "ooxml_incomplete",
            "Прочитана только доступная XML-часть документа; полнота текста не гарантируется.",
        ))
    return result


def _estimate_pdf(path, suffix, size, maximum):
    result = _base_file(path, suffix, size)
    result.update(kind="pdf", method="pdf_metadata", status="partial")
    try:
        raw = _read_limited(path, maximum)
    except OverflowError:
        return _error(path, suffix, "too_large", "Файл превышает локальный предел чтения.", size, "pdf")
    except OSError:
        return _error(path, suffix, "read_error", "Не удалось прочитать локальный файл.", size, "pdf")
    if b"%PDF-" not in raw[:1024]:
        return _error(path, suffix, "invalid_pdf", "Файл не имеет распознаваемого PDF-заголовка.", size, "pdf")
    direct_pages = len(_PAGE_RE.findall(raw))
    tree_counts = [int(value) for value in _PAGES_COUNT_RE.findall(raw)]
    pages = direct_pages or (max(tree_counts) if tree_counts else None)
    images = len(_PDF_IMAGE_RE.findall(raw))
    if pages is None:
        text_range = _token_range(0, max(1000, size // 50))
    else:
        text_range = _token_range(0, pages * 1200)
    result.update(
        pages=pages,
        image_count=images,
        source_tokens=text_range,
        image_tokens=_token_range(images * 100, images * 4000),
        warnings=[_warning(
            "pdf_metadata_only",
            "PDF оценён только по метаданным и страницам: точный текст, сканы и векторная графика не извлекаются.",
        )],
    )
    if pages is None:
        result["warnings"].append(_warning(
            "pdf_pages_unknown",
            "Число страниц не распознано; верхняя оценка по размеру файла особенно грубая.",
        ))
    return result


def _estimate_image(path, suffix, size):
    result = _base_file(path, suffix, size)
    result.update(
        kind="image",
        method="file_metadata",
        status="partial",
        image_count=1,
        image_tokens=_token_range(100, 4000),
        warnings=[_warning(
            "image_uncertain",
            "Изображение не распознаётся локально; диапазон не является пределом для конкретной модели.",
        )],
    )
    return result


def estimate_file(path, *, encoding=None, max_file_bytes=DEFAULT_MAX_FILE_BYTES,
                  max_archive_bytes=DEFAULT_MAX_ARCHIVE_BYTES):
    """Estimate one local file without exposing its contents.

    Read/decode/format failures are returned in ``status`` and ``error`` so a
    batch can continue. Invalid library options raise ``ValueError``.
    """
    _validate_positive_integer(max_file_bytes, "max_file_bytes")
    _validate_positive_integer(max_archive_bytes, "max_archive_bytes")
    if encoding:
        try:
            codecs.lookup(encoding)
        except LookupError:
            raise ValueError("Неизвестная кодировка: " + str(encoding))
    path = Path(path)
    suffix = path.suffix.lower()
    try:
        if not path.is_file():
            return _error(path, suffix, "not_a_file", "Локальный файл не найден или не является файлом.")
        size = path.stat().st_size
        if size > max_file_bytes:
            kind = "pdf" if suffix == ".pdf" else "unknown"
            return _error(path, suffix, "too_large", "Файл превышает локальный предел чтения.", size, kind)
    except OSError:
        return _error(path, suffix, "read_error", "Не удалось получить метаданные локального файла.")
    if suffix == ".pdf":
        return _estimate_pdf(path, suffix, size, max_file_bytes)
    if suffix == ".docx":
        return _estimate_ooxml(path, suffix, size, "docx", max_file_bytes, max_archive_bytes)
    if suffix == ".pptx":
        return _estimate_ooxml(path, suffix, size, "pptx", max_file_bytes, max_archive_bytes)
    if suffix in IMAGE_EXTENSIONS:
        return _estimate_image(path, suffix, size)
    if suffix in TEXT_EXTENSIONS or (not suffix and path.name.lower() in TEXT_FILE_NAMES):
        return _estimate_plain(path, suffix, size, encoding, max_file_bytes)
    result = _base_file(path, suffix, size)
    result.update(
        status="unsupported",
        warnings=[_warning(
            "unsupported_format",
            "Формат не поддерживается локальным оценщиком; файл исключён из числовой суммы.",
        )],
    )
    return result


def _scaled(value_range, factor):
    return _token_range(value_range["min"] * factor[0], value_range["max"] * factor[1])


def _fixed_range(values):
    return {"min": int(values[0]), "max": int(values[1])}


def _multiplied(left, right):
    return _token_range(left[0] * right[0], left[1] * right[1])


def _scenario(name, source, context_window):
    config = _SCENARIOS[name]
    one_pass = _scaled(source, config["read_fraction"])
    document_total = _scaled(one_pass, config["read_passes"])
    tools = _multiplied(config["tool_calls"], config["tokens_per_tool_call"])
    compactions = _multiplied(config["compactions"], config["tokens_per_compaction"])
    overhead = _fixed_range(config["task_overhead_tokens"])
    output = _fixed_range(config["output_tokens"])
    single_tools = _fixed_range(config["single_exchange_tool_tokens"])
    single = _add_ranges(one_pass, single_tools, overhead, output)
    total = _add_ranges(document_total, tools, compactions, overhead, output)
    if single["max"] <= context_window:
        fit = "fits"
    elif single["min"] > context_window:
        fit = "exceeds"
    else:
        fit = "uncertain"
    assumptions = {
        "read_fraction": list(config["read_fraction"]),
        "read_passes_including_first": list(config["read_passes"]),
        "tool_calls": list(config["tool_calls"]),
        "tokens_per_tool_call": list(config["tokens_per_tool_call"]),
        "compactions": list(config["compactions"]),
        "tokens_per_compaction": list(config["tokens_per_compaction"]),
        "task_overhead_tokens": overhead,
        "output_tokens": output,
    }
    return {
        "label": config["label"],
        "single_context_tokens": single,
        "context_window_tokens": context_window,
        "context_fit": fit,
        "total_tokens_all_calls": total,
        "breakdown": {
            "document_input_tokens": document_total,
            "tool_tokens": tools,
            "compaction_tokens": compactions,
            "task_overhead_tokens": overhead,
            "output_tokens": output,
        },
        "assumptions": assumptions,
    }


def estimate_files(paths, *, context_window=DEFAULT_CONTEXT_WINDOW, encoding=None,
                   max_file_bytes=DEFAULT_MAX_FILE_BYTES,
                   max_archive_bytes=DEFAULT_MAX_ARCHIVE_BYTES):
    """Return a JSON-serializable batch report and three workload scenarios.

    ``single_context_tokens`` describes one model context.  The usually larger
    ``total_tokens_all_calls`` includes repeated reads, tools, compactions and
    output. Failed/unsupported files are reported but excluded from token sums.
    """
    _validate_positive_integer(context_window, "context_window")
    if isinstance(paths, (str, bytes)) or not hasattr(paths, "__iter__"):
        raise ValueError("paths должен быть итерируемым списком локальных путей")
    files = [estimate_file(
        path,
        encoding=encoding,
        max_file_bytes=max_file_bytes,
        max_archive_bytes=max_archive_bytes,
    ) for path in paths]
    source = _add_ranges(*(item["source_tokens"] for item in files)) if files else _token_range(0, 0)
    images = _add_ranges(*(item["image_tokens"] for item in files)) if files else _token_range(0, 0)
    combined = _add_ranges(source, images)
    incomplete = [item for item in files if item["status"] in ("error", "unsupported")]
    warnings = [
        _warning(
            "heuristic_only",
            "Это эвристический диапазон, а не точное число токенов: токенизатор и контекст зависят от модели.",
        ),
        _warning(
            "cost_and_subscription_unknown",
            "Точная стоимость и остаток подписки не гарантируются; тарифы и квоты нужно проверять у провайдера.",
        ),
        _warning(
            "calls_differ_from_context",
            "Суммарный расход всех вызовов больше одного контекста из-за повторных чтений, инструментов и сжатий.",
        ),
    ]
    if any(item["image_count"] for item in files):
        warnings.append(_warning(
            "images_uncertain",
            "Изображения и текст на них добавляют большую неопределённость; OCR и модельная обработка не выполняются.",
        ))
    if any(item["kind"] == "pdf" and item["status"] != "error" for item in files):
        warnings.append(_warning(
            "pdf_approximate",
            "PDF не разбирается как текст без внешних зависимостей; использованы только страницы и метаданные.",
        ))
    if incomplete:
        warnings.append(_warning(
            "incomplete_estimate",
            "Часть файлов не учтена в числовой сумме из-за ошибок или неподдерживаемых форматов.",
        ))
    return {
        "schema_version": 1,
        "files": files,
        "totals": {
            "file_count": len(files),
            "error_count": sum(item["status"] == "error" for item in files),
            "unsupported_count": sum(item["status"] == "unsupported" for item in files),
            "image_count": sum(item["image_count"] for item in files),
            "source_tokens": source,
            "image_tokens": images,
            "combined_tokens": combined,
            "complete": not incomplete,
        },
        "context_window_tokens": context_window,
        "scenarios": {name: _scenario(name, combined, context_window) for name in SCENARIO_NAMES},
        "warnings": warnings,
        "privacy": {
            "local_only": True,
            "model_called": False,
            "file_contents_included": False,
        },
    }
