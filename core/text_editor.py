"""Metin/tarih değiştirme, metin silme, yeni metin ekleme ve boya temizleme.

Tüm işlemler bellekte, tamamen çevrimdışı yapılır. Türkçe karakterlerin
(İ, Ş, Ğ, Ü, Ö, Ç) kusursuz görünmesi için Windows'un Arial yazı tipi
(``C:\\Windows\\Fonts\\arial.ttf``) kullanılır; bulunamazsa ``helv`` devreye girer.
"""

from __future__ import annotations

import io
import os
import re
import warnings
from collections import Counter
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Iterable, Iterator

import numpy as np
from PIL import Image

try:  # PyMuPDF'in güncel adı "pymupdf"; eski sürümlerde yalnızca "fitz" bulunur
    import pymupdf as fitz
except ImportError:  # pragma: no cover
    import fitz

from .ocr_helper import (
    OCR_DPI,
    OcrLine,
    OcrMatch,
    OcrWord,
    erase_ink,
    erase_region,
    find_phrase,
    is_scanned_page,
    measure_ink,
    ocr_available,
    ocr_pages,
    rect_to_pixels,
    render_page_image,
    sample_ink_color,
    sample_local_bg_color,
)
from .splitter import PdfError, open_pdf

ARIAL_PATH = r"C:\Windows\Fonts\arial.ttf"
ARIAL_BOLD_PATH = r"C:\Windows\Fonts\arialbd.ttf"

MODE_REPLACE = "replace"
MODE_DELETE = "delete"

POSITION_PRESETS = (
    "Sağ Üst Köşe",
    "Sol Üst Köşe",
    "Sağ Alt Köşe",
    "Sol Alt Köşe",
    "Sayfa Ortası",
)
TEXT_COLORS: dict[str, tuple[float, float, float]] = {
    "Siyah": (0.0, 0.0, 0.0),
    "Koyu Mavi": (0.06, 0.16, 0.45),
    "Kırmızı": (0.80, 0.07, 0.07),
}

_WHITE = (1.0, 1.0, 1.0)
_SAMPLE_SCALE = 2.0  # arka plan rengi örneklemesi için render ölçeği


# --------------------------------------------------------------------------- #
# Raporlar
# --------------------------------------------------------------------------- #
@dataclass
class EditReport:
    """Metin değiştirme / silme / ekleme sonucu."""

    count: int = 0
    pages: list[int] = field(default_factory=list)  # 1 tabanlı
    warnings: list[str] = field(default_factory=list)
    ocr_pages: list[int] = field(default_factory=list)  # OCR ile işlenen (taranmış) sayfalar


@dataclass
class CleanReport:
    """Boya temizleme sonucu."""

    annotations: int = 0
    fills: int = 0
    pages: list[int] = field(default_factory=list)  # 1 tabanlı
    warnings: list[str] = field(default_factory=list)

    @property
    def count(self) -> int:
        return self.annotations + self.fills


# --------------------------------------------------------------------------- #
# Ortak yardımcılar
# --------------------------------------------------------------------------- #
def _page_indexes(doc: fitz.Document, pages: Iterable[int] | None) -> list[int]:
    """0 tabanlı sayfa listesini doğrular; ``None`` tüm sayfalar demektir."""
    if pages is None:
        return list(range(doc.page_count))
    return sorted({int(p) for p in pages if 0 <= int(p) < doc.page_count})


def _normalize_rotation(page: fitz.Page) -> None:
    """Döndürülmüş sayfayı görünümü bozmadan 0°'ye çevirir; koordinatlar görünenle eşleşir."""
    if page.rotation and hasattr(page, "remove_rotation"):
        page.remove_rotation()


def _save(doc: fitz.Document) -> bytes:
    return doc.tobytes(garbage=4, deflate=True)


# Arial'de aynı glifi paylaşan karakterler: MuPDF, metni geri okurken boşluğu
# "bölünemez boşluk", tireyi "yumuşak tire" olarak eşler. Eklediğimiz yazı tipinin
# ToUnicode tablosunu düzelterek metnin doğru aranıp kopyalanmasını sağlarız.
_TOUNICODE_FIXES = {b"00a0": b"0020", b"00ad": b"002d", b"037e": b"003b"}
_TOUNICODE_RE = re.compile(rb"(?m)^(<([0-9a-f]{4})>(?: <\2>)?) <(00a0|00ad|037e)>$")


def _fix_inserted_fonts(doc: fitz.Document, page: fitz.Page) -> None:
    """FixPDF'in sayfaya eklediği Arial yazı tipinin karakter eşlemesini düzeltir."""
    try:
        for font in page.get_fonts():
            if not str(font[4]).startswith("fixarial"):
                continue
            kind, value = doc.xref_get_key(font[0], "ToUnicode")
            if kind != "xref":
                continue
            xref = int(value.split()[0])
            stream = doc.xref_stream(xref)
            fixed = _TOUNICODE_RE.sub(
                lambda m: m.group(1) + b" <" + _TOUNICODE_FIXES[m.group(3)] + b">", stream
            )
            if fixed != stream:
                doc.update_stream(xref, fixed)
    except Exception:  # noqa: BLE001 - yalnızca kozmetik bir iyileştirme
        pass


class _FontKit:
    """Türkçe destekli yazı tipi (Arial) ve ölçüm yardımcıları."""

    def __init__(self, bold: bool) -> None:
        path = ARIAL_BOLD_PATH if bold and os.path.isfile(ARIAL_BOLD_PATH) else ARIAL_PATH
        if os.path.isfile(path):
            self.fontfile: str | None = path
            self.fontname = "fixarialbd" if path == ARIAL_BOLD_PATH else "fixarial"
            self.font = fitz.Font(fontfile=path)
        else:  # Windows dışı ortam: yerleşik Helvetica'ya düş
            self.fontfile = None
            self.fontname = "hebo" if bold else "helv"
            self.font = fitz.Font(self.fontname)

    def width(self, text: str, size: float) -> float:
        return self.font.text_length(text, fontsize=size)

    @property
    def ascender(self) -> float:
        return self.font.ascender

    @property
    def descender(self) -> float:
        return abs(self.font.descender)

    def _resource_name(self, page: fitz.Page) -> str:
        """Sayfada kullanılacak yazı tipi adı.

        Belge daha önce küçültüldüyse eklediğimiz Arial yalnızca o an kullanılan
        harflere indirgenmiştir ("ABCDEF+Arial"); o kaynağa yeni metin yazılırsa
        eksik harfler görünmez. Bu durumda tam yazı tipi yeni bir adla eklenir.
        """
        if not self.fontfile:
            return self.fontname
        try:
            taken = {font[4]: str(font[3]) for font in page.get_fonts()}
        except Exception:  # noqa: BLE001
            return self.fontname
        name, version = self.fontname, 1
        while name in taken and "+" in taken[name]:
            version += 1
            name = f"{self.fontname}v{version}"
        return name

    def insert(self, page: fitz.Page, point, text: str, size: float, color) -> None:
        kwargs = {"fontsize": size, "fontname": self._resource_name(page), "color": color}
        if self.fontfile:
            kwargs["fontfile"] = self.fontfile
        page.insert_text(point, text, **kwargs)


@lru_cache(maxsize=2)
def _font(bold: bool = False) -> _FontKit:
    return _FontKit(bold)


# --------------------------------------------------------------------------- #
# 1) Bul ve değiştir / metni tamamen sil
# --------------------------------------------------------------------------- #
@dataclass
class _Style:
    size: float
    color: tuple[float, float, float]
    baseline: float
    bold: bool


def _text_lines(page: fitz.Page) -> list[tuple[fitz.Rect, list[dict]]]:
    lines: list[tuple[fitz.Rect, list[dict]]] = []
    for block in page.get_text("dict").get("blocks", []):
        if block.get("type") != 0:
            continue
        for line in block.get("lines", []):
            lines.append((fitz.Rect(line["bbox"]), line.get("spans", [])))
    return lines


def _overlap_area(a: fitz.Rect, b) -> float:
    x0, y0, x1, y1 = b
    width = min(a.x1, x1) - max(a.x0, x0)
    height = min(a.y1, y1) - max(a.y0, y0)
    return width * height if width > 0 and height > 0 else 0.0


def _style_for(lines, rect: fitz.Rect) -> _Style:
    """Bulunan metnin punto, renk, satır taban çizgisi ve kalınlık bilgisini çıkarır."""
    best: dict | None = None
    best_area = 0.0
    for line_rect, spans in lines:
        if not line_rect.intersects(rect):
            continue
        for span in spans:
            area = _overlap_area(rect, span["bbox"])
            if area > best_area:
                best, best_area = span, area

    if best is None:
        height = rect.height
        return _Style(size=max(4.0, height * 0.75), color=(0, 0, 0),
                      baseline=rect.y1 - height * 0.22, bold=False)

    value = int(best.get("color", 0))
    color = (((value >> 16) & 255) / 255, ((value >> 8) & 255) / 255, (value & 255) / 255)
    bold = bool(int(best.get("flags", 0)) & 16) or "bold" in str(best.get("font", "")).lower()
    return _Style(size=float(best["size"]), color=color,
                  baseline=float(best["origin"][1]), bold=bold)


def _removal_band(lines, rect: fitz.Rect) -> fitz.Rect:
    """Yalnızca hedef satırın harflerine değen dikey bandı hesaplar.

    MuPDF, redaksiyon dikdörtgenine değen her karakteri siler. Satır kutuları
    komşu satırlarla çoğu zaman birkaç punto örtüştüğü için dikdörtgen,
    üst/alt satırlara taşmayacak şekilde daraltılır.
    """
    y0, y1 = rect.y0, rect.y1
    center = (y0 + y1) / 2
    neighbours = [
        lr for lr, _ in lines
        if lr.x0 < rect.x1 and lr.x1 > rect.x0 and lr.y0 < rect.y1 and lr.y1 > rect.y0
    ]
    if neighbours:
        own = min(neighbours, key=lambda lr: abs((lr.y0 + lr.y1) / 2 - center))
        for lr in neighbours:
            if lr is own:
                continue
            if (lr.y0 + lr.y1) / 2 < center:
                y0 = max(y0, lr.y1 + 0.2)
            else:
                y1 = min(y1, lr.y0 - 0.2)
    if y1 - y0 < 1.0:
        y0, y1 = center - 0.5, center + 0.5
    inset = min(0.3, rect.width / 4)
    return fitz.Rect(rect.x0 + inset, y0, rect.x1 - inset, y1)


