"""Kalemleri okuma ve Excel'e aktarma.

``pdfplumber`` ile tablolar ve kalem satırları okunur. Çizgili (ızgaralı) tablo
bulunamazsa kelime koordinatlarından sütunlar çıkarılır; böylece kalem
satırları, miktarlar, birim fiyatlar ve toplamlar yine yakalanır.
Taranmış (resim) sayfalarda satır ve sütunlar, çevrimdışı OCR'ın bulduğu
kelime koordinatlarından yeniden kurulur. Tamamen çevrimdışı çalışır.
"""

from __future__ import annotations

import datetime as _dt
import difflib
import io
import math
import re
from typing import Iterable

import pandas as pd
import pdfplumber
from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from .ocr_helper import OcrPage, ocr_available, ocr_pages, scanned_page_indexes
from .splitter import PdfError, analyze_document, fold_upper, normalize_text, open_pdf

META_COLUMNS = ["Kaynak_Sayfa", "Tespit_Edilen_Firma", "Tespit_Edilen_Tarih"]
NOT_DETECTED = "Tespit edilemedi"

Table = tuple[list[str], list[list[str]]]  # (başlıklar, satırlar)

# --------------------------------------------------------------------------- #
# Sayı ve başlık tanıma
# --------------------------------------------------------------------------- #
_CURRENCY_RE = re.compile(r"^(?:TL|TRY|₺|USD|EUR|\$|€)\s*|\s*(?:TL|TRY|₺|USD|EUR|\$|€)$", re.IGNORECASE)
_TR_THOUSANDS = re.compile(r"\d{1,3}(?:\.\d{3})+(?:,\d+)?")
_TR_DECIMAL = re.compile(r"\d+,\d+")
_EN_THOUSANDS = re.compile(r"\d{1,3}(?:,\d{3})+(?:\.\d+)?")
_EN_DECIMAL = re.compile(r"\d+\.\d{1,2}")
_INTEGER = re.compile(r"\d+")

# Başlık kelimeleri sadeleştirilmiş (ASCII, büyük harf) yazılır: OCR'da Ş/S, İ/I karışabilir
_HEADER_WORDS = {
    "ACIKLAMA", "ACIKLAMASI", "URUN", "URUNLER", "MALZEME", "STOK", "KOD", "KODU",
    "MIKTAR", "MIKTARI", "ADET", "BIRIM", "BIRIMI", "FIYAT", "FIYATI", "TUTAR",
    "TUTARI", "TOPLAM", "KDV", "ISKONTO", "ISK", "CINSI", "CINS", "SIRA", "NO", "TANIM",
    "TANIMI", "HIZMET", "MAL", "ADI", "BARKOD", "TESLIM", "OLCU", "NET", "BRUT",
    "ORAN", "ORANI", "DOVIZ", "PARA", "KALEM",
    # sipariş / tekstil formlarında sık geçen sütunlar
    "SIP", "SIPARIS", "KUMAS", "KILO", "KG", "VADE", "TERMIN", "RENK", "GRAMAJ", "METRE",
    "PARTI", "LOT", "IPLIK", "KALITE", "DESEN", "EBAT", "TARIH", "TARIHI",
}


def parse_number(text: object) -> tuple[float | int, str] | None:
    """Türkçe biçimli sayıyı çözer; (değer, Excel sayı biçimi) döndürür.

    ``1.234,56`` → 1234.56, ``12,5`` → 12.5, ``1.250`` → 1250. Baştaki sıfırı
    koruması gereken kodlar (``00123``) ve çok uzun numaralar metin kalır.
    """
    if not isinstance(text, str):
        return None
    raw = _CURRENCY_RE.sub("", text.strip()).strip()
    if not raw or len(raw) > 22:
        return None
    negative = raw.startswith("-") or (raw.startswith("(") and raw.endswith(")"))
    core = raw.strip("+-() ")
    if not core or not core[0].isdigit():
        return None
    if len(core) > 1 and core[0] == "0" and core[1].isdigit():
        return None  # 00123 gibi kodlar

    if _TR_THOUSANDS.fullmatch(core):
        cleaned, grouped = core.replace(".", "").replace(",", "."), True
    elif _TR_DECIMAL.fullmatch(core):
        cleaned, grouped = core.replace(",", "."), False
    elif _EN_THOUSANDS.fullmatch(core):
        cleaned, grouped = core.replace(",", ""), True
    elif _EN_DECIMAL.fullmatch(core):
        cleaned, grouped = core, False
    elif _INTEGER.fullmatch(core) and len(core) <= 9:
        cleaned, grouped = core, False
    else:
        return None

    if "." in cleaned:
        decimals = len(cleaned.split(".")[1])
        value: float | int = float(cleaned)
        fmt = "#,##0." + "0" * min(max(decimals, 2), 6)
    else:
        value = int(cleaned)
        fmt = "#,##0" if grouped else "0"
    return (-value if negative else value), fmt


def _is_number(text: str) -> bool:
    return parse_number(text) is not None


def _has_number(cells: Iterable[str]) -> bool:
    return any(_is_number(token) for cell in cells for token in cell.split())


def _header_hits(cells: Iterable[str]) -> int:
    hits = 0
    for cell in cells:
        for token in re.split(r"[\s/().:%\-]+", fold_upper(cell)):
            if token in _HEADER_WORDS:
                hits += 1
    return hits


def _looks_like_header(cells: list[str]) -> bool:
    filled = [c for c in cells if c]
    if len(filled) < 2:
        return False
    numeric = sum(_is_number(c) for c in filled)
    return numeric == 0 or (_header_hits(filled) >= 2 and numeric <= 1)


def _unique_headers(cells: list[str]) -> list[str]:
    seen: dict[str, int] = {}
    headers: list[str] = []
    for position, cell in enumerate(cells, start=1):
        name = re.sub(r"\s+", " ", cell or "").strip() or f"Sütun_{position}"
        if name in META_COLUMNS:
            name = f"{name}_Belge"
        seen[name] = seen.get(name, 0) + 1
        headers.append(name if seen[name] == 1 else f"{name}_{seen[name]}")
    return headers


def _clean_cell(value: object) -> str:
    if value is None:
        return ""
    return re.sub(r"\s+", " ", normalize_text(str(value))).strip()