def _sample_background(pix: fitz.Pixmap, rect: fitz.Rect, text_color) -> tuple[float, float, float]:
    """Metnin arkasındaki zemin rengini örnekler (bulunamazsa beyaz).

    Kutunun içindeki ve hemen çevresindeki pikseller renk kovalarına ayrılır;
    yazı rengine yakın olanlar atılır ve en sık görülen zemin rengi seçilir.
    """
    scale = _SAMPLE_SCALE
    x0 = max(0, int((rect.x0 - 1.5) * scale))
    y0 = max(0, int((rect.y0 - 1.5) * scale))
    x1 = min(pix.width, int((rect.x1 + 1.5) * scale) + 1)
    y1 = min(pix.height, int((rect.y1 + 1.5) * scale) + 1)
    if x1 <= x0 or y1 <= y0 or pix.n < 3:
        return _WHITE

    samples, stride, n = pix.samples, pix.stride, pix.n
    tr, tg, tb = (int(c * 255) for c in text_color)
    buckets: Counter = Counter()
    sums: dict[tuple[int, int, int], list[int]] = {}

    for y in range(y0, y1):
        row = samples[y * stride + x0 * n: y * stride + x1 * n]
        for i in range(0, len(row), n):
            r, g, b = row[i], row[i + 1], row[i + 2]
            if abs(r - tr) + abs(g - tg) + abs(b - tb) < 90:
                continue  # yazının kendi mürekkebi
            key = (r >> 3, g >> 3, b >> 3)
            buckets[key] += 1
            acc = sums.setdefault(key, [0, 0, 0])
            acc[0] += r
            acc[1] += g
            acc[2] += b

    if not buckets:
        return _WHITE
    key, total = buckets.most_common(1)[0]
    r, g, b = (value / total / 255 for value in sums[key])
    if min(r, g, b) > 0.985:
        return _WHITE
    return (r, g, b)


def _group_hits(page: fitz.Page, rects: list[fitz.Rect], needle: str) -> list[list[fitz.Rect]]:
    """Satır sonunda bölünen eşleşmelerin parçalarını tek bir eşleşmede toplar."""
    def norm(text: str) -> str:
        return re.sub(r"\s+", "", text).casefold()

    target = len(norm(needle))
    groups: list[list[fitz.Rect]] = []
    pending: list[fitz.Rect] = []
    gathered = 0
    for rect in rects:
        length = len(norm(page.get_textbox(rect) or ""))
        if not pending and length >= target * 0.8:
            groups.append([rect])
            continue
        pending.append(rect)
        gathered += length
        if gathered >= target * 0.8:
            groups.append(pending)
            pending, gathered = [], 0
    groups.extend([rect] for rect in pending)
    return groups


def _available_width(words, rect: fitz.Rect, page_width: float) -> float:
    """Yeni metnin, sağındaki kelimeye/sayfa kenarına kadar kullanabileceği genişlik."""
    limit = page_width - 12.0
    center = (rect.y0 + rect.y1) / 2
    for wx0, wy0, wx1, wy1, *_ in words:
        if wy0 <= center <= wy1 and wx1 > rect.x1 + 0.5:
            # Eşleşme bir kelimenin ortasındaysa kelimenin kalanı hemen bitişiktir
            start = wx0 if wx0 >= rect.x1 - 0.5 else rect.x1
            limit = min(limit, start - 1.0)
    return max(limit - rect.x0, rect.width)


@dataclass
class _Hit:
    rect: fitz.Rect
    style: _Style
    background: tuple[float, float, float]
    first: bool                                  # eşleşmenin ilk parçası mı (yeni metin buraya yazılır)
    follower: tuple[float, str] | None = None    # hemen sağındaki karakter (x, harf)


def _line_chars(page: fitz.Page, baseline: float) -> list[tuple[float, str]]:
    """Verilen taban çizgisindeki (boşluk dışı) karakterleri soldan sağa döndürür."""
    clip = fitz.Rect(page.rect.x0, baseline - 40, page.rect.x1, baseline + 15)
    chars: list[tuple[float, str]] = []
    for block in page.get_text("rawdict", clip=clip).get("blocks", []):
        if block.get("type") != 0:
            continue
        for line in block.get("lines", []):
            for span in line.get("spans", []):
                for char in span.get("chars", []):
                    if abs(char["origin"][1] - baseline) <= 1.0 and char["c"].strip():
                        chars.append((char["origin"][0], char["c"]))
    chars.sort()
    return chars


def _shift_of(page: fitz.Page, hit: _Hit) -> float | None:
    """Eşleşmenin sağındaki metnin, silme işleminden sonra ne kadar sola kaydığını ölçer."""
    if hit.follower is None:
        return None
    for x, char in _line_chars(page, hit.style.baseline):
        if x >= hit.rect.x0 - 0.3:
            return hit.follower[0] - x if char == hit.follower[1] else None
    return None


def _array_numbers(data: bytes) -> list[list]:
    """İçerik akışındaki dizi (TJ) içi büyük sayıları [başlangıç, bitiş, değer] olarak listeler."""
    found: list[list] = []
    depth = 0
    for kind, start, end, value in _tokenize(data):
        if kind == _T_BRACKET:
            depth = depth + 1 if value == b"[" else max(0, depth - 1)
        elif kind == _T_NUM and depth and abs(value) >= 50:
            found.append([start, end, value])
    return found


def _restore_following_text(doc: fitz.Document, page: fitz.Page, hits: list[_Hit]) -> fitz.Page:
    """Silinen metnin sağında kalan yazıyı özgün konumuna geri taşır.

    MuPDF, bir metin parçasını kaldırırken ilk harfin genişliğini telafi etmez;
    aynı satırın devamı bir harf kadar sola kayar. Bu işlev kaymayı ölçer,
    içerik akışındaki ilgili aralık değerini düzeltir ve sonucu doğrular;
    doğrulanamayan değişiklik geri alınır.
    """
    pending = sorted(
        (h for h in hits if h.follower is not None),
        key=lambda h: (round(h.style.baseline), h.rect.x0),
    )
    streams: dict[int, list] | None = None  # xref -> [veri, sayılar]
    for hit in pending:
        shift = _shift_of(page, hit)
        width = hit.rect.width
        if shift is None or abs(shift) < 0.05 or width - shift < 0.5:
            continue
        if streams is None:
            streams = {}
            for xref in page.get_contents():
                raw = doc.xref_stream(xref)
                if raw:
                    streams[xref] = [bytes(raw), _array_numbers(raw)]

        expected = -(width - shift) / max(hit.style.size, 0.1) * 1000
        options = sorted(
            (
                (abs(number[2] - expected), xref, number)
                for xref, (_, numbers) in streams.items()
                for number in numbers
                if number[2] * expected > 0 and abs(number[2] - expected) <= 0.25 * abs(expected)
            ),
            key=lambda option: option[0],
        )[:8]

        for _, xref, number in options:
            start, end, value = number
            old_data = streams[xref][0]
            new_value = value * width / (width - shift)
            token = f"{new_value:.4f}".rstrip("0").rstrip(".").encode("ascii")
            new_data = old_data[:start] + token + old_data[end:]
            doc.update_stream(xref, new_data)
            page = doc.reload_page(page)
            remaining = _shift_of(page, hit)
            if remaining is not None and abs(remaining) < 0.06:
                delta = len(token) - (end - start)
                for other in streams[xref][1]:
                    if other[0] > start:
                        other[0] += delta
                        other[1] += delta
                number[1], number[2] = end + delta, new_value
                streams[xref][0] = new_data
                break
            doc.update_stream(xref, old_data)
            page = doc.reload_page(page)
    return page


_MIN_SHRINK = 0.5  # yeni metin sığmazsa yazı en fazla yarı boyuta kadar küçültülür


def _shrink_warning(index: int, tight: bool) -> str:
    if tight:
        return (f"Sayfa {index + 1}: Yeni metin ayrılan alandan uzun; yazı küçültüldü ancak "
                "yanındaki yazıyla üst üste gelebilir. Daha kısa bir metin deneyin.")
    return f"Sayfa {index + 1}: Yeni metin alana sığmadığı için yazı boyutu küçültüldü."


def _edit_native(
    doc: fitz.Document, page: fitz.Page, rects: list[fitz.Rect], needle: str,
    new_text: str, mode: str, report: EditReport, index: int,
) -> tuple[fitz.Page, int]:
    """Seçilebilir (gerçek) metindeki eşleşmeleri kaldırır / değiştirir."""
    lines = _text_lines(page)
    words = page.get_text("words")
    pix = page.get_pixmap(
        matrix=fitz.Matrix(_SAMPLE_SCALE, _SAMPLE_SCALE), alpha=False, annots=False
    )

    hits: list[_Hit] = []
    chars_cache: dict[float, list[tuple[float, str]]] = {}
    for group in _group_hits(page, rects, needle):
        for position, rect in enumerate(group):
            style = _style_for(lines, rect)
            hit = _Hit(rect, style, _sample_background(pix, rect, style.color), position == 0)
            key = round(style.baseline, 1)
            if key not in chars_cache:
                chars_cache[key] = _line_chars(page, style.baseline)
            hit.follower = next((c for c in chars_cache[key] if c[0] >= rect.x1 - 0.3), None)
            hits.append(hit)
            page.add_redact_annot(_removal_band(lines, rect), fill=False, cross_out=False)

    # Yalnızca metin karakterlerini kaldır; görseller ve çizgiler korunur
    page.apply_redactions(
        images=fitz.PDF_REDACT_IMAGE_NONE, graphics=fitz.PDF_REDACT_LINE_ART_NONE
    )
    page = _restore_following_text(doc, page, hits)

    # Eşleşmenin kutusunu örneklenen zemin rengiyle kapat
    for hit in hits:
        rect, style = hit.rect, hit.style
        top = max(rect.y0, style.baseline - style.size * 0.88)
        bottom = min(rect.y1, style.baseline + style.size * 0.24)
        if bottom - top < 1.0:
            top, bottom = rect.y0, rect.y1
        page.draw_rect(fitz.Rect(rect.x0, top, rect.x1, bottom), color=None,
                       fill=hit.background, width=0, overlay=True)

    inserts = [hit for hit in hits if hit.first]
    if mode == MODE_REPLACE:
        shrunk = tight = False
        for hit in inserts:
            rect, style = hit.rect, hit.style
            kit = _font(style.bold)
            size = style.size
            needed = kit.width(new_text, size)
            available = _available_width(words, rect, page.rect.width)
            if needed > available > 0:
                shrunk = True
                tight = tight or needed * _MIN_SHRINK > available
                size = max(size * available / needed, size * _MIN_SHRINK)
            kit.insert(page, fitz.Point(rect.x0, style.baseline), new_text, size, style.color)
        if shrunk:
            report.warnings.append(_shrink_warning(index, tight))
    return page, len(inserts)


# ---- Taranmış (resim) sayfalar: OCR kutularıyla silme / değiştirme ---------- #
_CAP_HEIGHT = 0.716    # Arial: büyük harf / rakam yüksekliği (em)
_X_HEIGHT = 0.519      # küçük harf gövdesi
_ACCENT_HEIGHT = 0.90  # İ, Ö, Ü, Ğ gibi üstü işaretli büyük harfler
_DESCENT = 0.21        # g, p, y, ç, ş kuyrukları
_TALL_CHARS = set("bdfhkltiöüğj()[]{}/\\%&$€₺#@!?")
_DEEP_CHARS = set("gjpqyçşÇŞ()[]{},;")


def _char_extent(ch: str) -> tuple[float, float]:
    """Harfin taban çizgisinin üstünde ve altında kapladığı yükseklik (em, Arial ölçüleri)."""
    if ch in "İÖÜĞ":
        top = _ACCENT_HEIGHT
    elif ch.isupper() or ch.isdigit() or ch in _TALL_CHARS:
        top = _CAP_HEIGHT
    else:
        top = _X_HEIGHT
    return top, (_DESCENT if ch in _DEEP_CHARS else 0.0)


def _percentile(values: list[float], fraction: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(round(fraction * (len(ordered) - 1))))]


def _word_metrics(word, pixel_box, kit: _FontKit) -> tuple[float | None, float, float | None]:
    """Tek bir OCR kelimesi için (ölçülen punto, genişlikten punto, taban çizgisi).

    Punto, harflerin gerçek mürekkep yüksekliğinden ölçülür (OCR kutuları gevşek
    ve eğik olabilir). Ölçüm kelimenin genişliğiyle çelişiyorsa (ör. yazıya değen
    bir tablo çizgisi yüzünden) ``None`` döner.
    """
    by_width = word.rect.width / max(kit.width(word.text, 1.0), 0.01)
    letters = [ch for ch in word.text if ch.isalnum()]
    located = pixel_box(word.rect) if letters else None
    if located is None:
        return None, by_width, None
    pixels, box = located
    scale = (box[3] - box[1]) / max(word.rect.height, 0.1)  # piksel / punto
    heights, bottoms = measure_ink(pixels, box, len(word.text))
    if scale <= 0 or len(heights) < max(1, len(word.text) // 3):
        return None, by_width, None
    extents = [sum(_char_extent(ch)) for ch in letters]
    # Eşikleme, yumuşak kenarlar yüzünden harfi ~1 piksel uzun ölçer
    by_height = (_percentile(heights, 0.5) - 1.0) / scale / _percentile(extents, 0.5)
    bottom = word.rect.y0 + (_percentile(bottoms, 0.5) - box[1]) / scale
    if not word.rect.y0 + 0.4 * word.rect.height <= bottom <= word.rect.y1 + 0.5:
        bottom = None
    if not 0.78 <= by_height / by_width <= 1.3:
        return None, by_width, bottom
    return by_height, by_width, bottom


def _scan_text_metrics(match: OcrMatch, pixel_box) -> tuple[float, float]:
    """Taranmış yazının puntosunu ve taban çizgisini tahmin eder.

    ``pixel_box(rect)`` → ``(pikseller, piksel_kutusu)`` verir. Eşleşen kelimeler
    güvenilir ölçülemezse aynı satırdaki komşu kelimelerin boyutu kullanılır.
    """
    kit = _font(False)
    measured = [_word_metrics(word, pixel_box, kit) for word in match.words]
    sizes = [size for size, _, _ in measured if size]
    if not sizes:
        chosen = {id(word) for word in match.words}
        others = [word for word in match.line.words if id(word) not in chosen and len(word.text) >= 2]
        others.sort(key=lambda word: abs(word.rect.x0 - match.rect.x0))
        sizes = [size for size, _, _ in (_word_metrics(word, pixel_box, kit) for word in others[:6]) if size]
    if not sizes:  # son çare: genişlikten (tarama yazı tipleri Arial'den biraz dardır)
        sizes = [width * 1.08 for _, width, _ in measured]
    size = min(max(_percentile(sizes, 0.5), 4.0), 96.0)

    baseline = measured[0][2]
    if baseline is None:
        first = match.words[0]
        deep = max((_char_extent(ch)[1] for ch in first.text), default=0.0)
        baseline = first.rect.y1 - first.rect.height * 0.06 - deep * size
    return size, baseline


def _available_width_ocr(line: OcrLine, rect: fitz.Rect, page_width: float) -> float:
    limit = page_width - 12.0
    for word in line.words:
        if word.rect.x1 > rect.x1 + 0.5:
            start = word.rect.x0 if word.rect.x0 >= rect.x1 - 0.5 else rect.x1
            # Sonraki kelimeyle arada bir kelime boşluğu kadar yer bırak
            gap = 1.0 if start == rect.x1 else max(1.5, 0.3 * word.rect.height)
            limit = min(limit, start - gap)
    return max(limit - rect.x0, rect.width)


def _match_boxes(match: OcrMatch) -> list[fitz.Rect]:
    """Eşleşmenin kelime kelime kutuları (eğik taramalarda komşu satırlara taşmamak için)."""
    boxes = []
    for word in match.words:
        box = fitz.Rect(max(word.rect.x0, match.rect.x0), word.rect.y0,
                        min(word.rect.x1, match.rect.x1), word.rect.y1)
        if box.width > 0.2 and box.height > 0.2:
            boxes.append(box)
    return boxes or [match.rect]


class _ScanImages:
    """Sayfadaki tarama görsellerine piksel düzeyinde erişim (JPEG, yerinde düzenleme)."""

    def __init__(self, doc: fitz.Document, page: fitz.Page) -> None:
        self.doc, self.page = doc, page
        try:
            self.infos = [info for info in page.get_image_info(xrefs=True)]
        except Exception:  # noqa: BLE001
            self.infos = []
        self._usage: Counter | None = None
        self._open: dict[int, tuple[Image.Image, np.ndarray] | None] = {}
        self.dirty: set[int] = set()

    def _shared(self, xref: int) -> bool:
        """Görsel başka bir sayfada da kullanılıyor mu? (öyleyse değiştirmek diğerlerini de etkiler)"""
        if self._usage is None:
            self._usage = Counter()
            for number in range(self.doc.page_count):
                for xref_ in {image[0] for image in self.doc.get_page_images(number)}:
                    self._usage[xref_] += 1
        return self._usage[xref] > 1 or sum(1 for info in self.infos if info["xref"] == xref) > 1

    def _load(self, xref: int) -> tuple[Image.Image, np.ndarray] | None:
        if xref in self._open:
            return self._open[xref]
        loaded = None
        try:
            doc = self.doc
            plain = (
                doc.xref_get_key(xref, "Filter") == ("name", "/DCTDecode")
                and all(doc.xref_get_key(xref, key)[0] == "null"
                        for key in ("SMask", "Mask", "Decode", "ImageMask"))
                and not self._shared(xref)
            )
            if plain:
                image = Image.open(io.BytesIO(doc.xref_stream_raw(xref)))
                if image.format == "JPEG" and image.mode in ("L", "RGB"):
                    image.load()
                    loaded = (image, np.array(image))
        except Exception:  # noqa: BLE001
            loaded = None
        self._open[xref] = loaded
        return loaded

    def locate(self, rect: fitz.Rect) -> tuple[int, np.ndarray, tuple[float, float, float, float], bool] | None:
        """Kutunun altındaki tek görseli ve kutunun o görseldeki piksel karşılığını bulur.

        Son değer görselin dik durup durmadığını bildirir (yan taranıp sayfa
        döndürülerek düzeltilmiş belgelerde görsel 90° dönüktür).
        """
        under = [info for info in self.infos if fitz.Rect(info["bbox"]).intersects(rect)]
        if len(under) != 1 or under[0]["xref"] <= 0 or not fitz.Rect(under[0]["bbox"]).contains(rect):
            return None
        info = under[0]
        a, b, c, d, _, _ = info["transform"]
        scale = max(abs(a), abs(b), abs(c), abs(d), 1e-6)
        upright = abs(b) < 1e-3 * scale and abs(c) < 1e-3 * scale
        turned = abs(a) < 1e-3 * scale and abs(d) < 1e-3 * scale
        if not (upright or turned):
            return None
        loaded = self._load(info["xref"])
        if loaded is None:
            return None
        pixels = loaded[1]
        height, width = pixels.shape[:2]
        try:
            inverse = ~fitz.Matrix(info["transform"])
        except Exception:  # noqa: BLE001
            return None
        corners = [fitz.Point(x, y) * inverse for x in (rect.x0, rect.x1) for y in (rect.y0, rect.y1)]
        xs = [point.x * width for point in corners]
        ys = [point.y * height for point in corners]
        return info["xref"], pixels, (min(xs), min(ys), max(xs), max(ys)), upright and a > 0 and d > 0

    def erase(self, rect: fitz.Rect) -> bool:
        found = self.locate(rect)
        if found is None:
            return False
        xref, pixels, box, _ = found
        erase_ink(pixels, box, seed=int(box[0]) * 7919 + int(box[1]))
        self.dirty.add(xref)
        return True

    def commit(self) -> None:
        """Düzenlenen görselleri özgün JPEG ayarlarıyla (nicemleme tabloları korunarak) geri yazar."""
        for xref in self.dirty:
            image, pixels = self._open[xref]
            image.paste(Image.fromarray(pixels))
            buffer = io.BytesIO()
            extra = {"icc_profile": image.info["icc_profile"]} if image.info.get("icc_profile") else {}
            try:
                image.save(buffer, "JPEG", quality="keep", subsampling="keep", **extra)
            except Exception:  # noqa: BLE001
                buffer = io.BytesIO()
                image.save(buffer, "JPEG", quality=92, **extra)
            self.doc.update_stream(xref, buffer.getvalue(), compress=False)
            self.doc.xref_set_key(xref, "Filter", "/DCTDecode")
        self.dirty.clear()


class _PixelSource:
    """Taranmış sayfada ölçüm ve renk örnekleme için piksel kaynağı.

    Tarama görseli dik duruyorsa ölçümler doğrudan görselin kendi piksellerinden,
    değilse sayfanın 300 DPI çiziminden yapılır (çizim yalnızca gerekirse üretilir).
    """

    def __init__(self, scans: _ScanImages, page: fitz.Page) -> None:
        self.scans, self.page = scans, page
        self._render: tuple[Image.Image, np.ndarray] | None = None

    def rendered(self) -> tuple[Image.Image, np.ndarray]:
        if self._render is None:
            image = render_page_image(self.page)
            self._render = (image, np.asarray(image))
        return self._render

    def box(self, rect: fitz.Rect) -> tuple[np.ndarray, tuple[float, float, float, float]]:
        located = self.scans.locate(rect)
        if located is not None and located[3]:
            return located[1], located[2]
        return self.rendered()[1], rect_to_pixels(rect)

    def ink(self, rect: fitz.Rect) -> tuple[float, float, float]:
        """Kutudaki yazının mürekkep tonu."""
        pixels, box = self.box(rect)
        crop = pixels[max(0, int(box[1]) - 2):int(box[3]) + 3, max(0, int(box[0]) - 2):int(box[2]) + 3]
        if crop.size == 0:
            return (0.1, 0.1, 0.1)
        return sample_ink_color(Image.fromarray(crop), (2, 2, box[2] - box[0] + 2, box[3] - box[1] + 2))


def _edit_scanned(
    doc: fitz.Document, page: fitz.Page, matches: list[OcrMatch],
    new_text: str, mode: str, report: EditReport, index: int,
) -> tuple[fitz.Page, int]:
    """Taranmış sayfadaki eşleşmeleri siler; değiştirme modunda yerine yeni metni yazar.

    Tarama tek bir JPEG görselse yazı görselin içinden gerçekten silinir (pikseller
    çevredeki kâğıt rengiyle doldurulur). Bu mümkün değilse eşleşmenin üstü,
    örneklenen yerel kâğıt rengiyle kapatılır.
    """
    scans = _ScanImages(doc, page)
    source = _PixelSource(scans, page)

    # Ölçümler silmeden ÖNCE yapılır (boyut, taban çizgisi, mürekkep tonu)
    plans: list[tuple[OcrMatch, tuple[float, float, float], float, float]] = []
    for match in matches:
        ink = source.ink(match.rect)
        size, baseline = _scan_text_metrics(match, source.box) if mode == MODE_REPLACE else (0.0, 0.0)
        plans.append((match, ink, size, baseline))

    covers: list[tuple[fitz.Rect, tuple[float, float, float]]] = []
    for match, *_ in plans:
        for box in _match_boxes(match):
            if scans.erase(box):
                continue
            pad = max(0.6, box.height * 0.1)
            cover = fitz.Rect(box.x0 - pad, box.y0 - pad, box.x1 + pad, box.y1 + pad)
            covers.append((cover, sample_local_bg_color(source.rendered()[0], rect_to_pixels(cover))))
    scans.commit()
    for cover, background in covers:
        page.draw_rect(cover, color=None, fill=background, width=0, overlay=True)

    if mode == MODE_REPLACE:
        shrunk = tight = False
        kit = _font(False)
        for match, ink, size, baseline in plans:
            needed = kit.width(new_text, size)
            available = _available_width_ocr(match.line, match.rect, page.rect.width)
            if needed > available > 0:
                shrunk = True
                tight = tight or needed * _MIN_SHRINK > available
                size = max(size * available / needed, size * _MIN_SHRINK)
            kit.insert(page, fitz.Point(match.rect.x0, baseline), new_text, size, ink)
        if shrunk:
            report.warnings.append(_shrink_warning(index, tight))
    return page, len(plans)


def edit_text_in_pdf(
    pdf_bytes: bytes,
    search_text: str,
    replacement: str = "",
    *,
    mode: str = MODE_REPLACE,
    pages: Iterable[int] | None = None,
) -> tuple[bytes, EditReport]:
    """PDF'te metin/tarih bulur; değiştirir (``replace``) ya da tamamen siler (``delete``).

    Önce seçilebilir (gerçek) metin aranır: eşleşmenin karakterleri belgeden
    kaldırılır, kutusu örneklenen zemin rengiyle kapatılır ve değiştirme modunda
    yeni metin aynı konuma, aynı punto ve renkle Arial yazı tipiyle yazılır.
    Taranmış (resim) sayfalarda çevrimdışı OCR ile bulunan kelime kutuları
    kullanılır: yazı kâğıt rengiyle silinir, yeni metin taranmış yazının boyuna
    ve mürekkep tonuna uydurulur.
    ``pages`` 0 tabanlı sayfa listesidir; ``None`` tüm sayfalar demektir.
    """
    needle = (search_text or "").strip()
    new_text = (replacement or "").strip()
    if not needle:
        raise PdfError("Lütfen aranacak metni ya da tarihi yazın.")
    if mode == MODE_REPLACE and not new_text:
        raise PdfError("Yeni metni yazın ya da “Metni Tamamen Sil” modunu seçin.")

    doc = open_pdf(pdf_bytes)
    report = EditReport()
    try:
        indexes = _page_indexes(doc, pages)
        scanned = {index for index in indexes if is_scanned_page(doc[index])}
        if scanned and not ocr_available():
            report.warnings.append(
                f"Taranmış {len(scanned)} sayfa okunamadı: çevrimdışı OCR (Tesseract) kurulu değil."
            )
            scanned = set()
        if scanned:  # önbelleği doldur (sayfalar paralel okunur)
            ocr_pages(doc, sorted(index for index in scanned if not doc[index].rotation))

        for index in indexes:
            page = doc[index]
            if index not in scanned and not page.search_for(needle):
                continue
            _normalize_rotation(page)
            rects = page.search_for(needle)

            matches: list[OcrMatch] = []
            if index in scanned:
                found = find_phrase(ocr_pages(doc, [index])[index], needle)
                # Gerçek metin olarak da bulunan eşleşmeler (ör. daha önce eklenen yazı) iki kez sayılmasın
                matches = [
                    match for match in found
                    if not any(_overlap_area(match.rect, rect) > 0.3 * abs(match.rect) for rect in rects)
                ]
            if not rects and not matches:
                continue

            count = 0
            if rects:
                page, done = _edit_native(doc, page, rects, needle, new_text, mode, report, index)
                count += done
            if matches:
                page, done = _edit_scanned(doc, page, matches, new_text, mode, report, index)
                count += done
                report.ocr_pages.append(index + 1)
            if mode == MODE_REPLACE:
                _fix_inserted_fonts(doc, page)

            report.count += count
            report.pages.append(index + 1)

        if not report.count:
            return pdf_bytes, report
        return _save(doc), report
    finally:
        doc.close()


# --------------------------------------------------------------------------- #
# 1b) Fareyle seçilen alanı silme / alana metin yazma · sayfadaki kelimeler
# --------------------------------------------------------------------------- #
SOURCE_TEXT = "metin"   # seçilebilir (gerçek) metinden gelen kelime
SOURCE_OCR = "ocr"      # taranmış sayfada OCR ile okunan kelime

_MIN_BOX_PT = 2.0         # bundan küçük kutular yanlışlıkla yapılmış tıklama sayılır
_MIN_PATCH_PIXELS = 12    # bundan az piksel değişiyorsa yama eklemeye değmez
_PATCH_MARGIN_PT = 36.0   # kâğıt rengi ve tablo çizgisi tespiti için kutunun çevresinden alınan pay
_LINE_SPACING = 1.2
_ORIGIN_SHIFT = {"left": 0.0, "top": 0.0, "center": 0.5, "right": 1.0, "bottom": 1.0}

Box = tuple[float, float, float, float]


def canvas_box_to_pdf(
    box: tuple[float, float, float, float],
    canvas_size: tuple[float, float],
    page_size: tuple[float, float],
) -> Box | None:
    """Önizlemede çizilen kutuyu (sol, üst, genişlik, yükseklik — piksel) PDF puntosuna çevirir.

    Önizleme sayfanın tamamını gösterdiği için ölçek ``sayfa genişliği / önizleme
    genişliği``dir. Ters yöne çizilen kutular düzeltilir, sayfa dışına taşan
    kısımlar kırpılır; çok küçük kutular (yanlışlıkla tıklama) için ``None`` döner.
    Sonuç ``(x0, y0, x1, y1)`` olup sayfanın sol üst köşesinden ölçülür.
    """
    canvas_w, canvas_h = canvas_size
    page_w, page_h = page_size
    if canvas_w <= 0 or canvas_h <= 0 or page_w <= 0 or page_h <= 0:
        return None
    scale_x, scale_y = page_w / canvas_w, page_h / canvas_h
    left, top, width, height = (float(value) for value in box)
    x0, x1 = sorted((left * scale_x, (left + width) * scale_x))
    y0, y1 = sorted((top * scale_y, (top + height) * scale_y))
    x0, x1 = min(max(x0, 0.0), page_w), min(max(x1, 0.0), page_w)
    y0, y1 = min(max(y0, 0.0), page_h), min(max(y1, 0.0), page_h)
    if x1 - x0 < _MIN_BOX_PT or y1 - y0 < _MIN_BOX_PT:
        return None
    return (round(x0, 2), round(y0, 2), round(x1, 2), round(y1, 2))


def pdf_rect_to_canvas(rect: Box, canvas_size: tuple[float, float], page_size: tuple[float, float]) -> Box:
    """PDF punto kutusunu önizleme pikseline çevirir: ``(sol, üst, genişlik, yükseklik)``."""
    scale_x, scale_y = canvas_size[0] / page_size[0], canvas_size[1] / page_size[1]
    x0, y0, x1, y1 = rect
    return (x0 * scale_x, y0 * scale_y, (x1 - x0) * scale_x, (y1 - y0) * scale_y)


def canvas_objects_to_rects(
    drawing: dict | None, canvas_size: tuple[float, float], page_size: tuple[float, float]
) -> list[Box]:
    """Çizim alanının (Fabric.js) nesne listesindeki dikdörtgenleri PDF kutularına çevirir."""
    rects: list[Box] = []
    for item in (drawing or {}).get("objects") or []:
        if "rect" not in str(item.get("type", "")).lower():
            continue
        try:
            width = float(item.get("width", 0)) * float(item.get("scaleX", 1) or 1)
            height = float(item.get("height", 0)) * float(item.get("scaleY", 1) or 1)
            left = float(item.get("left", 0)) - _ORIGIN_SHIFT.get(item.get("originX", "left"), 0.0) * width
            top = float(item.get("top", 0)) - _ORIGIN_SHIFT.get(item.get("originY", "top"), 0.0) * height
        except (TypeError, ValueError):
            continue
        rect = canvas_box_to_pdf((left, top, width, height), canvas_size, page_size)
        if rect is not None:
            rects.append(rect)
    return rects


@dataclass
class PageWord:
    """Sayfada tespit edilen tek bir kelime (kelime seçici için)."""

    text: str
    rect: Box                 # punto, görünen sayfanın sol üst köşesinden
    line: int                 # 1 tabanlı satır numarası (yukarıdan aşağı)
    source: str               # SOURCE_TEXT ya da SOURCE_OCR
    ocr_word: OcrWord | None = field(default=None, repr=False, compare=False)
    ocr_line: OcrLine | None = field(default=None, repr=False, compare=False)


def _open_page(doc: fitz.Document, page_index: int) -> fitz.Page:
    if not 0 <= int(page_index) < doc.page_count:
        raise PdfError("Sayfa bulunamadı.")
    page = doc[int(page_index)]
    _normalize_rotation(page)
    return page


def _median(values: list[float]) -> float:
    ordered = sorted(values)
    return ordered[len(ordered) // 2]


def _collect_words(doc: fitz.Document, page: fitz.Page, index: int) -> list[PageWord]:
    """Sayfadaki tüm kelimeler, okuma sırasıyla (döndürmesi giderilmiş sayfa bekler).

    Seçilebilir metnin kelimeleri doğrudan alınır; taranmış sayfalarda OCR
    kelimeleri eklenir (sonradan eklenmiş gerçek metinle çakışanlar atlanır).
    """
    groups: list[list] = []  # [dikey merkez, yükseklik, kelimeler]
    native: list[PageWord] = []
    for x0, y0, x1, y1, text, *_ in page.get_text("words"):
        text = (text or "").strip()
        if text and x1 - x0 > 0 and y1 - y0 > 0:
            native.append(PageWord(text, (x0, y0, x1, y1), 0, SOURCE_TEXT))
    native.sort(key=lambda word: ((word.rect[1] + word.rect[3]) / 2, word.rect[0]))
    for word in native:
        center, height = (word.rect[1] + word.rect[3]) / 2, word.rect[3] - word.rect[1]
        if groups and abs(center - groups[-1][0]) <= 0.5 * min(height, groups[-1][1]):
            groups[-1][2].append(word)
        else:
            groups.append([center, height, [word]])

    if is_scanned_page(page) and ocr_available():
        taken = [fitz.Rect(word.rect) for word in native]
        for line in ocr_pages(doc, [index])[index].lines:
            words = [
                PageWord(word.text, tuple(word.rect), 0, SOURCE_OCR, word, line)
                for word in line.words
                if not any(_overlap_area(word.rect, rect) > 0.3 * abs(word.rect) for rect in taken)
            ]
            if words:
                groups.append([
                    _median([(word.rect[1] + word.rect[3]) / 2 for word in words]),
                    _median([word.rect[3] - word.rect[1] for word in words]),
                    words,
                ])

    groups.sort(key=lambda group: group[0])
    merged: list[list] = []
    for center, height, words in groups:
        if merged and abs(center - merged[-1][0]) <= 0.4 * min(height, merged[-1][1]):
            merged[-1][2].extend(words)
        else:
            merged.append([center, height, list(words)])
    ordered: list[PageWord] = []
    for number, (_, _, words) in enumerate(merged, start=1):
        for word in sorted(words, key=lambda item: item.rect[0]):
            word.line = number
            ordered.append(word)
    return ordered


def list_page_words(pdf_bytes: bytes, page_index: int) -> list[PageWord]:
    """Sayfada tespit edilen tüm kelimeleri okuma sırasıyla döndürür.

    Seçilebilir metin doğrudan, taranmış sayfalar çevrimdışı OCR ile okunur.
    Kutular görünen sayfanın sol üst köşesinden punto cinsindendir.
    """
    doc = open_pdf(pdf_bytes)
    try:
        return _collect_words(doc, _open_page(doc, page_index), int(page_index))
    finally:
        doc.close()


def edit_word_in_pdf(
    pdf_bytes: bytes,
    page_index: int,
    rect: Box,
    replacement: str = "",
    *,
    mode: str = MODE_DELETE,
) -> tuple[bytes, EditReport]:
    """Kelime seçiciden seçilen tek bir kelimeyi siler ya da değiştirir.

    ``rect`` kelimenin ``list_page_words`` ile bildirilen kutusudur; yalnızca o
    konumdaki kelime etkilenir (aynı kelimenin sayfadaki diğer geçişleri değişmez).
    """
    new_text = (replacement or "").strip()
    if mode == MODE_REPLACE and not new_text:
        raise PdfError("Lütfen seçili kelimenin yerine yazılacak metni girin.")

    doc = open_pdf(pdf_bytes)
    report = EditReport()
    try:
        index = int(page_index)
        page = _open_page(doc, index)
        target = fitz.Rect(rect)
        best: PageWord | None = None
        best_score = 0.0
        for word in _collect_words(doc, page, index):
            box = fitz.Rect(word.rect)
            union = abs(box | target)
            score = _overlap_area(box, target) / union if union > 0 else 0.0
            if score > best_score:
                best, best_score = word, score
        if best is None or best_score < 0.5:
            raise PdfError("Seçilen kelime sayfada bulunamadı. Kelimeyi listeden yeniden seçin.")

        if best.source == SOURCE_OCR:
            match = OcrMatch(rect=fitz.Rect(best.rect), text=best.text, words=[best.ocr_word], line=best.ocr_line)
            page, count = _edit_scanned(doc, page, [match], new_text, mode, report, index)
            report.ocr_pages.append(index + 1)
        else:
            page, count = _edit_native(doc, page, [fitz.Rect(best.rect)], best.text, new_text, mode, report, index)
        if not count:
            return pdf_bytes, report
        if mode == MODE_REPLACE:
            _fix_inserted_fonts(doc, page)
        report.count = count
        report.pages.append(index + 1)
        return _save(doc), report
    finally:
        doc.close()


@dataclass
class _CharRun:
    """Seçili alanın içinde kalan, aynı satırdaki ardışık karakterler."""

    rect: fitz.Rect
    style: _Style
    horizontal: bool
    boxes: list[fitz.Rect]


def _char_runs(page: fitz.Page, rect: fitz.Rect) -> list[_CharRun]:
    """Merkezi ``rect`` içinde kalan karakterleri satır satır gruplar.

    Bir harf, kutu onun yalnızca kenarına değiyorsa seçilmiş sayılmaz; böylece
    özensiz çizilen bir kutu komşu harfleri yarım yamalak silmez.
    """
    runs: list[_CharRun] = []
    for block in page.get_text("rawdict").get("blocks", []):
        if block.get("type") != 0:
            continue
        for line in block.get("lines", []):
            if not fitz.Rect(line["bbox"]).intersects(rect):
                continue
            dir_x, dir_y = line.get("dir", (1.0, 0.0))
            horizontal = abs(dir_y) < 0.02 and dir_x > 0
            current: _CharRun | None = None
            for span in line.get("spans", []):
                value = int(span.get("color", 0))
                color = (((value >> 16) & 255) / 255, ((value >> 8) & 255) / 255, (value & 255) / 255)
                bold = bool(int(span.get("flags", 0)) & 16) or "bold" in str(span.get("font", "")).lower()
                for char in span.get("chars", []):
                    box = fitz.Rect(char["bbox"])
                    visible = bool(char["c"].strip())
                    center_x, center_y = (box.x0 + box.x1) / 2, (box.y0 + box.y1) / 2
                    if not (rect.x0 <= center_x <= rect.x1 and rect.y0 <= center_y <= rect.y1):
                        if visible:
                            current = None  # seçilmeyen görünür bir harf diziyi böler
                        continue
                    if current is None:
                        if not visible:
                            continue  # dizi boşlukla başlamaz
                        style = _Style(size=float(span["size"]), color=color,
                                       baseline=float(char["origin"][1]), bold=bold)
                        current = _CharRun(fitz.Rect(box), style, horizontal, [box])
                        runs.append(current)
                    else:
                        current.rect |= box
                        current.boxes.append(box)
    return runs


def _strip_area_text(doc: fitz.Document, page: fitz.Page, rect: fitz.Rect) -> tuple[fitz.Page, int]:
    """Alanın içindeki seçilebilir metni belgeden gerçekten kaldırır (görsel ve çizgiler kalır)."""
    runs = _char_runs(page, rect)
    if not runs:
        return page, 0
    lines = _text_lines(page)
    hits: list[_Hit] = []
    chars_cache: dict[float, list[tuple[float, str]]] = {}
    for run in runs:
        if run.horizontal:
            hit = _Hit(run.rect, run.style, _WHITE, True)
            key = round(run.style.baseline, 1)
            if key not in chars_cache:
                chars_cache[key] = _line_chars(page, run.style.baseline)
            hit.follower = next((c for c in chars_cache[key] if c[0] >= run.rect.x1 - 0.3), None)
            hits.append(hit)
            page.add_redact_annot(_removal_band(lines, run.rect), fill=False, cross_out=False)
        else:  # dönük yazı: her harfin ortasına küçük bir işaret yeterlidir
            for box in run.boxes:
                half = max(min(box.width, box.height) * 0.2, 0.2)
                center_x, center_y = (box.x0 + box.x1) / 2, (box.y0 + box.y1) / 2
                page.add_redact_annot(
                    fitz.Rect(center_x - half, center_y - half, center_x + half, center_y + half),
                    fill=False, cross_out=False,
                )
    page.apply_redactions(images=fitz.PDF_REDACT_IMAGE_NONE, graphics=fitz.PDF_REDACT_LINE_ART_NONE)
    return _restore_following_text(doc, page, hits), len(runs)


def _remaining_text_boxes(page: fitz.Page, rect: fitz.Rect) -> list[fitz.Rect]:
    """Alana değen ama seçilmemiş (yerinde kalan) harflerin kutuları."""
    boxes: list[fitz.Rect] = []
    for block in page.get_text("rawdict").get("blocks", []):
        if block.get("type") != 0:
            continue
        for line in block.get("lines", []):
            if not fitz.Rect(line["bbox"]).intersects(rect):
                continue
            for span in line.get("spans", []):
                for char in span.get("chars", []):
                    box = fitz.Rect(char["bbox"])
                    if char["c"].strip() and box.intersects(rect):
                        boxes.append(box)
    return boxes


def _area_patch(page: fitz.Page, rect: fitz.Rect, keep_lines: bool,
                protect_boxes: list[fitz.Rect], seed: int) -> tuple[fitz.Rect, bytes] | None:
    """Alanı sayfanın çiziminde temizler ve değişen bölgeyi yama görseli olarak döndürür.

    Tarama görseli yerinde düzenlenemediğinde (PNG tarama, çizim, dolgu vb.)
    kullanılır: yama, kâğıt rengi çevreden örneklenerek üretilir ve yalnızca
    gerçekten değişen bölgeyi kapsar. Silinecek bir şey yoksa ``None`` döner.
    """
    scale = OCR_DPI / 72.0
    clip = fitz.Rect(rect.x0 - _PATCH_MARGIN_PT, rect.y0 - _PATCH_MARGIN_PT,
                     rect.x1 + _PATCH_MARGIN_PT, rect.y1 + _PATCH_MARGIN_PT) & page.rect
    if clip.is_empty:
        return None
    pix = page.get_pixmap(matrix=fitz.Matrix(scale, scale), clip=clip, alpha=False, annots=False,
                          colorspace=fitz.csRGB)
    pixels = np.frombuffer(pix.samples, np.uint8).reshape(pix.height, pix.width, pix.n)[..., :3].copy()
    origin_x, origin_y = pix.x, pix.y

    protect = None
    if protect_boxes:
        protect = np.zeros(pixels.shape[:2], bool)
        for box in protect_boxes:
            left, top = int(box.x0 * scale) - origin_x, int(box.y0 * scale) - origin_y
            right, bottom = int(box.x1 * scale) + 1 - origin_x, int(box.y1 * scale) + 1 - origin_y
            protect[max(0, top):max(0, bottom), max(0, left):max(0, right)] = True

    pixel_box = (rect.x0 * scale - origin_x, rect.y0 * scale - origin_y,
                 rect.x1 * scale - origin_x, rect.y1 * scale - origin_y)
    count, changed = erase_region(pixels, pixel_box, keep_lines=keep_lines, dpi=OCR_DPI, seed=seed,
                                  protect=protect)
    if count < _MIN_PATCH_PIXELS or changed is None:
        return None
    x0, y0, x1, y1 = changed
    crop = Image.fromarray(pixels[y0:y1, x0:x1])
    buffer = io.BytesIO()
    crop.save(buffer, "PNG", optimize=True)
    if buffer.tell() > 200_000:  # büyük ve dokulu yamalar: dosyayı şişirmemek için yüksek kaliteli JPEG
        buffer = io.BytesIO()
        crop.save(buffer, "JPEG", quality=92, subsampling=0)
    target = fitz.Rect((origin_x + x0) / scale, (origin_y + y0) / scale,
                       (origin_x + x1) / scale, (origin_y + y1) / scale)
    return target, buffer.getvalue()


def _erase_area(doc: fitz.Document, page: fitz.Page, rect: fitz.Rect, keep_lines: bool,
                seed: int) -> tuple[fitz.Page, bool]:
    """Seçili alandaki her şeyi siler; bir şey değiştiyse ``True`` döner.

    1. Alanın içindeki vurgu/işaretler (açıklamalar) kaldırılır.
    2. Seçilebilir metin belgeden gerçekten çıkarılır.
    3. Tarama tek bir JPEG görselse pikseller görselin içinde, çevredeki kâğıt
       rengiyle doldurulur; değilse temizlenmiş bölge yama olarak üste eklenir.
    """
    changed = False
    with warnings.catch_warnings():  # vurgu açıklamalarında PyMuPDF "Rect yok" uyarısı verir
        warnings.simplefilter("ignore")
        inside = []
        for annot in page.annots() or []:
            bounds = fitz.Rect(annot.rect)
            if abs(bounds) > 0 and _overlap_area(rect, bounds) >= 0.5 * abs(bounds):
                inside.append(annot)
    for annot in inside:
        page.delete_annot(annot)
        changed = True

    page, removed = _strip_area_text(doc, page, rect)
    changed = changed or bool(removed)

    scans = _ScanImages(doc, page)
    target = rect
    under = [fitz.Rect(info["bbox"]) for info in scans.infos if fitz.Rect(info["bbox"]).intersects(rect)]
    if len(under) == 1:  # kutu görselin kenarından taşıyorsa görselin içinde kalan kısmı esas al
        clipped = rect & under[0]
        if abs(clipped) >= 0.6 * abs(rect):
            target = clipped

    erased = 0
    located = scans.locate(target)
    if located is not None:
        xref, pixels, pixel_box, _ = located
        pixel_area = (pixel_box[2] - pixel_box[0]) * (pixel_box[3] - pixel_box[1])
        image_dpi = 72.0 * (pixel_area / max(abs(target), 1e-6)) ** 0.5
        erased, _ = erase_region(pixels, pixel_box, keep_lines=keep_lines, dpi=image_dpi, seed=seed)
        if erased:
            scans.dirty.add(xref)
            scans.commit()
    if not erased:
        patch = _area_patch(page, rect, keep_lines, _remaining_text_boxes(page, rect), seed)
        if patch is not None:
            page.insert_image(patch[0], stream=patch[1], overlay=True, keep_proportion=False)
            erased = 1
    return page, changed or bool(erased)


@dataclass
class _TextPlan:
    """Alana yazılacak metnin konumu ve biçimi (silmeden önce ölçülür)."""

    x: float
    baseline: float | None   # None: alan boştu, metin kutunun içinde dikey ortalanır
    size: float
    color: tuple[float, float, float]
    bold: bool


def _plan_area_text(doc: fitz.Document, page: fitz.Page, index: int, rect: fitz.Rect) -> _TextPlan:
    """Yeni metnin boyutunu, rengini ve taban çizgisini alandaki (ya da en yakın) yazıya uydurur."""
    runs = [run for run in _char_runs(page, rect) if run.horizontal]
    if runs:  # alanda seçilebilir metin var: ilk satırının yerine yazılır
        first = min(runs, key=lambda run: (round(run.style.baseline), run.rect.x0))
        style = first.style
        return _TextPlan(first.rect.x0, style.baseline, style.size, style.color, style.bold)

    start = rect.x0 + min(2.0, rect.width * 0.04)
    center_x, center_y = (rect.x0 + rect.x1) / 2, (rect.y0 + rect.y1) / 2

    if is_scanned_page(page) and ocr_available():
        source = _PixelSource(_ScanImages(doc, page), page)
        ocr = ocr_pages(doc, [index])[index]
        inside: list[tuple[OcrLine, list[OcrWord]]] = []
        for line in ocr.lines:
            words = [
                word for word in line.words
                if rect.x0 <= (word.rect.x0 + word.rect.x1) / 2 <= rect.x1
                and rect.y0 <= (word.rect.y0 + word.rect.y1) / 2 <= rect.y1
            ]
            if words:
                inside.append((line, words))
        if inside:  # alanda taranmış yazı var: ilk satırının boyuna ve taban çizgisine uy
            line, words = min(inside, key=lambda item: min(word.rect.y0 for word in item[1]))
            box = fitz.Rect(words[0].rect)
            for word in words[1:]:
                box |= word.rect
            match = OcrMatch(rect=box, text=" ".join(word.text for word in words), words=words, line=line)
            size, baseline = _scan_text_metrics(match, source.box)
            return _TextPlan(box.x0, baseline, size, source.ink(box), False)

        kit = _font(False)
        nearby = sorted(
            (word for word in ocr.words if len(word.text) >= 3),
            key=lambda word: abs((word.rect.y0 + word.rect.y1) / 2 - center_y)
            + 0.25 * abs((word.rect.x0 + word.rect.x1) / 2 - center_x),
        )
        for word in nearby[:8]:  # boş alan: en yakın yazının boyu ve mürekkep tonu
            size, _, _ = _word_metrics(word, source.box, kit)
            if size:
                return _TextPlan(start, None, min(max(size, 4.0), 96.0), source.ink(word.rect), False)
        return _TextPlan(start, None, 11.0, (0.1, 0.1, 0.1), False)

    best: tuple[float, dict] | None = None
    for line_rect, spans in _text_lines(page):
        spans = [span for span in spans if str(span.get("text", "")).strip()]
        if not spans:
            continue
        distance = (abs((line_rect.y0 + line_rect.y1) / 2 - center_y)
                    + 0.25 * max(0.0, line_rect.x0 - rect.x1, rect.x0 - line_rect.x1))
        if best is None or distance < best[0]:
            best = (distance, spans[0])
    if best is None:
        return _TextPlan(start, None, 11.0, (0.0, 0.0, 0.0), False)
    span = best[1]
    value = int(span.get("color", 0))
    color = (((value >> 16) & 255) / 255, ((value >> 8) & 255) / 255, (value & 255) / 255)
    bold = bool(int(span.get("flags", 0)) & 16) or "bold" in str(span.get("font", "")).lower()
    return _TextPlan(start, None, min(max(float(span["size"]), 4.0), 96.0), color, bold)


def _write_area_text(page: fitz.Page, rect: fitz.Rect, lines: list[str], plan: _TextPlan,
                     fontsize: float | None, color: tuple[float, float, float] | None,
                     bold: bool | None, report: EditReport, index: int) -> None:
    kit = _font(plan.bold if bold is None else bool(bold))
    size = float(fontsize) if fontsize else plan.size
    if not fontsize:  # otomatik boyut: alana sığdır
        if plan.baseline is None:
            size = max(min(size, rect.height / (_LINE_SPACING * len(lines))), 4.0)
        needed = max(kit.width(line, size) for line in lines)
        available = rect.x1 - plan.x
        if needed > available > 0:
            report.warnings.append(_shrink_warning(index, needed * _MIN_SHRINK > available))
            size = max(size * available / needed, size * _MIN_SHRINK)
    baseline = plan.baseline
    if baseline is None:
        block = (len(lines) - 1) * size * _LINE_SPACING
        baseline = (rect.y0 + rect.y1) / 2 - block / 2 + _CAP_HEIGHT * size / 2
    ink = plan.color if color is None else color
    for row, line in enumerate(lines):
        if line.strip():
            kit.insert(page, fitz.Point(plan.x, baseline + row * size * _LINE_SPACING), line, size, ink)


def edit_area_in_pdf(
    pdf_bytes: bytes,
    page_index: int,
    rects: Box | Iterable[Box],
    text: str = "",
    *,
    keep_lines: bool = True,
    fontsize: float | None = None,
    color: str | tuple[float, float, float] | None = None,
    bold: bool | None = None,
) -> tuple[bytes, EditReport]:
    """Önizlemede fareyle seçilen alan(lar)ı siler; ``text`` verilirse yerine o metni yazar.

    ``rects`` görünen sayfanın sol üst köşesinden ölçülen ``(x0, y0, x1, y1)``
    punto kutusu ya da kutular listesidir. Hem normal hem taranmış sayfalarda
    çalışır: seçilebilir metin belgeden kaldırılır, taranmış yazı çevredeki kâğıt
    rengiyle doldurularak silinir; ``keep_lines`` açıkken tablo çizgileri korunur.

    Metin yazılırken boyut, renk ve taban çizgisi alandaki yazıya (alan boşsa en
    yakın yazıya) uydurulur; ``fontsize``, ``color`` ve ``bold`` verilirse onlar
    kullanılır. Türkçe karakterler için Arial yazı tipi gömülür.
    """
    lines = [line.rstrip() for line in (text or "").replace("\r", "").split("\n")]
    while lines and not lines[-1].strip():
        lines.pop()
    while lines and not lines[0].strip():
        lines.pop(0)

    items = list(rects) if rects else []
    if items and isinstance(items[0], (int, float)):
        items = [tuple(items)]
    if not items:
        raise PdfError("Önce önizlemede fareyle bir alan seçin.")
    if fontsize is not None and not 4 <= float(fontsize) <= 200:
        raise PdfError("Yazı boyutu 4 ile 200 punto arasında olmalıdır.")
    rgb = TEXT_COLORS.get(color, TEXT_COLORS["Siyah"]) if isinstance(color, str) else (
        tuple(color) if color is not None else None)

    doc = open_pdf(pdf_bytes)
    report = EditReport()
    try:
        index = int(page_index)
        page = _open_page(doc, index)
        scanned = is_scanned_page(page)
        done = 0
        for item in items:
            rect = fitz.Rect(item)
            rect.normalize()
            rect &= page.rect
            if rect.is_empty or rect.width < _MIN_BOX_PT or rect.height < _MIN_BOX_PT:
                continue
            plan = _plan_area_text(doc, page, index, rect) if lines else None  # silmeden ÖNCE ölç
            page, changed = _erase_area(doc, page, rect, keep_lines,
                                        seed=int(rect.x0 * 7) + int(rect.y0 * 13) + index)
            if plan is not None:
                _write_area_text(page, rect, lines, plan, fontsize, rgb, bold, report, index)
            if changed or plan is not None:
                done += 1

        if not done:
            return pdf_bytes, report
        if lines:
            _fix_inserted_fonts(doc, page)
        report.count = done
        report.pages.append(index + 1)
        if scanned:
            report.ocr_pages.append(index + 1)
        return _save(doc), report
    finally:
        doc.close()


# --------------------------------------------------------------------------- #
# 2) Yeni metin / damga ekleme
# --------------------------------------------------------------------------- #
def add_text_to_pdf(
    pdf_bytes: bytes,
    text: str,
    *,
    pages: Iterable[int] | None = None,
    position: str = "Sağ Üst Köşe",
    x: float | None = None,
    y: float | None = None,
    fontsize: float = 12.0,
    color: str | tuple[float, float, float] = "Siyah",
    bold: bool = False,
    margin: float = 36.0,
) -> tuple[bytes, EditReport]:
    """Seçilen sayfalara yeni metin / not / tarih ekler.

    ``x`` ve ``y`` verilirse metnin sol üst köşesi o noktaya (punto, sayfanın sol
    üstünden) yerleşir; verilmezse ``position`` hazır konumu kullanılır.
    """
    lines = [ln.rstrip() for ln in (text or "").replace("\r", "").split("\n")]
    while lines and not lines[-1].strip():
        lines.pop()
    while lines and not lines[0].strip():
        lines.pop(0)
    if not lines:
        raise PdfError("Lütfen eklenecek metni yazın.")
    custom = x is not None and y is not None
    if not custom and position not in POSITION_PRESETS:
        raise PdfError(f"Bilinmeyen konum: {position}")
    rgb = TEXT_COLORS.get(color, TEXT_COLORS["Siyah"]) if isinstance(color, str) else tuple(color)
    size = float(fontsize)
    if not 4 <= size <= 200:
        raise PdfError("Yazı boyutu 4 ile 200 punto arasında olmalıdır.")

    kit = _font(bold)
    widths = [kit.width(ln, size) for ln in lines]
    block_w = max(widths)
    line_h = size * 1.25
    ascent = kit.ascender * size
    block_h = ascent + kit.descender * size + (len(lines) - 1) * line_h

    doc = open_pdf(pdf_bytes)
    report = EditReport()
    try:
        for index in _page_indexes(doc, pages):
            page = doc[index]
            _normalize_rotation(page)
            page_w, page_h = page.rect.width, page.rect.height

            align = "left"
            if custom:
                left, top = float(x), float(y)
                if not (0 <= left <= page_w and 0 <= top <= page_h):
                    report.warnings.append(
                        f"Sayfa {index + 1}: Koordinat sayfa sınırlarının dışında "
                        f"(sayfa {page_w:.0f} × {page_h:.0f} pt)."
                    )
            elif position == "Sağ Üst Köşe":
                left, top, align = page_w - margin - block_w, margin, "right"
            elif position == "Sol Üst Köşe":
                left, top = margin, margin
            elif position == "Sağ Alt Köşe":
                left, top, align = page_w - margin - block_w, page_h - margin - block_h, "right"
            elif position == "Sol Alt Köşe":
                left, top = margin, page_h - margin - block_h
            else:  # Sayfa Ortası
                left, top, align = (page_w - block_w) / 2, (page_h - block_h) / 2, "center"

            for row, (line, width) in enumerate(zip(lines, widths)):
                if not line.strip():
                    continue
                offset = {"left": 0.0, "right": block_w - width, "center": (block_w - width) / 2}[align]
                point = fitz.Point(left + offset, top + ascent + row * line_h)
                kit.insert(page, point, line, size, rgb)
            _fix_inserted_fonts(doc, page)

            report.count += 1
            report.pages.append(index + 1)

        if not report.count:
            return pdf_bytes, report
        return _save(doc), report
    finally:
        doc.close()


# --------------------------------------------------------------------------- #
# 3) Vurgu (boya) ve zemin dolgusu temizleme
# --------------------------------------------------------------------------- #
_HIGHLIGHT_ANNOTS = {"Highlight", "Squiggly", "Underline", "StrikeOut", "Square", "Ink"}
_MIN_FILL_SIDE = 3.0   # bundan ince dolgular çizgi/kenarlık sayılır ve korunur
_MIN_FILL_RATIO = 0.85  # dolgunun kendi kutusunu ne kadar kapladığı (dikdörtgenimsi mi?)
_MATCH_TOLERANCE = 1.0

# Dolguyu kaldıran, çizgiyi (kenarlığı) koruyan eş uzunlukta operatör değişimleri
_FILL_SWAP = {
    b"f": b"n", b"F": b"n", b"f*": b"n ",
    b"B": b"S", b"B*": b"S ",
    b"b": b"s", b"b*": b"s ",
}
_PATH_END = {b"S", b"s", b"n"}

_WS = b"\x00\t\n\x0c\r "
_DELIMS = b"()<>[]{}/%"
_NUM_START = b"+-.0123456789"
_INLINE_IMAGE_END = re.compile(rb"\sEI(?=[\s\x00]|$)")

_T_NUM, _T_NAME, _T_OP, _T_OTHER, _T_BRACKET = range(5)


def _delete_highlight_annots(page: fitz.Page) -> int:
    count = 0
    annot = page.first_annot
    while annot:
        if annot.type[1] in _HIGHLIGHT_ANNOTS:
            annot = page.delete_annot(annot)
            count += 1
        else:
            annot = annot.next
    return count


def _shoelace(points: list[tuple[float, float]]) -> float:
    area = 0.0
    for (x0, y0), (x1, y1) in zip(points, points[1:] + points[:1]):
        area += x0 * y1 - x1 * y0
    return abs(area) / 2


def _subpaths(drawing: dict) -> list[tuple[fitz.Rect, float]]:
    """Bir çizimin alt yollarını (kutu, alan) olarak döndürür."""
    out: list[tuple[fitz.Rect, float]] = []
    poly: list[tuple[float, float]] = []

    def flush() -> None:
        if len(poly) >= 3:
            xs = [p[0] for p in poly]
            ys = [p[1] for p in poly]
            out.append((fitz.Rect(min(xs), min(ys), max(xs), max(ys)), _shoelace(poly)))
        poly.clear()

    for item in drawing.get("items", []):
        kind = item[0]
        if kind == "re":
            flush()
            rect = fitz.Rect(item[1])
            rect.normalize()
            out.append((rect, rect.width * rect.height))
        elif kind == "qu":
            flush()
            quad = item[1]
            pts = [(p.x, p.y) for p in (quad.ul, quad.ur, quad.lr, quad.ll)]
            xs = [p[0] for p in pts]
            ys = [p[1] for p in pts]
            out.append((fitz.Rect(min(xs), min(ys), max(xs), max(ys)), _shoelace(pts)))
        elif kind in ("l", "c"):
            start, end = item[1], item[-1]
            if poly and (abs(poly[-1][0] - start.x) > 0.01 or abs(poly[-1][1] - start.y) > 0.01):
                flush()
            if not poly:
                poly.append((start.x, start.y))
            poly.append((end.x, end.y))
    flush()
    return out


def _rgb(color) -> tuple[float, float, float] | None:
    if color is None:
        return None
    values = [float(c) for c in color]
    if len(values) == 1:
        return (values[0],) * 3
    if len(values) == 3:
        return tuple(values)
    if len(values) == 4:  # CMYK
        c, m, y, k = values
        return ((1 - c) * (1 - k), (1 - m) * (1 - k), (1 - y) * (1 - k))
    return None


def _luminance(rgb) -> float:
    return 0.299 * rgb[0] + 0.587 * rgb[1] + 0.114 * rgb[2]


def _find_fill_targets(
    page: fitz.Page, *, include_gray: bool, only_behind_text: bool
) -> list[fitz.Rect]:
    """Kaldırılacak renkli zemin dolgularını ``page.get_drawings()`` ile belirler.

    Korunanlar: beyaz dolgular, siyaha yakın dolgular, ince çizgi/kenarlıklar,
    dikdörtgen olmayan şekiller (logo, grafik) ve üzerinde açık renkli yazı
    bulunan koyu bantlar (dolgu kalkarsa yazı okunmaz olurdu).
    """
    try:
        drawings = page.get_drawings()
    except Exception:  # noqa: BLE001
        return []
    if not drawings:
        return []

    word_centers = [((w[0] + w[2]) / 2, (w[1] + w[3]) / 2) for w in page.get_text("words")]
    light_centers: list[tuple[float, float]] = []
    for _, spans in _text_lines(page):
        for span in spans:
            value = int(span.get("color", 0))
            rgb = (((value >> 16) & 255) / 255, ((value >> 8) & 255) / 255, (value & 255) / 255)
            if _luminance(rgb) > 0.7 and span.get("text", "").strip():
                x0, y0, x1, y1 = span["bbox"]
                light_centers.append(((x0 + x1) / 2, (y0 + y1) / 2))

    def holds(rect: fitz.Rect, points) -> bool:
        return any(rect.x0 <= px <= rect.x1 and rect.y0 <= py <= rect.y1 for px, py in points)

    targets: list[fitz.Rect] = []
    for drawing in drawings:
        if drawing.get("type") not in ("f", "fs"):
            continue
        rgb = _rgb(drawing.get("fill"))
        if rgb is None:
            continue
        saturation = max(rgb) - min(rgb)
        luminance = _luminance(rgb)
        if min(rgb) > 0.97:                          # beyaz: görünmez, dokunma
            continue
        if luminance < 0.2 and saturation < 0.25:    # siyah bloklar / çizgiler
            continue
        if saturation < 0.12 and not include_gray:   # gri tonlar isteğe bağlı
            continue

        parts = _subpaths(drawing)
        if not parts:
            continue
        rect_like = all(
            min(box.width, box.height) >= _MIN_FILL_SIDE
            and area >= _MIN_FILL_RATIO * box.width * box.height
            for box, area in parts
        )
        if not rect_like:
            continue
        boxes = [box for box, _ in parts]
        if any(holds(box, light_centers) for box in boxes):
            continue
        if only_behind_text and not any(holds(box, word_centers) for box in boxes):
            continue
        targets.append(fitz.Rect(drawing["rect"]))
    return targets


def _tokenize(data: bytes | bytearray) -> Iterator[tuple[int, int, int, object]]:
    """PDF içerik akışını (tür, başlangıç, bitiş, değer) belirteçlerine ayırır."""
    i, n = 0, len(data)
    while i < n:
        c = data[i]
        if c in _WS:
            i += 1
        elif c == 0x25:  # % yorum
            while i < n and data[i] not in b"\r\n":
                i += 1
        elif c == 0x28:  # ( metin dizgisi )
            start, depth = i, 1
            i += 1
            while i < n and depth:
                ch = data[i]
                if ch == 0x5C:
                    i += 2
                    continue
                if ch == 0x28:
                    depth += 1
                elif ch == 0x29:
                    depth -= 1
                i += 1
            yield _T_OTHER, start, i, None
        elif c == 0x3C:  # < hex dizgi > ya da << sözlük
            start = i
            if data[i + 1:i + 2] == b"<":
                i += 2
            else:
                end = data.find(b">", i)
                i = n if end < 0 else end + 1
            yield _T_OTHER, start, i, None
        elif c == 0x3E:
            i += 2 if data[i + 1:i + 2] == b">" else 1
        elif c in b"[]":
            yield _T_BRACKET, i, i + 1, bytes((c,))
            i += 1
        elif c in b"{})":
            i += 1
        elif c == 0x2F:  # /Ad
            start = i
            i += 1
            while i < n and data[i] not in _WS and data[i] not in _DELIMS:
                i += 1
            yield _T_NAME, start, i, bytes(data[start + 1:i])
        else:
            start = i
            while i < n and data[i] not in _WS and data[i] not in _DELIMS:
                i += 1
            token = bytes(data[start:i])
            if token[0] in _NUM_START:
                try:
                    yield _T_NUM, start, i, float(token)
                    continue
                except ValueError:
                    pass
            yield _T_OP, start, i, token
            if token == b"ID":  # satır içi görsel: ikili veriyi atla
                found = _INLINE_IMAGE_END.search(data, i)
                i = n if found is None else found.end()


@dataclass
class _GState:
    ctm: fitz.Matrix
    stack: list = field(default_factory=list)
    points: list = field(default_factory=list)


class _FillStripper:
    """İçerik akışında hedef dolguların boyama operatörünü etkisizleştirir.

    Yalnızca boyama operatörü değişir (``f`` → ``n``, ``B`` → ``S`` ...);
    metin, görsel, çizgi ve kenarlıklara dokunulmaz.
    """

    def __init__(self, doc: fitz.Document, page: fitz.Page, targets: list[fitz.Rect]) -> None:
        self.doc = doc
        self.targets = targets
        self.patched = 0
        self.originals: dict[int, bytes] = {}
        self.xobjects: dict[tuple[int, str], int] = {}
        try:
            for xref, name, invoker, _bbox in page.get_xobjects():
                self.xobjects[(invoker, name)] = xref
        except Exception:  # noqa: BLE001
            pass

    def run(self, page: fitz.Page) -> int:
        state = _GState(ctm=fitz.Matrix(page.transformation_matrix))
        for xref in page.get_contents():
            self._run_stream(xref, state, invoker=0, depth=0)
        return self.patched

    def restore(self) -> None:
        for xref, raw in self.originals.items():
            self.doc.update_stream(xref, raw)
        self.patched = 0

    def _run_stream(self, xref: int, state: _GState, invoker: int, depth: int) -> None:
        try:
            raw = self.doc.xref_stream(xref)
        except Exception:  # noqa: BLE001
            return
        if not raw:
            return
        data = bytearray(raw)
        hits = self._interpret(data, state, invoker if depth == 0 else xref, depth)
        if hits:
            self.originals.setdefault(xref, bytes(raw))
            self.doc.update_stream(xref, bytes(data))
            self.patched += hits

    def _is_target(self, points: list[tuple[float, float]]) -> bool:
        xs = [p[0] for p in points]
        ys = [p[1] for p in points]
        x0, y0, x1, y1 = min(xs), min(ys), max(xs), max(ys)
        tol = _MATCH_TOLERANCE
        return any(
            abs(t.x0 - x0) <= tol and abs(t.y0 - y0) <= tol
            and abs(t.x1 - x1) <= tol and abs(t.y1 - y1) <= tol
            for t in self.targets
        )

    def _interpret(self, data: bytearray, state: _GState, invoker: int, depth: int) -> int:
        hits = 0
        operands: list = []

        def numbers(count: int) -> list[float] | None:
            tail = operands[-count:]
            if len(tail) == count and all(isinstance(v, float) for v in tail):
                return tail
            return None

        def add(x: float, y: float) -> None:
            m = state.ctm
            state.points.append((m.a * x + m.c * y + m.e, m.b * x + m.d * y + m.f))

        for kind, start, end, value in _tokenize(data):
            if kind == _T_BRACKET:
                continue
            if kind != _T_OP:
                operands.append(value)
                continue
            op = value
            if op == b"q":
                state.stack.append(state.ctm)
            elif op == b"Q":
                if state.stack:
                    state.ctm = state.stack.pop()
            elif op == b"cm":
                nums = numbers(6)
                if nums:
                    state.ctm = fitz.Matrix(*nums) * state.ctm
            elif op == b"re":
                nums = numbers(4)
                if nums:
                    x, y, w, h = nums
                    add(x, y), add(x + w, y), add(x + w, y + h), add(x, y + h)
            elif op in (b"m", b"l"):
                nums = numbers(2)
                if nums:
                    add(*nums)
            elif op == b"c":
                nums = numbers(6)
                if nums:
                    add(nums[0], nums[1]), add(nums[2], nums[3]), add(nums[4], nums[5])
            elif op in (b"v", b"y"):
                nums = numbers(4)
                if nums:
                    add(nums[0], nums[1]), add(nums[2], nums[3])
            elif op in _FILL_SWAP:
                if state.points and self._is_target(state.points):
                    data[start:end] = _FILL_SWAP[op]
                    hits += 1
                state.points = []
            elif op in _PATH_END:
                state.points = []
            elif op == b"Do" and depth < 8 and operands and isinstance(operands[-1], bytes):
                name = operands[-1].decode("latin-1")
                xref = self.xobjects.get((invoker, name))
                if xref:
                    self._run_form(xref, state, depth)
            operands = []
        return hits

    def _run_form(self, xref: int, parent: _GState, depth: int) -> None:
        matrix = fitz.Matrix(1, 0, 0, 1, 0, 0)
        try:
            kind, value = self.doc.xref_get_key(xref, "Matrix")
            if kind == "array":
                nums = [float(v) for v in re.findall(r"[-+]?\d*\.?\d+(?:[eE][-+]?\d+)?", value)]
                if len(nums) == 6:
                    matrix = fitz.Matrix(*nums)
        except Exception:  # noqa: BLE001
            pass
        self._run_stream(xref, _GState(ctm=matrix * parent.ctm), invoker=xref, depth=depth + 1)


def remove_highlights_in_pdf(
    pdf_bytes: bytes,
    *,
    pages: Iterable[int] | None = None,
    include_gray: bool = True,
    only_behind_text: bool = True,
) -> tuple[bytes, CleanReport]:
    """Vurgu açıklamalarını ve metin arkasındaki renkli zemin dolgularını kaldırır.

    * ``Highlight``, ``Squiggly``, ``Underline``, ``StrikeOut``, ``Square`` ve
      ``Ink`` açıklamaları silinir.
    * ``page.get_drawings()`` ile bulunan renkli dolgu dikdörtgenleri içerik
      akışından çıkarılır; metin, kenarlık ve çizgiler aynen korunur.
    """
    doc = open_pdf(pdf_bytes)
    report = CleanReport()
    try:
        for index in _page_indexes(doc, pages):
            page = doc[index]
            annots = _delete_highlight_annots(page)

            fills = 0
            probe = _find_fill_targets(
                page, include_gray=include_gray, only_behind_text=only_behind_text
            )
            if probe:
                # Koordinatların içerik akışıyla birebir eşleşmesi için döndürmeyi sıfırla
                if page.rotation:
                    _normalize_rotation(page)
                    probe = _find_fill_targets(
                        page, include_gray=include_gray, only_behind_text=only_behind_text
                    )
                text_before = page.get_text("text")
                stripper = _FillStripper(doc, page, probe)
                fills = stripper.run(page)
                if fills:
                    page = doc.reload_page(page)
                    if page.get_text("text") != text_before:
                        # Güvenlik ağı: metin etkilendiyse sayfayı eski hâline döndür
                        stripper.restore()
                        doc.reload_page(page)
                        fills = 0
                        report.warnings.append(
                            f"Sayfa {index + 1}: Zemin dolguları güvenle kaldırılamadı, "
                            "sayfa olduğu gibi bırakıldı."
                        )

            if annots or fills:
                report.annotations += annots
                report.fills += fills
                report.pages.append(index + 1)

        if not report.count:
            return pdf_bytes, report
        return _save(doc), report
    finally:
        doc.close()