def _finish_table(rows: list[list[str]], header: str = "auto") -> Table | None:
    """Boş satır/sütunları atar, başlığı ayırır; anlamlı değilse ``None`` döndürür.

    ``header``: ``"auto"`` ilk satır başlığa benziyorsa başlık yapar, ``"first"``
    ilk satırı her durumda başlık sayar, ``"none"`` genel sütun adları üretir.
    """
    rows = [row for row in rows if any(row)]
    if len(rows) < 2:
        return None
    width = max(len(row) for row in rows)
    rows = [row + [""] * (width - len(row)) for row in rows]
    keep = [col for col in range(width) if any(row[col] for row in rows)]
    if len(keep) < 2:
        return None
    rows = [[row[col] for col in keep] for row in rows]

    if header == "first" or (header == "auto" and _looks_like_header(rows[0])):
        header_cells, body = rows[0], rows[1:]
        body = [row for row in body if row != header_cells]  # tekrarlanan başlıklar
    else:
        header_cells, body = [""] * len(keep), rows
    if not body:
        return None
    return _unique_headers(header_cells), body


# --------------------------------------------------------------------------- #
# 1. yöntem: çizgili (ızgaralı) tablolar
# --------------------------------------------------------------------------- #
_SUMMARY_WORDS = {
    "TOPLAM", "TOPLAMI", "KDV", "ISKONTO", "ODENECEK", "YEKUN", "MATRAH",
    "MATRAHI", "TUTAR", "TUTARI",
}


def _summary_rows(page, table_boxes: list[tuple], below: float, width: int) -> list[list[str]]:
    """Tablonun altında, ızgaranın dışında kalan "Genel Toplam 12.345,67" gibi satırları yakalar."""
    try:
        words = page.extract_words(x_tolerance=2, y_tolerance=2, keep_blank_chars=False)
    except Exception:  # noqa: BLE001
        return []

    def outside(word: dict) -> bool:
        cx, cy = (word["x0"] + word["x1"]) / 2, (word["top"] + word["bottom"]) / 2
        return not any(x0 <= cx <= x1 and top <= cy <= bottom for x0, top, x1, bottom in table_boxes)

    loose = []
    for word in words:
        if word["top"] >= below - 1 and outside(word):
            word["text"] = normalize_text(word["text"])
            loose.append(word)

    rows: list[list[str]] = []
    for line in _group_lines(loose):
        texts = [cell["text"] for cell in line]
        if len(texts) < 2 or not _is_number(texts[-1]):
            continue
        label = " ".join(texts[:-1]).strip(" :")
        tokens = set(re.split(r"[\s/().:%\-]+", fold_upper(label)))
        if not tokens & _SUMMARY_WORDS:
            continue
        row = [""] * width
        row[-1] = texts[-1]
        row[-2] = label
        rows.append(row)
    return rows


def _grid_tables(page) -> list[Table]:
    try:
        found = page.find_tables()
    except Exception:  # noqa: BLE001
        return []
    tables: list[Table] = []
    last_bottom = 0.0
    for item in found or []:
        try:
            raw = item.extract()
        except Exception:  # noqa: BLE001
            continue
        table = _finish_table([[_clean_cell(cell) for cell in row] for row in raw])
        if table:
            tables.append(table)
            last_bottom = max(last_bottom, item.bbox[3])

    if tables and len(tables[-1][0]) >= 2:
        boxes = [item.bbox for item in found]
        tables[-1][1].extend(_summary_rows(page, boxes, last_bottom, len(tables[-1][0])))
    return tables


# --------------------------------------------------------------------------- #
# 2. yöntem: kelime koordinatlarından tablo çıkarma
# --------------------------------------------------------------------------- #
Cell = dict  # {"x0": float, "x1": float, "text": str}


def _group_lines(words: list[dict]) -> list[list[Cell]]:
    """Kelimeleri satırlara, satırları da aralıklara göre hücrelere böler."""
    ordered = sorted(words, key=lambda w: ((w["top"] + w["bottom"]) / 2, w["x0"]))
    raw_lines: list[list[dict]] = []
    line_center = 0.0
    for word in ordered:
        center = (word["top"] + word["bottom"]) / 2
        height = max(word["bottom"] - word["top"], 1.0)
        if raw_lines and abs(center - line_center) <= max(2.5, height * 0.45):
            raw_lines[-1].append(word)
            line_center = sum((w["top"] + w["bottom"]) / 2 for w in raw_lines[-1]) / len(raw_lines[-1])
        else:
            raw_lines.append([word])
            line_center = center

    lines: list[list[Cell]] = []
    for raw in raw_lines:
        raw.sort(key=lambda w: w["x0"])
        heights = sorted(w["bottom"] - w["top"] for w in raw)
        gap_limit = max(6.0, heights[len(heights) // 2] * 0.6)
        cells: list[Cell] = []
        for word in raw:
            if cells and word["x0"] - cells[-1]["x1"] <= gap_limit:
                cells[-1]["text"] += " " + word["text"]
                cells[-1]["x1"] = max(cells[-1]["x1"], word["x1"])
            else:
                cells.append({"x0": word["x0"], "x1": word["x1"], "text": word["text"]})
        lines.append(cells)
    return lines


def _column_bands(lines: list[list[Cell]]) -> list[list[float]]:
    """Satırlardaki hücre aralıklarını birleştirerek sütun bantlarını bulur."""
    intervals = sorted((cell["x0"], cell["x1"]) for line in lines for cell in line)
    bands: list[list[float]] = []
    for x0, x1 in intervals:
        if bands and x0 <= bands[-1][1] + 1.5:
            bands[-1][1] = max(bands[-1][1], x1)
        else:
            bands.append([x0, x1])
    return bands


def _band_of(cell: Cell, bands: list[list[float]]) -> int:
    best, best_overlap = -1, 0.0
    for index, (x0, x1) in enumerate(bands):
        overlap = min(cell["x1"], x1) - max(cell["x0"], x0)
        if overlap > best_overlap:
            best, best_overlap = index, overlap
    if best >= 0:
        return best
    center = (cell["x0"] + cell["x1"]) / 2
    return min(range(len(bands)), key=lambda i: abs((bands[i][0] + bands[i][1]) / 2 - center))


def _place(line: list[Cell], bands: list[list[float]]) -> list[str]:
    row = [""] * len(bands)
    for cell in line:
        index = _band_of(cell, bands)
        row[index] = f"{row[index]} {cell['text']}".strip()
    return row


_ANY_DATE_RE = re.compile(r"(?<!\d)\d{1,2}[./]\d{1,2}[./]\d{4}(?!\d)|(?<!\d)\d{4}-\d{1,2}-\d{1,2}(?!\d)")


def _is_header_line(line: list[Cell]) -> bool:
    texts = [cell["text"] for cell in line]
    if len(line) < 3 or _header_hits(texts) < 2 or _has_number(texts):
        return False
    # "Sipariş Tarih : 07.08.2026" gibi etiket–değer satırları başlık değildir
    return not any(_ANY_DATE_RE.search(text) or text.rstrip().endswith(":") for text in texts)


def _text_tables(page) -> list[Table]:
    """Izgara çizgisi olmayan sayfalarda kelime konumlarından kalem tablosu çıkarır."""
    try:
        words = page.extract_words(x_tolerance=2, y_tolerance=2, keep_blank_chars=False)
        for word in words:
            word["text"] = normalize_text(word["text"])
    except Exception:  # noqa: BLE001
        return []
    return _tables_from_lines(_group_lines(words))


def _tables_from_lines(lines: list[list[Cell]]) -> list[Table]:
    """Hücrelere ayrılmış satırlardan (PDF metni ya da OCR) kalem tablosunu kurar."""
    if not lines:
        return []

    header_index = next((i for i, line in enumerate(lines) if _is_header_line(line)), None)

    def is_item(line: list[Cell]) -> bool:
        return len(line) >= 3 and _has_number(cell["text"] for cell in line)

    if header_index is not None:
        region = lines[header_index:]
        core = [region[0]] + [line for line in region[1:] if is_item(line)]
    else:
        first = next((i for i, line in enumerate(lines) if is_item(line)), None)
        if first is None:
            return []
        region = lines[first:]
        core = [line for line in region if is_item(line)]
    if len(core) < 2:
        return []

    bands = _column_bands(core)
    if len(bands) < 2:
        return []

    rows: list[list[str]] = []
    misses = 0
    start = 1 if header_index is not None else 0
    for line in region[start:]:
        texts = [cell["text"] for cell in line]
        if len(line) >= 2 and _has_number(texts):
            # Kalem satırı ya da "Toplam 1.234,00" gibi özet satırı
            rows.append(_place(line, bands))
            misses = 0
        elif len(line) == 1 and rows and misses == 0:
            # Tek hücrelik satır: bir sütunun içinde kalıyorsa önceki satırın devamıdır
            cell = line[0]
            touched = [i for i, (x0, x1) in enumerate(bands) if cell["x1"] > x0 and cell["x0"] < x1]
            if len(touched) == 1:
                index = touched[0]
                rows[-1][index] = f"{rows[-1][index]} {cell['text']}".strip()
            else:
                misses += 1
        else:
            misses += 1
        if misses >= 3:
            break

    if header_index is not None:
        rows.insert(0, _place(region[0], bands))
        table = _finish_table(rows, header="first")
    else:
        table = _finish_table(rows, header="none")
    return [table] if table else []


# --------------------------------------------------------------------------- #
# 3. yöntem: taranmış sayfalar (OCR kelime koordinatları)
# --------------------------------------------------------------------------- #
_OCR_NOISE_RE = re.compile(r"^(?:[,.;:'`_|~^“”\"]+\s+)+|(?:\s+[,.;'`_|~^“”\"]+)+$")
_LABEL_RE = re.compile(r"^(?P<label>[^:]{2,40}?)\s*:\s*(?P<value>.*)$")
_DATE_LIKE_RE = re.compile(r"(?<!\d)(\d{1,2})\s?[./,]\s?(\d{1,2})\s?[./,]\s?(\d{4})(?!\d)")
_MIN_ROW_CONF = 55.0    # el yazısı / leke satırları bundan düşük güvenle okunur
_MIN_VALUE_CONF = 75.0


def _tidy_ocr_text(text: str) -> str:
    """OCR hücresindeki leke karakterlerini temizler: ``5,200.00'`` → ``5,200.00``, ``07,08,2026`` → ``07.08.2026``."""
    text = _OCR_NOISE_RE.sub("", _clean_cell(text)).strip().strip("_|`~^“”\"")
    trimmed = text.rstrip("',.;:")
    if trimmed != text and _is_number(trimmed):
        text = trimmed
    if _DATE_LIKE_RE.fullmatch(text):
        text = _DATE_LIKE_RE.sub(lambda m: f"{int(m.group(1)):02d}.{int(m.group(2)):02d}.{m.group(3)}", text)
    return text.strip()


def _make_cell(words: list) -> Cell | None:
    text = _tidy_ocr_text(" ".join(word.text for word in words))
    if not text:
        return None
    return {
        "x0": min(word.rect.x0 for word in words),
        "x1": max(word.rect.x1 for word in words),
        "text": text,
        "conf": sum(word.conf for word in words) / len(words),
    }


def _ocr_lines(ocr: OcrPage) -> list[tuple[list[Cell], list[Cell]]]:
    """Her OCR satırı için (hücreler, dar aralıklı hücreler) döndürür.

    İkinci liste kelimeleri yalnızca normal kelime boşluğu kadar yakınsa
    birleştirir; sık yazılmış başlık satırlarında (“FİYAT  VADE”) sütunların
    tek hücrede kaynaşmasını önler.
    """
    lines: list[tuple[list[Cell], list[Cell]]] = []
    for line in ocr.lines:
        cells = [cell for cell in (_make_cell(group) for group in line.cells) if cell]
        if not cells:
            continue
        heights = sorted(word.rect.height for word in line.words)
        limit = 0.55 * heights[len(heights) // 2]
        groups: list[list] = []
        for word in sorted(line.words, key=lambda item: item.rect.x0):
            if groups and word.rect.x0 - groups[-1][-1].rect.x1 <= limit:
                groups[-1].append(word)
            else:
                groups.append([word])
        tight = [cell for cell in (_make_cell(group) for group in groups) if cell]
        lines.append((cells, tight))
    return lines


def _name_key(name: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", fold_upper(name))


def _same_name(name: str, known: Iterable[str]) -> str:
    """OCR'ın bozduğu etiketi (“ipariş Tarih”, “sıpariş Tarih”) bilinen yazımıyla eşleştirir."""
    key = _name_key(name)
    for other in known:
        other_key = _name_key(other)
        if key == other_key or (
            min(len(key), len(other_key)) >= 5
            and difflib.SequenceMatcher(None, key, other_key).ratio() >= 0.8
        ):
            return other
    return name


def _label_value(line: list[Cell]) -> tuple[str, str, float] | None:
    """“Sipariş Tarih : 07.07.2026” gibi etiket–değer satırını (etiket, değer, güven) olarak çözer."""
    match = _LABEL_RE.match(line[0]["text"])
    if not match:
        return None
    label = re.sub(r"^[^\w(]+", "", match.group("label")).strip(" .-")
    if not re.search(r"[^\W\d_]{2}", label) or len(label.split()) > 4:
        return None
    rest = line[1:]
    value = " ".join([match.group("value")] + [cell["text"] for cell in rest]).strip(" :")
    found = _DATE_LIKE_RE.search(value)
    if found:  # değerin yanındaki el yazısı işaretleri (✓ vb.) atılır
        value = f"{int(found.group(1)):02d}.{int(found.group(2)):02d}.{found.group(3)}"
    confs = [cell["conf"] for cell in rest] or [line[0]["conf"]]
    return label, value, min(confs)


def _place_by_bounds(line: list[Cell], bounds: list[float]) -> list[str]:
    """Hücreleri, başlık hücrelerinin aralarından geçen sütun sınırlarına göre yerleştirir."""
    row = [""] * (len(bounds) + 1)
    for cell in line:
        center = (cell["x0"] + cell["x1"]) / 2
        index = sum(1 for bound in bounds if center > bound)
        row[index] = f"{row[index]} {cell['text']}".strip()
    return row


def _ocr_tables(ocr: OcrPage, labels: list[str] | None = None) -> list[Table]:
    """Taranmış sayfadaki tabloları OCR kelime koordinatlarından yeniden kurar.

    Kelimeler Y konumuna göre satırlara, geniş boşluklara göre hücrelere ayrılmış
    olarak gelir. Başlık satırı (Sip. No, Kumaş, Kilo, Fiyat, Vade, Termin ...)
    bulunur, sütun sınırları başlık hücrelerinin aralarından geçirilir ve alttaki
    satırlar bu sütunlara dağıtılır. Kalemin altındaki “Etiket : değer” satırları
    (ör. Sipariş Tarih) aynı kaleme ek sütun olarak eklenir. ``labels`` belge
    boyunca görülen etiket yazımlarını taşır (sayfalar arasında tutarlılık için).
    """
    labels = labels if labels is not None else []
    lines = _ocr_lines(ocr)
    tables: list[Table] = []
    index = 0
    while index < len(lines):
        header = lines[index][1]
        if not _is_header_line(header):
            index += 1
            continue
        bounds = [(left["x1"] + right["x0"]) / 2 for left, right in zip(header, header[1:])]
        names = [cell["text"] for cell in header]
        rows: list[tuple[list[str], dict[str, str]]] = []
        extra_names: list[str] = []
        misses = 0
        index += 1
        while index < len(lines):
            line, tight = lines[index]
            if _is_header_line(tight):
                break
            texts = [cell["text"] for cell in line]
            confidence = sum(cell["conf"] for cell in line) / len(line)
            labelled = _label_value(line)
            if labelled is not None:
                label, value, conf = labelled
                clean = bool(value) and (
                    _DATE_LIKE_RE.fullmatch(value) or _is_number(value)
                    or (len(value.split()) <= 4 and conf >= _MIN_VALUE_CONF)
                )
                if not (rows and clean):
                    break  # tablo bitti (ör. “Sipariş Genel Notu :” ve el yazısı notlar)
                label = _same_name(label, labels)
                if label not in labels:
                    labels.append(label)
                rows[-1][1][label] = value
                if label not in extra_names:
                    extra_names.append(label)
                misses = 0
            elif (len(line) >= 2 and confidence >= _MIN_ROW_CONF
                  and (_has_number(texts) or len(line) >= max(3, len(header) - 1))):
                rows.append((_place_by_bounds(line, bounds), {}))
                misses = 0
            else:
                misses += 1
                if misses >= 2:
                    break
            index += 1
        if rows:
            body = [row + [extras.get(name, "") for name in extra_names] for row, extras in rows]
            table = _finish_table([names + extra_names] + body, header="first")
            if table:
                tables.append(table)
    return tables or _tables_from_lines([cells for cells, _ in lines])


# --------------------------------------------------------------------------- #
# Genel API
# --------------------------------------------------------------------------- #
def extract_line_items(pdf_bytes: bytes, pages: Iterable[int] | None = None) -> pd.DataFrame:
    """PDF'teki tablo ve kalem satırlarını tek bir ``DataFrame`` olarak döndürür.

    Seçilebilir metni olan sayfalar ``pdfplumber`` ile, taranmış (resim) sayfalar
    çevrimdışı OCR ile okunur. Her satıra ``Kaynak_Sayfa``,
    ``Tespit_Edilen_Firma`` ve ``Tespit_Edilen_Tarih`` sütunları eklenir.
    ``pages`` 0 tabanlı sayfa listesidir; ``None`` tüm sayfalar demektir.
    ``DataFrame.attrs`` içinde ``ocr_pages`` (OCR ile okunan) ve ``unread_pages``
    (taranmış olup OCR kurulu olmadığı için okunamayan) sayfa numaraları bulunur.
    """
    doc = open_pdf(pdf_bytes)
    frames: list[pd.DataFrame] = []
    ocr_used: list[int] = []
    unread: list[int] = []
    try:
        wanted = sorted(
            range(doc.page_count) if pages is None
            else {int(p) for p in pages if 0 <= int(p) < doc.page_count}
        )
        scanned = set(scanned_page_indexes(doc, wanted))
        recognised = ocr_pages(doc, sorted(scanned)) if scanned and ocr_available() else {}
        infos = analyze_document(doc, wanted)
        spellings: dict[str, str] = {}  # OCR başlık yazımları sayfadan sayfaya değişmesin
        labels: list[str] = []

        with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
            for index in wanted:
                ocr = recognised.get(index)
                if ocr:
                    tables = [
                        ([spellings.setdefault(_name_key(name) or name, name) for name in headers], rows)
                        for headers, rows in _ocr_tables(ocr, labels)
                    ]
                    tables = [(_unique_headers(headers), rows) for headers, rows in tables]
                    ocr_used.append(index + 1)
                else:
                    if index in scanned:
                        unread.append(index + 1)
                    page = pdf.pages[index]
                    tables = _grid_tables(page) or _text_tables(page)
                if not tables:
                    continue
                info = infos[index]
                for headers, rows in tables:
                    frame = pd.DataFrame(rows, columns=headers, dtype="object")
                    frame[META_COLUMNS[0]] = index + 1
                    frame[META_COLUMNS[1]] = info.company or NOT_DETECTED
                    frame[META_COLUMNS[2]] = info.date or NOT_DETECTED
                    frames.append(frame)
    finally:
        doc.close()

    if not frames:
        empty = pd.DataFrame(columns=META_COLUMNS)
        empty.attrs.update(ocr_pages=ocr_used, unread_pages=unread)
        return empty

    combined = pd.concat(frames, ignore_index=True, sort=False)
    data_columns = [col for col in combined.columns if col not in META_COLUMNS]
    combined = combined[data_columns + META_COLUMNS]
    for column in data_columns + META_COLUMNS[1:]:
        combined[column] = combined[column].astype("object").where(combined[column].notna(), "").astype(str)
    combined[META_COLUMNS[0]] = combined[META_COLUMNS[0]].astype(int)
    combined.attrs.update(ocr_pages=ocr_used, unread_pages=unread)
    return combined


# --------------------------------------------------------------------------- #
# Hazır Excel dosyalarını okuma (.xlsx / .xls)
# --------------------------------------------------------------------------- #
def _cell_text(value: object) -> object:
    """Excel hücresini tabloda gösterilecek sade değere çevirir (tarih → GG.AA.YYYY)."""
    if value is None or value is pd.NaT:
        return ""
    if isinstance(value, float) and math.isnan(value):
        return ""
    if isinstance(value, (pd.Timestamp, _dt.datetime)):
        if value.hour or value.minute or value.second:
            return value.strftime("%d.%m.%Y %H:%M")
        return value.strftime("%d.%m.%Y")
    if isinstance(value, _dt.date):
        return value.strftime("%d.%m.%Y")
    if isinstance(value, _dt.time):
        return value.strftime("%H:%M")
    if isinstance(value, bool):
        return "Evet" if value else "Hayır"
    if isinstance(value, (int, float)) or hasattr(value, "item"):
        number = value.item() if hasattr(value, "item") else value
        if isinstance(number, float) and number.is_integer() and abs(number) < 1e15:
            return int(number)
        return number
    return re.sub(r"[ \t\r\f\v]+", " ", str(value)).strip()


def _number_text(value: float | int) -> str:
    """Sayıyı Türkçe ondalık virgülüyle yazar (metin sütunlarındaki tek tük sayılar için)."""
    if isinstance(value, int):
        return str(value)
    return f"{value:.10f}".rstrip("0").rstrip(".").replace(".", ",")


def _header_row(rows: list[list[object]]) -> int | None:
    """Başlık satırının sırasını bulur: çoğu hücresi dolu ve hepsi metin olan ilk satır."""
    if not rows:
        return None
    filled = sorted(sum(1 for cell in row if cell != "") for row in rows)
    typical = filled[len(filled) // 2]
    for index, row in enumerate(rows[:25]):
        cells = [cell for cell in row if cell != ""]
        if len(cells) < max(2, math.ceil(0.6 * typical)):
            continue
        if all(isinstance(cell, str) and not _is_number(cell) and _to_date(cell) is None for cell in cells):
            return index
        break  # ilk dolu satır veriyle başlıyor: başlık yok
    return None


def _sheet_frame(raw_rows: Iterable[Iterable[object]]) -> pd.DataFrame | None:
    """Ham çalışma sayfası satırlarını (başlıksız) düzenli bir tabloya çevirir."""
    rows = [[_cell_text(cell) for cell in row] for row in raw_rows]
    rows = [row for row in rows if any(cell != "" for cell in row)]
    if not rows:
        return None
    width = max(len(row) for row in rows)
    rows = [row + [""] * (width - len(row)) for row in rows]
    keep = [col for col in range(width) if any(row[col] != "" for row in rows)]
    rows = [[row[col] for col in keep] for row in rows]

    header = _header_row(rows)
    if header is None:
        names, body = [""] * len(keep), rows
    else:
        names, body = [str(cell) for cell in rows[header]], rows[header + 1:]
        body = [row for row in body if [str(cell) for cell in row] != names]  # yinelenen başlıklar
    if not body:
        return None

    seen: dict[str, int] = {}
    columns: list[str] = []
    for position, name in enumerate(names, start=1):
        name = re.sub(r"\s+", " ", name).strip() or f"Sütun_{position}"
        seen[name] = seen.get(name, 0) + 1
        columns.append(name if seen[name] == 1 else f"{name}_{seen[name]}")

    frame = pd.DataFrame(body, columns=columns, dtype="object")
    for column in columns:
        values = [value for value in frame[column] if value != ""]
        if values and all(isinstance(value, (int, float)) and not isinstance(value, bool) for value in values):
            frame[column] = pd.to_numeric(  # sayısal sütun sayısal kalır
                pd.Series([None if value == "" else value for value in frame[column]], dtype="object")
            )
        else:
            frame[column] = [
                _number_text(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else str(value)
                for value in frame[column]
            ]
    return frame


def _xls_sheets(data: bytes) -> dict[str, list[list[object]]]:
    """Eski biçimli .xls dosyasını ``xlrd`` ile okur (tarih hücreleri gerçek tarihe çevrilir)."""
    import xlrd  # yalnızca .xls yüklendiğinde gerekir

    book = xlrd.open_workbook(file_contents=data)
    sheets: dict[str, list[list[object]]] = {}
    for sheet in book.sheets():
        rows: list[list[object]] = []
        for row_index in range(sheet.nrows):
            row: list[object] = []
            for cell in sheet.row(row_index):
                if cell.ctype == xlrd.XL_CELL_DATE:
                    try:
                        row.append(xlrd.xldate_as_datetime(cell.value, book.datemode))
                    except Exception:  # noqa: BLE001 - geçersiz tarih değeri
                        row.append(cell.value)
                elif cell.ctype in (xlrd.XL_CELL_EMPTY, xlrd.XL_CELL_BLANK, xlrd.XL_CELL_ERROR):
                    row.append(None)
                elif cell.ctype == xlrd.XL_CELL_BOOLEAN:
                    row.append(bool(cell.value))
                else:
                    row.append(cell.value)
            rows.append(row)
        sheets[sheet.name] = rows
    return sheets


def read_excel_tables(data: bytes, name: str = "") -> dict[str, pd.DataFrame]:
    """Bir .xlsx / .xls dosyasındaki dolu çalışma sayfalarını ``{sayfa adı: tablo}`` olarak okur.

    Başlık satırı otomatik bulunur (üstteki başlık/boş satırlar atlanır), tarih
    hücreleri ``GG.AA.YYYY`` metnine çevrilir, tamamen sayısal sütunlar sayısal
    kalır. Dosya okunamazsa ya da veri içermiyorsa Türkçe açıklamalı ``PdfError``
    yükseltilir.
    """
    label = name or "Excel dosyası"
    modern = data[:4] == b"PK\x03\x04"
    if not modern and data[:8] != b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1":
        raise PdfError(f"{label} bir Excel dosyası değil. Lütfen .xlsx ya da .xls uzantılı bir dosya yükleyin.")
    try:
        if modern:
            frames = pd.read_excel(io.BytesIO(data), sheet_name=None, header=None, dtype=object, engine="openpyxl")
            sheets = {str(key): frame.itertuples(index=False, name=None) for key, frame in frames.items()}
        else:
            sheets = _xls_sheets(data)
    except ImportError as exc:
        raise PdfError("Eski biçimli .xls dosyaları için “xlrd” paketi gerekli. FixPDF_Baslat.bat dosyasını "
                       "yeniden çalıştırarak eksik paketleri kurun.") from exc
    except Exception as exc:  # noqa: BLE001 - bozuk / şifreli dosya
        raise PdfError(f"{label} açılamadı; dosya bozuk ya da şifreli olabilir.") from exc

    tables: dict[str, pd.DataFrame] = {}
    for sheet_name, raw in sheets.items():
        frame = _sheet_frame(raw)
        if frame is not None and not frame.empty:
            tables[str(sheet_name)] = frame
    if not tables:
        raise PdfError(f"{label} içinde okunabilir bir tablo bulunamadı.")
    return tables


# --------------------------------------------------------------------------- #
# Türkçe sıralama (alfabe + gerçek tarih) ve akıllı sütun tespiti
# --------------------------------------------------------------------------- #
SORT_NONE = "Belgedeki sıra (sıralama yok)"
SORT_COMPANY_ASC = "Firma Adı (A → Z)"
SORT_COMPANY_DESC = "Firma Adı (Z → A)"
SORT_DATE_ASC = "Tarih (Eskiden Yeniye)"
SORT_DATE_DESC = "Tarih (Yeniden Eskiye)"
SORT_PRODUCT_ASC = "Kalite / Ürün (A → Z)"
SORT_PRESETS = (SORT_COMPANY_ASC, SORT_COMPANY_DESC, SORT_DATE_ASC, SORT_DATE_DESC, SORT_PRODUCT_ASC)
_ASCENDING = " (Artan)"
_DESCENDING = " (Azalan)"
MASTER_SHEET = "Tum_Kayitlar"

# Türk alfabesi sırası; q, w, x Türkçede kullanılmaz ama yabancı adlarda geçer (p, v, w'den sonra)
_TR_ALPHABET = "abcçdefgğhıijklmnoöpqrsştuüvwxyz"
_TR_RANK = {letter: 100 + index for index, letter in enumerate(_TR_ALPHABET)}
_TR_LOWER = str.maketrans({"I": "ı", "İ": "i"})
_ACCENT_FOLD = str.maketrans("âîûêôáàäéèëíìïóòúùñ", "aiueoaaaeeeiiioouun")
_KEY_PART_RE = re.compile(r"(\d+)")

_MONTHS = {
    "ocak": 1, "subat": 2, "mart": 3, "nisan": 4, "mayis": 5, "haziran": 6, "temmuz": 7,
    "agustos": 8, "eylul": 9, "ekim": 10, "kasim": 11, "aralik": 12,
}
_DMY_RE = re.compile(r"^(\d{1,2})\s*[./\-]\s*(\d{1,2})\s*[./\-]\s*(\d{4}|\d{2})(?:\D.*)?$")
_YMD_RE = re.compile(r"^(\d{4})\s*[./\-]\s*(\d{1,2})\s*[./\-]\s*(\d{1,2})(?:\D.*)?$")
_NAMED_MONTH_RE = re.compile(r"^(\d{1,2})\s+([a-z]+)\s+(\d{4})(?:\D.*)?$")
_EXACT_DATE_RE = re.compile(r"(\d{1,2})[./](\d{1,2})[./](\d{4})")

_COMPANY_WORDS = ("FIRMA", "MUSTERI", "ALICI", "CARI", "UNVAN", "SIRKET", "TEDARIKCI", "SATICI",
                  "COMPANY", "CUSTOMER")
_DATE_WORDS = ("TARIH", "DATE", "TERMIN", "VADE")
_PRODUCT_WORDS = ("KALITE", "URUN", "KUMAS", "MALZEME", "STOK", "ACIKLAMA", "CINS", "TANIM", "DESEN",
                  "MAL", "HIZMET", "PRODUCT", "ITEM")


def turkish_sort_key(text: object) -> tuple:
    """Türk alfabesine göre sıralama anahtarı.

    Ç, Ğ, I/İ, Ö, Ş, Ü kendi yerlerinde sıralanır (C < Ç < D, I < İ, O < Ö …),
    büyük/küçük harf ayrımı yapılmaz ve sayılar değerlerine göre karşılaştırılır
    (“Ürün 2” < “Ürün 10”).
    """
    lowered = str(text).translate(_TR_LOWER).lower().translate(_ACCENT_FOLD)
    key: list[tuple] = []
    for part in _KEY_PART_RE.split(" ".join(lowered.split())):
        if not part:
            continue
        if part.isdigit():
            key.append((1, int(part)))
        else:
            key.append((2, tuple(_TR_RANK.get(char, min(ord(char), 99)) for char in part)))
    return tuple(key)


def _to_date(value: object) -> _dt.date | None:
    """Türkçe biçimli tarihi gerçek tarihe çevirir (GG.AA.YYYY, GG/AA/YYYY, YYYY-AA-GG, “7 Temmuz 2026”)."""
    if value is None or value is pd.NaT:
        return None
    if isinstance(value, (pd.Timestamp, _dt.datetime)):
        return value.date()
    if isinstance(value, _dt.date):
        return value
    if not isinstance(value, str):
        return None
    text = value.strip()
    if len(text) < 6 or not text[0].isdigit():
        return None
    match = _DMY_RE.match(text)
    if match:
        day, month, year = (int(part) for part in match.groups())
        if year < 100:
            year += 2000 if year < 70 else 1900
    else:
        match = _YMD_RE.match(text)
        if match:
            year, month, day = (int(part) for part in match.groups())
        else:
            match = _NAMED_MONTH_RE.match(fold_upper(text).lower())
            if not match or match.group(2) not in _MONTHS:
                return None
            day, month, year = int(match.group(1)), _MONTHS[match.group(2)], int(match.group(3))
    try:
        return _dt.date(year, month, day)
    except ValueError:
        return None


def parse_turkish_date(value: object) -> _dt.date | None:
    """``_to_date``'in genel adı: Türkçe biçimli tarihi ``datetime.date``'e çevirir (çözülemezse ``None``)."""
    return _to_date(value)


def _is_blank(value: object) -> bool:
    if value is None or value is pd.NA or value is pd.NaT:
        return True
    if isinstance(value, float) and math.isnan(value):
        return True
    return isinstance(value, str) and (not value.strip() or value.strip() == NOT_DETECTED)


def _to_number(value: object) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if hasattr(value, "item"):
        try:
            return float(value.item())
        except (TypeError, ValueError):
            return None
    parsed = parse_number(value)
    return float(parsed[0]) if parsed else None


def _column_kind(values: list[object]) -> str:
    """Sütunun sıralama türü: ``date``, ``number`` ya da ``text``."""
    filled = [value for value in values if not _is_blank(value)]
    if not filled:
        return "text"
    if sum(_to_date(value) is not None for value in filled) >= 0.6 * len(filled):
        return "date"
    if sum(_to_number(value) is not None for value in filled) >= 0.8 * len(filled):
        return "number"
    return "text"


def _matching_columns(df: pd.DataFrame, words: tuple[str, ...]) -> list[str]:
    """Adı verilen anahtar kelimelerden birini içeren sütunlar (kelime önceliğine göre sıralı)."""
    names = [(str(column), fold_upper(str(column))) for column in df.columns]
    found: list[str] = []
    for word in words:
        for name, folded in names:
            if word in re.split(r"[^A-Z0-9]+", folded) or (len(word) >= 5 and word in folded):
                if name not in found:
                    found.append(name)
    return found


def find_company_column(df: pd.DataFrame) -> str | None:
    """Firma adlarını içeren sütunu bulur (ör. ``Tespit_Edilen_Firma``, “Firma Adı”, “Müşteri”)."""
    if META_COLUMNS[1] in df.columns:
        return META_COLUMNS[1]
    found = _matching_columns(df, _COMPANY_WORDS)
    return found[0] if found else None


def find_date_column(df: pd.DataFrame) -> str | None:
    """Tarih sütununu bulur; aday sütunun değerlerinin çoğu gerçekten tarih olmalıdır."""
    candidates = [name for name in map(str, df.columns) if fold_upper(name) == "TARIH"]
    if META_COLUMNS[2] in df.columns:
        candidates.append(META_COLUMNS[2])
    candidates += _matching_columns(df, _DATE_WORDS)
    candidates += [str(column) for column in df.columns]
    for name in dict.fromkeys(candidates):
        if _column_kind(list(df[name])) == "date":
            return name
    return None


def find_product_column(df: pd.DataFrame) -> str | None:
    """Kalite / ürün sütununu bulur (“Kalite”, “Ürün”, “Kumaş”, “Malzeme”, “Açıklama” …)."""
    found = [name for name in _matching_columns(df, _PRODUCT_WORDS) if name not in META_COLUMNS]
    return found[0] if found else None


def sort_choices(df: pd.DataFrame) -> list[str]:
    """Sıralama menüsünün seçenekleri: hazır ölçütler ve tablodaki her sütun (artan/azalan)."""
    choices = list(SORT_PRESETS)
    for column in map(str, df.columns):
        choices += [column + _ASCENDING, column + _DESCENDING]
    return choices


def resolve_sort_choice(df: pd.DataFrame, choice: str | None) -> tuple[str, bool, str | None] | None:
    """Menü seçimini ``(sütun, artan mı, zorlanan tür)`` üçlüsüne çevirir; karşılığı yoksa ``None``."""
    if not choice or choice == SORT_NONE:
        return None
    if choice in (SORT_COMPANY_ASC, SORT_COMPANY_DESC):
        column = find_company_column(df)
        return (column, choice == SORT_COMPANY_ASC, "text") if column else None
    if choice in (SORT_DATE_ASC, SORT_DATE_DESC):
        column = find_date_column(df)
        return (column, choice == SORT_DATE_ASC, "date") if column else None
    if choice == SORT_PRODUCT_ASC:
        column = find_product_column(df)
        return (column, True, "text") if column else None
    for suffix, ascending in ((_ASCENDING, True), (_DESCENDING, False)):
        if choice.endswith(suffix) and choice[: -len(suffix)] in map(str, df.columns):
            return choice[: -len(suffix)], ascending, None
    return None


def _sort_order(values: list[object], order: list[int], ascending: bool, kind: str | None) -> list[int]:
    """``order`` içindeki satırları tek bir sütuna göre kararlı biçimde yeniden sıralar.

    Çözülebilen değerler önce gelir, türüne uymayanlar (ör. tarih sütunundaki
    serbest metin) ardından, boş hücreler ise yön ne olursa olsun en sonda kalır.
    """
    kind = kind or _column_kind(values)
    main: list[tuple[object, int]] = []
    other: list[tuple[tuple, int]] = []
    blank: list[int] = []
    for row in order:
        value = values[row]
        if _is_blank(value):
            blank.append(row)
            continue
        parsed = _to_date(value) if kind == "date" else _to_number(value) if kind == "number" else None
        if kind == "text":
            main.append((turkish_sort_key(value), row))
        elif parsed is not None:
            main.append((parsed, row))
        else:
            other.append((turkish_sort_key(value), row))
    main.sort(key=lambda item: item[0], reverse=not ascending)
    other.sort(key=lambda item: item[0], reverse=not ascending)
    return [row for _, row in main] + [row for _, row in other] + blank


def sort_dataframe(df: pd.DataFrame, choices: Iterable[str | tuple[str, bool] | None]) -> pd.DataFrame:
    """Tabloyu bir ya da birden çok ölçüte göre (birincil, ikincil …) sıralar.

    Her ölçüt ``sort_choices`` menüsünden bir seçenek ya da ``(sütun, artan_mı)``
    ikilisidir. Metinler Türk alfabesine göre, tarihler (``GG.AA.YYYY``,
    ``GG/AA/YYYY`` …) gerçek tarih olarak, sayılar değerlerine göre sıralanır.
    Karşılığı bulunmayan ölçütler yok sayılır; sıralama kararlıdır.
    """
    levels: list[tuple[str, bool, str | None]] = []
    for choice in choices:
        if isinstance(choice, tuple):
            if choice[0] in df.columns:
                levels.append((choice[0], bool(choice[1]), None))
            continue
        resolved = resolve_sort_choice(df, choice)
        if resolved and all(resolved[0] != level[0] for level in levels):
            levels.append(resolved)
    if not levels or df.empty:
        return df
    order = list(range(len(df)))
    for column, ascending, kind in reversed(levels):  # kararlı sıralama: son ölçütten ilke doğru
        order = _sort_order(list(df[column]), order, ascending, kind)
    result = df.iloc[order].reset_index(drop=True)
    result.attrs.update(df.attrs)
    return result


def _plain(value: object) -> object:
    """Hücre değerini Excel'e yazılabilir sade bir değere çevirir."""
    if value is None:
        return ""
    if isinstance(value, float) and math.isnan(value):
        return ""
    if value is pd.NA or value is pd.NaT:
        return ""
    if hasattr(value, "item"):  # numpy skaler
        try:
            return value.item()
        except Exception:  # noqa: BLE001
            return str(value)
    return value


_SHEET_BAD_CHARS = re.compile(r"[\[\]:*?/\\\x00-\x1f]")
_HEADER_FONT = Font(bold=True, color="FFFFFF")
_HEADER_FILL = PatternFill("solid", fgColor="4338CA")
_HEADER_EDGE = Side(style="thin", color="C7D2FE")
_ROW_EDGE = Side(style="hair", color="E2E8F0")


def sheet_title(name: object, taken: set[str], fallback: str = "Sayfa") -> str:
    """Excel sayfa adı kurallarına uyan, benzersiz bir ad üretir (en çok 31 karakter)."""
    base = _SHEET_BAD_CHARS.sub(" ", str(name or "")).strip().strip("'")
    base = re.sub(r"\s+", " ", base) or fallback
    title, number = base[:31].rstrip(), 1
    while title.casefold() in taken:
        number += 1
        suffix = f"_{number}"
        title = base[: 31 - len(suffix)].rstrip() + suffix
    taken.add(title.casefold())
    return title


def _write_sheet(sheet, df: pd.DataFrame, convert_numbers: bool, convert_dates: bool) -> None:
    """Tabloyu biçimlendirerek çalışma sayfasına yazar."""
    columns = [str(col) for col in df.columns]
    sheet.append(columns)
    widths = [len(col) for col in columns]

    for row_index, row in enumerate(df.itertuples(index=False, name=None), start=2):
        for col_index, raw in enumerate(row, start=1):
            value = _plain(raw)
            cell = sheet.cell(row=row_index, column=col_index)
            shown = len(str(value))
            date = None
            if convert_dates and isinstance(value, str):
                exact = _EXACT_DATE_RE.fullmatch(value.strip())
                date = _to_date(value) if exact else None
            parsed = None
            if date is None and convert_numbers and columns[col_index - 1] not in META_COLUMNS[1:]:
                parsed = parse_number(value)
            if date is not None:  # gerçek Excel tarihi: Excel içinde de doğru sıralanır ve süzülür
                cell.value, cell.number_format = date, "DD.MM.YYYY"
                cell.alignment = Alignment(horizontal="center", vertical="top")
            elif parsed is not None:
                cell.value, cell.number_format = parsed
                cell.alignment = Alignment(horizontal="right", vertical="top")
            elif isinstance(value, (int, float)) and not isinstance(value, bool):
                cell.value = value
                cell.alignment = Alignment(horizontal="right", vertical="top")
                if isinstance(value, float) and not value.is_integer():
                    cell.number_format = "#,##0.00##"
            else:
                cell.value = value
                cell.alignment = Alignment(vertical="top", wrap_text=isinstance(value, str) and len(value) > 60)
            cell.border = Border(bottom=_ROW_EDGE)
            widths[col_index - 1] = max(widths[col_index - 1], shown)

    for cell in sheet[1]:
        cell.font = _HEADER_FONT
        cell.fill = _HEADER_FILL
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = Border(bottom=_HEADER_EDGE)
    sheet.row_dimensions[1].height = 24

    for index, width in enumerate(widths, start=1):
        sheet.column_dimensions[get_column_letter(index)].width = min(max(width + 3, 10), 60)

    sheet.freeze_panes = "A2"
    if columns and sheet.max_row > 1:
        sheet.auto_filter.ref = sheet.dimensions


def dataframe_to_excel_bytes(
    df: pd.DataFrame,
    *,
    sheet_name: str = "Kalemler",
    convert_numbers: bool = True,
    convert_dates: bool = True,
    company_column: str | None = None,
) -> bytes:
    """``DataFrame``'i biçimlendirilmiş bir .xlsx dosyasına çevirir.

    Başlık satırı kalın ve renklidir, sütun genişlikleri içeriğe göre ayarlanır,
    Türkçe biçimli sayılar (``1.234,56``) gerçek Excel sayısına, ``GG.AA.YYYY``
    tarihleri gerçek Excel tarihine dönüştürülür. Satırlar verildiği sırayla
    (ör. ``sort_dataframe`` çıktısı) yazılır.

    ``company_column`` verilirse ana sayfanın (``sheet_name``) yanına her firma
    için ayrı bir sayfa eklenir; firma sayfaları Türk alfabesine göre sıralanır
    ve satırlar ana sayfadaki sırasını korur.
    """
    workbook = Workbook()
    taken: set[str] = set()
    sheet = workbook.active
    sheet.title = sheet_title(sheet_name, taken, "Kalemler")
    _write_sheet(sheet, df, convert_numbers, convert_dates)

    if company_column and company_column in df.columns and len(df):
        labels = ["" if _is_blank(value) else " ".join(str(value).split()) for value in df[company_column]]
        groups: dict[str, list[int]] = {}
        for position, label in enumerate(labels):
            groups.setdefault(label, []).append(position)
        ordered = sorted((label for label in groups if label), key=turkish_sort_key)
        if "" in groups:
            ordered.append("")  # firması belirsiz satırlar en sonda
        for label in ordered:
            part = workbook.create_sheet(sheet_title(label or "Firma_Belirsiz", taken, "Firma"))
            _write_sheet(part, df.iloc[groups[label]], convert_numbers, convert_dates)
            part.sheet_properties.tabColor = "8B5CF6"
        sheet.sheet_properties.tabColor = "4338CA"

    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()
