"""Çevrimdışı OCR motoru (Tesseract, Türkçe + İngilizce).

Taranmış (resim tabanlı) PDF sayfalarını 300 DPI'da işler, kelimeleri ve PDF
punto koordinatlarındaki kutularını çıkarır. Hiçbir bulut servisi kullanılmaz;
tanıma işlemi bilgisayardaki ``tesseract.exe`` ile yapılır.

Doğruluk için uygulanan ön işlemler:
* gri tonlama, kontrast (1.6) ve keskinlik (1.4) artırma,
* tablo/kenarlık çizgilerinin silinmesi (çizgiler Tesseract'ın hücre içindeki
  yazıları kaçırmasına yol açar),
* seyrek metin kipi (``--psm 11``) ve kelimelerin geometrik olarak satırlara /
  hücrelere yeniden gruplanması.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import threading
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Iterable

import numpy as np
from PIL import Image, ImageEnhance, ImageOps

try:  # PyMuPDF'in güncel adı "pymupdf"; eski sürümlerde yalnızca "fitz" bulunur
    import pymupdf as fitz
except ImportError:  # pragma: no cover
    import fitz

try:
    import pytesseract
    from pytesseract import Output
except ImportError:  # pragma: no cover - paket kurulu değilse OCR devre dışı kalır
    pytesseract = None
    Output = None

OCR_DPI = 300
OCR_LANGUAGES = ("tur", "eng")
SCANNED_TEXT_LIMIT = 25      # bundan az seçilebilir metin varsa sayfa "taranmış" sayılır
_EDITED_SCAN_TEXT_LIMIT = 250  # tam sayfa görsel + az metin (ör. sonradan eklenen damga)
_MIN_LINE_PX = 110           # 300 DPI'da ~9 mm: bundan uzun düz çizgiler tablo çizgisidir
_CACHE_SIZE = 256

_TESSERACT_CANDIDATES = (
    r"C:\Program Files\Tesseract-OCR\tesseract.exe",
    r"C:\Program Files (x86)\Tesseract-OCR\tesseract.exe",
)

# Taşınabilir sürümde Tesseract, proje kökündeki ``tesseract`` klasöründe gelir.
_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_BUNDLED_TESSERACT = os.path.join(_PROJECT_ROOT, "tesseract", "tesseract.exe")


# --------------------------------------------------------------------------- #
# Tesseract kurulumu
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class OcrStatus:
    available: bool
    path: str = ""
    languages: tuple[str, ...] = ()
    message: str = ""

    @property
    def lang(self) -> str:
        return "+".join(self.languages)


def _ansi_safe_path(path: str) -> str:
    """ASCII dışı karakter içeren yolun (ör. ``Masaüstü``) 8.3 kısa adını döndürür.

    Tesseract yolları Windows'un ANSI kod sayfasıyla okur; kod sayfasında
    bulunmayan harfler içeren bir klasörde dil verisini bulamaz. Kısa ad yalnızca
    ASCII içerir. Sürücüde kısa adlar kapalıysa yol olduğu gibi döner.
    """
    if os.name != "nt" or path.isascii():
        return path
    try:
        import ctypes

        buffer = ctypes.create_unicode_buffer(1024)
        length = ctypes.windll.kernel32.GetShortPathNameW(path, buffer, len(buffer))
        if 0 < length < len(buffer) and buffer.value.isascii():
            return buffer.value
    except Exception:  # noqa: BLE001
        pass
    return path


def _installed_languages(path: str) -> set[str]:
    """``tesseract --list-langs`` çıktısındaki dil adlarını okur.

    ``pytesseract.get_languages`` çıktıyı UTF-8 sayar; ancak ilk satırdaki klasör
    yolu ANSI yazılır ve yolda Türkçe karakter varsa çözümleme hata verir. Dil
    adları ASCII olduğundan çıktı burada hataya dayanıklı çözülür.
    """
    result = subprocess.run([path, "--list-langs"], stdin=subprocess.DEVNULL, capture_output=True,
                            timeout=60, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    lines = result.stdout.decode("utf-8", errors="replace").splitlines()
    if result.returncode != 0:
        error = result.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(error or f"çıkış kodu {result.returncode}")
    return {line.strip() for line in lines[1:] if line.strip()}


def find_tesseract() -> str | None:
    """``tesseract.exe`` yolunu bulur: önce uygulamayla gelen kopya, yoksa bilgisayarda kurulu olan."""
    if os.path.isfile(_BUNDLED_TESSERACT):
        # Dil verisi de paketten okunsun: bilgisayarda başka bir Tesseract için
        # tanımlanmış TESSDATA_PREFIX, paketteki tur/eng verisini gizlemesin.
        tessdata = os.path.join(os.path.dirname(_BUNDLED_TESSERACT), "tessdata")
        if os.path.isdir(tessdata):
            os.environ["TESSDATA_PREFIX"] = _ansi_safe_path(tessdata)
        return _BUNDLED_TESSERACT
    candidates = [os.environ.get("FIXPDF_TESSERACT", ""), *_TESSERACT_CANDIDATES]
    local = os.environ.get("LOCALAPPDATA")
    if local:
        candidates.append(os.path.join(local, "Programs", "Tesseract-OCR", "tesseract.exe"))
    for path in candidates:
        if path and os.path.isfile(path):
            return path
    return shutil.which("tesseract")


@lru_cache(maxsize=1)
def ocr_status() -> OcrStatus:
    """OCR motorunun kullanılabilir olup olmadığını ve yüklü dilleri bildirir."""
    if pytesseract is None:
        return OcrStatus(False, message="pytesseract paketi kurulu değil.")
    path = find_tesseract()
    if not path:
        return OcrStatus(False, message="Tesseract OCR bulunamadı. Kurmak için: winget install -e --id "
                                        "UB-Mannheim.TesseractOCR")
    pytesseract.pytesseract.tesseract_cmd = path
    try:
        installed = _installed_languages(path)
    except Exception as exc:  # noqa: BLE001
        return OcrStatus(False, path=path, message=f"Tesseract çalıştırılamadı: {exc}")
    languages = tuple(lang for lang in OCR_LANGUAGES if lang in installed)
    if not languages:
        return OcrStatus(False, path=path, message="Tesseract dil verisi (tur/eng) bulunamadı.")
    message = "" if "tur" in languages else "Türkçe dil verisi (tur.traineddata) eksik; yalnızca İngilizce kullanılıyor."
    return OcrStatus(True, path=path, languages=languages, message=message)


def ocr_available() -> bool:
    return ocr_status().available


# --------------------------------------------------------------------------- #
# Veri yapıları
# --------------------------------------------------------------------------- #
@dataclass
class OcrWord:
    text: str
    rect: fitz.Rect          # PDF punto koordinatları (sayfanın sol üstünden)
    conf: float = 0.0


@dataclass
class OcrLine:
    """Görsel olarak aynı satırda duran kelimeler; ``cells`` geniş boşluklarla ayrılan gruplardır."""

    words: list[OcrWord]
    cells: list[list[OcrWord]] = field(default_factory=list)

    @property
    def rect(self) -> fitz.Rect:
        rect = fitz.Rect(self.words[0].rect)
        for word in self.words[1:]:
            rect |= word.rect
        return rect

    @property
    def text(self) -> str:
        return "\t".join(" ".join(word.text for word in cell) for cell in self.cells)


@dataclass
class OcrPage:
    words: list[OcrWord] = field(default_factory=list)
    lines: list[OcrLine] = field(default_factory=list)

    @property
    def text(self) -> str:
        """Sayfa metni: her görsel satır bir satır, hücreler sekme (\\t) ile ayrılır."""
        return "\n".join(line.text for line in self.lines)

    def __bool__(self) -> bool:
        return bool(self.words)


@dataclass
class OcrMatch:
    rect: fitz.Rect
    text: str                 # eşleşen kelimelerin OCR metni
    words: list[OcrWord]
    line: OcrLine


# --------------------------------------------------------------------------- #
# Taranmış sayfa tespiti
# --------------------------------------------------------------------------- #
def _has_page_image(page: fitz.Page, coverage: float = 0.6) -> bool:
    """Sayfanın büyük bölümünü kaplayan bir görsel var mı?"""
    area = abs(page.rect.width * page.rect.height) or 1.0
    try:
        infos = page.get_image_info()
    except Exception:  # noqa: BLE001
        return False
    for info in infos:
        x0, y0, x1, y1 = info["bbox"]
        if (x1 - x0) * (y1 - y0) >= coverage * area:
            return True
    return False


def is_scanned_page(page: fitz.Page) -> bool:
    """Sayfa taranmış/resim tabanlı mı? (seçilebilir metin 25 karakterden azsa evet)

    Tam sayfa görsel içeren ve yalnızca birkaç satır metni olan sayfalar da
    (ör. FixPDF ile üzerine damga eklenmiş bir tarama) taranmış sayılır.
    """
    length = len(page.get_text("text").strip())
    if length < SCANNED_TEXT_LIMIT:
        return True
    return length < _EDITED_SCAN_TEXT_LIMIT and _has_page_image(page)


def scanned_page_indexes(doc: fitz.Document, pages: Iterable[int] | None = None) -> list[int]:
    indexes = range(doc.page_count) if pages is None else pages
    return [index for index in indexes if is_scanned_page(doc[index])]


# --------------------------------------------------------------------------- #
# Görüntü ön işleme
# --------------------------------------------------------------------------- #
def _long_runs(mask: np.ndarray, length: int) -> np.ndarray:
    """Satır boyunca en az ``length`` piksel süren kesintisiz koşuları işaretler."""
    if mask.shape[1] <= length:
        return np.zeros_like(mask)
    total = np.cumsum(np.pad(mask, ((0, 0), (1, 0))).astype(np.int32), axis=1)
    full = (total[:, length:] - total[:, :-length]) == length
    diff = np.zeros((mask.shape[0], mask.shape[1] + 1), np.int32)
    diff[:, : full.shape[1]] += full
    diff[:, length: length + full.shape[1]] -= full
    return np.cumsum(diff, axis=1)[:, :-1] > 0


def remove_ruling_lines(gray: Image.Image, min_length: int = _MIN_LINE_PX) -> Image.Image:
    """Tablo ve kenarlık çizgilerini (uzun yatay/dikey koşular) beyaza boyar."""
    pixels = np.asarray(gray).copy()
    dark = pixels < 150
    lines = _long_runs(dark, min_length) | _long_runs(dark.T, min_length).T
    if not lines.any():
        return gray
    grown = lines.copy()  # kenar yumuşatma artıkları için 1 piksel genişlet
    grown[1:] |= lines[:-1]
    grown[:-1] |= lines[1:]
    grown[:, 1:] |= lines[:, :-1]
    grown[:, :-1] |= lines[:, 1:]
    pixels[grown] = 255
    return Image.fromarray(pixels)


def preprocess_for_ocr(image: Image.Image) -> Image.Image:
    """Düşük kontrastlı taramalar için: gri ton + kontrast 1.6 + keskinlik 1.4 + çizgi temizliği."""
    gray = ImageOps.grayscale(image)
    gray = ImageEnhance.Contrast(gray).enhance(1.6)
    gray = ImageEnhance.Sharpness(gray).enhance(1.4)
    return remove_ruling_lines(gray)


# --------------------------------------------------------------------------- #
# Kelimelerin satır ve hücrelere gruplanması
# --------------------------------------------------------------------------- #
_KEEP_SYMBOLS = {":", "-", "/", "%", ".", ",", "&", "+", "=", "(", ")", "₺", "$", "€", "*"}


def _clean_word(text: str) -> str:
    text = text.strip().strip("|").strip()
    return text.replace("|", "")


def group_lines(words: list[OcrWord], slope: float = 0.0) -> list[OcrLine]:
    """Kelimeleri görsel satırlara dizer.

    ``slope`` taramanın eğimidir (yatayda 1 birimde dikey kayma); eğik taranmış
    sayfalarda satırların doğru birleşmesi için dikey konumlar buna göre düzeltilir.
    """
    def top(word: OcrWord) -> float:
        return word.rect.y0 - slope * word.rect.x0

    def bottom(word: OcrWord) -> float:
        return word.rect.y1 - slope * word.rect.x0

    def center(word: OcrWord) -> float:
        return (top(word) + bottom(word)) / 2

    lines: list[list[OcrWord]] = []
    centers: list[float] = []   # satırların (eğimi düzeltilmiş) ortalama dikey merkezi
    heights: list[float] = []   # satırların ortanca kelime yüksekliği
    for word in sorted(words, key=lambda w: w.rect.x0):
        best, best_distance = -1, 0.0
        for index in range(len(lines)):
            distance = abs(center(word) - centers[index])
            if distance > 0.45 * max(min(word.rect.height, heights[index]), 4.0):
                continue
            if best < 0 or distance < best_distance:
                best, best_distance = index, distance
        if best < 0:
            lines.append([word])
            centers.append(center(word))
            heights.append(word.rect.height)
        else:
            members = lines[best]
            members.append(word)
            centers[best] = sum(center(w) for w in members) / len(members)
            ordered = sorted(w.rect.height for w in members)
            heights[best] = ordered[len(ordered) // 2]

    result: list[OcrLine] = []
    for members in lines:
        heights = sorted(w.rect.height for w in members)
        gap_limit = max(7.0, heights[len(heights) // 2] * 1.1)
        cells: list[list[OcrWord]] = [[members[0]]]
        for word in members[1:]:
            if word.rect.x0 - cells[-1][-1].rect.x1 <= gap_limit:
                cells[-1].append(word)
            else:
                cells.append([word])
        result.append(OcrLine(words=members, cells=cells))
    result.sort(key=lambda line: (sum(center(w) for w in line.words) / len(line.words), line.rect.x0))
    return result


def estimate_slope(groups: dict[tuple, list[OcrWord]]) -> float:
    """Tesseract'ın bulduğu uzun satırlardan taramanın eğimini kestirir (ağırlıklı ortanca)."""
    slopes: list[tuple[float, float]] = []
    for members in groups.values():
        if len(members) < 4:
            continue
        xs = np.array([(w.rect.x0 + w.rect.x1) / 2 for w in members])
        ys = np.array([(w.rect.y0 + w.rect.y1) / 2 for w in members])
        span = float(xs.max() - xs.min())
        if span < 120:
            continue
        slopes.append((float(np.polyfit(xs, ys, 1)[0]), span))
    if len(slopes) < 2:
        return 0.0
    slopes.sort()
    half = sum(weight for _, weight in slopes) / 2
    running = 0.0
    for value, weight in slopes:
        running += weight
        if running >= half:
            return value if abs(value) <= 0.12 else 0.0
    return 0.0


# --------------------------------------------------------------------------- #
# Tanıma
# --------------------------------------------------------------------------- #
_cache: "OrderedDict[str, OcrPage]" = OrderedDict()
_cache_lock = threading.Lock()


def _page_key(page: fitz.Page, dpi: int, lang: str) -> str:
    """Sayfayı yeniden çizmeden hesaplanan içerik anahtarı (içerik akışı + görseller)."""
    doc = page.parent
    digest = hashlib.md5(usedforsecurity=False)
    digest.update(f"{dpi}|{lang}|{tuple(page.rect)}|{page.rotation}".encode())
    try:
        digest.update(page.read_contents() or b"")
        for image in page.get_images(full=True):
            raw = doc.xref_stream_raw(image[0]) or b""
            digest.update(f"{image[0]}:{len(raw)}".encode())
            digest.update(raw)
        digest.update(str(sum(1 for _ in page.annots())).encode())
    except Exception:  # noqa: BLE001
        digest.update(os.urandom(8))
    return digest.hexdigest()


def _render(page: fitz.Page, dpi: int) -> Image.Image:
    pix = page.get_pixmap(dpi=dpi, alpha=False, colorspace=fitz.csRGB)
    return Image.frombytes("RGB", (pix.width, pix.height), pix.samples)


def render_page_image(page: fitz.Page, dpi: int = OCR_DPI) -> Image.Image:
    """Sayfayı OCR çözünürlüğünde RGB görüntü olarak döndürür (renk örnekleme için)."""
    return _render(page, dpi)


def _recognize(image: Image.Image, scale: float, lang: str) -> OcrPage:
    """Görüntüyü Tesseract ile okur; kutuları ``scale`` ile PDF puntosuna çevirir."""
    prepared = preprocess_for_ocr(image)
    data = pytesseract.image_to_data(prepared, lang=lang, config="--psm 11",
                                     output_type=Output.DICT, timeout=180)
    words: list[OcrWord] = []
    groups: dict[tuple, list[OcrWord]] = {}
    for index, raw in enumerate(data["text"]):
        text = _clean_word(raw or "")
        if not text:
            continue
        try:
            conf = float(data["conf"][index])
        except (TypeError, ValueError):
            conf = -1.0
        if conf < 0:
            continue
        has_alnum = any(ch.isalnum() for ch in text)
        if not has_alnum and (text not in _KEEP_SYMBOLS or conf < 40):
            continue
        if conf < 15 and len(text) <= 2:
            continue
        if len(text) == 1 and text.isalpha() and conf < 60:
            continue  # tek harflik güvensiz okumalar çoğunlukla lekedir
        left, top = data["left"][index], data["top"][index]
        width, height = data["width"][index], data["height"][index]
        if width <= 0 or height <= 0:
            continue
        rect = fitz.Rect(left * scale, top * scale, (left + width) * scale, (top + height) * scale)
        word = OcrWord(text=text, rect=rect, conf=conf)
        words.append(word)
        key = (data["block_num"][index], data["par_num"][index], data["line_num"][index])
        groups.setdefault(key, []).append(word)
    return OcrPage(words=words, lines=group_lines(words, estimate_slope(groups)))


def _store(key: str, page: OcrPage) -> None:
    with _cache_lock:
        _cache[key] = page
        _cache.move_to_end(key)
        while len(_cache) > _CACHE_SIZE:
            _cache.popitem(last=False)


def ocr_pages(doc: fitz.Document, indexes: Iterable[int], dpi: int = OCR_DPI) -> dict[int, OcrPage]:
    """Verilen sayfaları OCR'dan geçirir (önbellekli; birden çok sayfa paralel işlenir)."""
    status = ocr_status()
    results: dict[int, OcrPage] = {}
    if not status.available:
        return {index: OcrPage() for index in indexes}

    pending: list[tuple[int, str, Image.Image]] = []
    for index in indexes:
        page = doc[index]
        key = _page_key(page, dpi, status.lang)
        with _cache_lock:
            cached = _cache.get(key)
        if cached is not None:
            results[index] = cached
        elif not page.get_images() and not page.get_drawings():
            results[index] = OcrPage()  # tamamen boş sayfa
        else:
            pending.append((index, key, _render(page, dpi)))  # fitz iş parçacığı güvenli değil: sırayla çiz

    if pending:
        scale = 72.0 / dpi
        workers = max(1, min(4, os.cpu_count() or 2, len(pending)))
        if workers > 1:
            os.environ.setdefault("OMP_THREAD_LIMIT", "1")

        def work(item: tuple[int, str, Image.Image]) -> tuple[int, str, OcrPage]:
            index, key, image = item
            try:
                return index, key, _recognize(image, scale, status.lang)
            except Exception:  # noqa: BLE001 - tek sayfa okunamadıysa boş say
                return index, "", OcrPage()

        with ThreadPoolExecutor(max_workers=workers) as pool:
            for index, key, page in pool.map(work, pending):
                results[index] = page
                if key:
                    _store(key, page)
    return results


def ocr_page(page: fitz.Page, dpi: int = OCR_DPI) -> OcrPage:
    """Tek bir sayfayı OCR'dan geçirir."""
    return ocr_pages(page.parent, [page.number], dpi)[page.number]


def page_texts(doc: fitz.Document, pages: Iterable[int] | None = None) -> dict[int, tuple[str, bool]]:
    """Her sayfa için (metin, taranmış_mı) döndürür; taranmış sayfalarda OCR metni kullanılır."""
    indexes = list(range(doc.page_count) if pages is None else pages)
    scanned = [index for index in indexes if is_scanned_page(doc[index])]
    recognised = ocr_pages(doc, scanned) if scanned and ocr_available() else {}
    output: dict[int, tuple[str, bool]] = {}
    for index in indexes:
        native = doc[index].get_text("text") or ""
        if index in recognised and recognised[index]:
            extra = native.strip()
            text = recognised[index].text + (("\n" + extra) if extra else "")
            output[index] = (text, True)
        else:
            output[index] = (native, index in scanned)
    return output


# --------------------------------------------------------------------------- #
# Kelime / ifade arama
# --------------------------------------------------------------------------- #
_FOLD_TABLE = str.maketrans({
    "ç": "c", "ğ": "g", "ı": "i", "ö": "o", "ş": "s", "ü": "u",
    "â": "a", "î": "i", "û": "u",
})


def fold_text(text: str) -> str:
    """Eşleştirme için metni sadeleştirir: İ/I, Ş/S, Ğ/G, Ü/U, Ö/O, Ç/C farkları yok sayılır."""
    lowered = text.replace("İ", "i").replace("I", "i").lower()
    return lowered.translate(_FOLD_TABLE)


def find_phrase(page: OcrPage, needle: str) -> list[OcrMatch]:
    """OCR kelimeleri içinde tek kelime, çok kelimeli ifade ya da kelime parçası arar.

    Türkçe karakter ve büyük/küçük harf farkları yok sayılır. Eşleşme kelimenin
    yalnızca bir bölümünü kapsıyorsa kutu orantılı olarak daraltılır. Eşleşme iki
    kelimeye yayılabilir; ancak yalnızca aranan ifadede o noktada boşluk varsa ya
    da OCR tek bir kelimeyi ikiye bölmüşse (aradaki boşluk çok darsa). Böylece
    “Kumaş” araması “DOKUMA SANAYİ” içindeki “KUMA S” ile eşleşmez.
    """
    parts = [re.sub(r"\s+", "", part) for part in fold_text(needle or "").split()]
    parts = [part for part in parts if part]
    target = "".join(parts)
    if not target:
        return []
    spaces: set[int] = set()  # aranan ifadede boşluğa denk gelen konumlar
    offset = 0
    for part in parts[:-1]:
        offset += len(part)
        spaces.add(offset)

    matches: list[OcrMatch] = []
    for line in page.lines:
        pieces = [fold_text(word.text) for word in line.words]
        joined = "".join(pieces)
        if target not in joined:
            continue
        starts: list[int] = []
        position = 0
        for piece in pieces:
            starts.append(position)
            position += len(piece)
        heights = sorted(word.rect.height for word in line.words)
        narrow = 0.22 * heights[len(heights) // 2]  # bundan dar aralık kelime boşluğu değildir

        cursor = joined.find(target)
        while cursor != -1:
            end = cursor + len(target)
            covered: list[OcrWord] = []
            rect: fitz.Rect | None = None
            valid = True
            for word, piece, start in zip(line.words, pieces, starts):
                stop = start + len(piece)
                if stop <= cursor or start >= end or not piece:
                    continue
                if covered and (start - cursor) not in spaces:
                    previous = covered[-1]
                    joins = any(ch.isalnum() for ch in previous.text[-1:] + word.text[:1])
                    both = previous.text[-1:].isalnum() and word.text[:1].isalnum()
                    if both and word.rect.x0 - previous.rect.x1 > narrow and joins:
                        valid = False
                        break
                lo = max(cursor, start) - start
                hi = min(end, stop) - start
                x0 = word.rect.x0 + word.rect.width * lo / len(piece)
                x1 = word.rect.x0 + word.rect.width * hi / len(piece)
                part = fitz.Rect(x0, word.rect.y0, x1, word.rect.y1)
                rect = part if rect is None else rect | part
                covered.append(word)
            if valid and rect is not None:
                matches.append(OcrMatch(rect=rect, text=" ".join(w.text for w in covered),
                                        words=covered, line=line))
                cursor = joined.find(target, end)
            else:
                cursor = joined.find(target, cursor + 1)
    return matches


# --------------------------------------------------------------------------- #
# Renk örnekleme (kâğıt zemini ve mürekkep tonu)
# --------------------------------------------------------------------------- #
def _region(image: Image.Image, box: tuple[float, float, float, float], margin: float) -> np.ndarray:
    x0, y0, x1, y1 = box
    left = max(0, int(x0 - margin))
    top = max(0, int(y0 - margin))
    right = min(image.width, int(x1 + margin) + 1)
    bottom = min(image.height, int(y1 + margin) + 1)
    if right <= left or bottom <= top:
        return np.zeros((0, 0, 3), np.uint8)
    return np.asarray(image.crop((left, top, right, bottom)).convert("RGB"))


def sample_local_bg_color(image: Image.Image, box: tuple[float, float, float, float]) -> tuple[float, float, float]:
    """Kelimenin çevresindeki kâğıt rengini örnekler (piksel kutusu → 0-1 aralığında RGB).

    Kutunun çevresindeki pikseller alınır, mürekkep ve gölgeler (koyu yarı)
    atılır ve kalan kâğıt piksellerinin ortancası döndürülür; böylece gri ya da
    krem rengi taranmış kâğıtta silinen yer beyaz bir kutu gibi görünmez.
    """
    height = max(box[3] - box[1], 1.0)
    pixels = _region(image, box, margin=max(6.0, height * 0.6))
    if pixels.size == 0:
        return (1.0, 1.0, 1.0)
    flat = pixels.reshape(-1, 3).astype(np.float32)
    luminance = flat @ np.array([0.299, 0.587, 0.114], np.float32)
    paper = flat[luminance >= np.percentile(luminance, 55)]
    if paper.size == 0:
        paper = flat
    r, g, b = np.median(paper, axis=0) / 255.0
    return (float(r), float(g), float(b))


def sample_ink_color(image: Image.Image, box: tuple[float, float, float, float]) -> tuple[float, float, float]:
    """Kelimenin mürekkep tonunu (en koyu piksellerin ortancası) örnekler."""
    pixels = _region(image, box, margin=0)
    if pixels.size == 0:
        return (0.1, 0.1, 0.1)
    flat = pixels.reshape(-1, 3).astype(np.float32)
    luminance = flat @ np.array([0.299, 0.587, 0.114], np.float32)
    ink = flat[luminance <= np.percentile(luminance, 10)]
    if ink.size == 0:
        return (0.1, 0.1, 0.1)
    r, g, b = np.median(ink, axis=0) / 255.0
    limit = 0.45  # açık renkli sonuçları koyulaştır: yazı her zaman okunaklı kalsın
    top = max(r, g, b)
    if top > limit:
        r, g, b = (value * limit / top for value in (r, g, b))
    return (float(r), float(g), float(b))


def rect_to_pixels(rect: fitz.Rect, dpi: int = OCR_DPI) -> tuple[float, float, float, float]:
    """PDF punto kutusunu ``dpi`` çözünürlüğündeki piksel kutusuna çevirir."""
    scale = dpi / 72.0
    return (rect.x0 * scale, rect.y0 * scale, rect.x1 * scale, rect.y1 * scale)


# --------------------------------------------------------------------------- #
# Piksel düzeyinde silme (taranmış görsel üzerinde)
# --------------------------------------------------------------------------- #
def _grow(mask: np.ndarray, steps: int) -> np.ndarray:
    """İkili maskeyi her yönde ``steps`` piksel genişletir."""
    grown = mask.copy()
    for _ in range(max(0, steps)):
        step = grown.copy()
        step[1:] |= grown[:-1]
        step[:-1] |= grown[1:]
        step[:, 1:] |= grown[:, :-1]
        step[:, :-1] |= grown[:, 1:]
        grown = step
    return grown


def _text_height(box: tuple[float, float, float, float]) -> float:
    """Kutudaki yazının satır yüksekliği (piksel).

    Yan taranmış görsellerde kelime kutusu diktir (yazı yukarıdan aşağı akar);
    bu yüzden kutunun kısa kenarı esas alınır.
    """
    return max(min(box[2] - box[0], box[3] - box[1]), 1.0)


def _ink_context(pixels: np.ndarray, box: tuple[float, float, float, float], pad_x: int, pad_y: int):
    """Kutunun çevresini inceler: kâğıt rengi, mürekkep maskesi ve tablo çizgileri.

    ``(görünüm, iç_dilimler, mürekkep, çizgiler, kâğıt_rengi, gürültü, (x, y) kaydırma)``
    döndürür; kutuda belirgin bir yazı yoksa ``None``.
    """
    height, width = pixels.shape[:2]
    x0, y0, x1, y1 = box
    box_h = _text_height(box)
    ix0, iy0 = max(0, int(np.floor(x0)) - pad_x), max(0, int(np.floor(y0)) - pad_y)
    ix1, iy1 = min(width, int(np.ceil(x1)) + pad_x), min(height, int(np.ceil(y1)) + pad_y)
    if ix1 <= ix0 or iy1 <= iy0:
        return None

    run = int(max(_MIN_LINE_PX, 3 * box_h))  # bundan uzun düz koşular tablo çizgisidir
    margin = run + 8
    cx0, cy0 = max(0, ix0 - margin), max(0, iy0 - margin)
    cx1, cy1 = min(width, ix1 + margin), min(height, iy1 + margin)
    context = pixels[cy0:cy1, cx0:cx1]  # görünüm: yazılanlar ``pixels``e işlenir
    values = context.astype(np.float32)
    channels = 1 if values.ndim == 2 else values.shape[2]
    luminance = values if channels == 1 else values[..., :3] @ np.array([0.299, 0.587, 0.114], np.float32)
    inner = (slice(iy0 - cy0, iy1 - cy0), slice(ix0 - cx0, ix1 - cx0))

    ring = max(6, int(box_h * 0.6))
    area = (slice(max(0, inner[0].start - ring), inner[0].stop + ring),
            slice(max(0, inner[1].start - ring), inner[1].stop + ring))
    ring_lum = luminance[area]
    paper_mask = ring_lum >= np.percentile(ring_lum, 55)
    paper = values[area].reshape(-1, channels)[paper_mask.ravel()]
    if paper.size == 0:
        return None
    background = np.median(paper, axis=0)
    bg_lum = float(np.median(ring_lum[paper_mask]))
    noise = np.clip(paper.std(axis=0), 0.0, 6.0)

    contrast = bg_lum - float(np.percentile(luminance[inner], 3))
    if contrast < 10:
        return None  # kutuda belirgin bir yazı yok
    dark = luminance < bg_lum - max(8.0, 0.2 * contrast)
    strong = luminance < bg_lum - 0.5 * contrast
    lines = _grow(_long_runs(strong, run) | _long_runs(strong.T, run).T, 1)
    return context, inner, dark, strong, lines, background, noise, (cx0, cy0)


def erase_ink(pixels: np.ndarray, box: tuple[float, float, float, float], *, seed: int = 0) -> int:
    """Piksel kutusundaki yazıyı, çevresindeki kâğıt rengiyle doldurarak siler.

    ``pixels`` (Y×G ya da Y×G×3, uint8) yerinde değiştirilir. Yalnızca mürekkep
    pikselleri boyanır: kâğıdın dokusu aynen kalır, kutudan geçen tablo çizgileri
    korunur ve dolgu rengi kutunun çevresinden örneklendiği için gri/krem
    kâğıtta beyaz bir dikdörtgen oluşmaz. Silinen piksel sayısını döndürür.
    """
    box_h = _text_height(box)
    found = _ink_context(pixels, box, max(2, int(round(box_h * 0.12))), max(2, int(round(box_h * 0.10))))
    if found is None:
        return 0
    context, inner, dark, _, lines, background, noise, _ = found
    allowed = np.zeros_like(dark)
    allowed[inner] = True
    allowed &= ~lines
    mask = _grow(dark & allowed, max(2, int(round(box_h * 0.05)))) & allowed
    count = int(mask.sum())
    if not count:
        return 0
    rng = np.random.default_rng(seed)
    fill = background + rng.normal(0.0, 1.0, (count, background.shape[0])).astype(np.float32) * noise
    fill = np.clip(np.rint(fill), 0, 255).astype(np.uint8)
    context[mask] = fill[:, 0] if context.ndim == 2 else fill
    return count


def measure_ink(pixels: np.ndarray, box: tuple[float, float, float, float],
                columns: int) -> tuple[list[float], list[float]]:
    """Kelimenin gerçek mürekkep ölçülerini çıkarır (yazı boyu ve taban çizgisi tahmini için).

    Kutu yaklaşık birer harf genişliğinde ``columns`` dilime bölünür; her dilim
    için mürekkebin yüksekliği ve alt kenarı (piksel, görsel koordinatı) döner.
    OCR kutuları gevşek ya da eğik olabildiği için boyut bunlardan ölçülür.
    """
    found = _ink_context(pixels, box, 1, 2)
    if found is None:
        return [], []
    _, inner, _, strong, lines, _, _, (_, offset_y) = found
    ink = (strong & ~_grow(lines, 2))[inner]
    columns = max(1, min(columns, ink.shape[1] // 3 or 1))
    edges = np.linspace(0, ink.shape[1], columns + 1).astype(int)
    gap = max(2, int(round(0.08 * (box[3] - box[1]))))
    found_slabs: list[tuple[float, float, float]] = []  # (mürekkep miktarı, yükseklik, alt kenar)
    for left, right in zip(edges[:-1], edges[1:]):
        counts = ink[:, left:right].sum(axis=1)
        rows = np.flatnonzero(counts >= 2)
        if rows.size < 3:
            continue
        # Dilimdeki mürekkep kümeleri; harf en çok mürekkep içeren kümedir. Çizgi
        # artıkları ve komşu satırların taşan kuyrukları böylece ölçüme girmez.
        breaks = np.flatnonzero(np.diff(rows) > gap)
        starts = np.concatenate(([0], breaks + 1))
        stops = np.concatenate((breaks, [rows.size - 1]))
        best = max(zip(starts, stops), key=lambda pair: counts[rows[pair[0]]:rows[pair[1]] + 1].sum())
        top, bottom = rows[best[0]], rows[best[1]]
        found_slabs.append((float(counts[top:bottom + 1].sum()), float(bottom - top + 1),
                            float(offset_y + inner[0].start + bottom + 1)))
    if not found_slabs:
        return [], []
    typical = float(np.median([slab[0] for slab in found_slabs]))
    kept = [slab for slab in found_slabs if slab[0] >= 0.25 * typical]
    return [slab[1] for slab in kept], [slab[2] for slab in kept]


# --------------------------------------------------------------------------- #
# Alan silme (önizlemede fareyle seçilen kutu)
# --------------------------------------------------------------------------- #
_LUMA = np.array([0.299, 0.587, 0.114], np.float32)


def _thin_lines(mask: np.ndarray, run: int, thickness: int) -> np.ndarray:
    """Uzun ve ince düz koşular: tablo ve kenarlık çizgileri (dolu bloklar çizgi sayılmaz)."""
    horizontal = _long_runs(mask, run)
    horizontal &= ~_long_runs(horizontal.T, thickness + 1).T
    vertical = np.ascontiguousarray(_long_runs(mask.T, run).T)
    vertical &= ~_long_runs(vertical, thickness + 1)
    return horizontal | vertical


def _edge_paper(values: np.ndarray, luminance: np.ndarray, rows: slice, cols: slice,
                along: int, step: int) -> tuple[np.ndarray, np.ndarray, list[np.ndarray]] | None:
    """Kutunun bir kenarına bitişik şeritteki zemin rengi.

    Şerit ``step`` piksellik parçalara bölünür; her parçada koyu pikseller
    (komşu yazı, gölge) atılıp kalanların ortancası alınır. ``(kenar boyunca
    renk dizisi, gürültü, parça renkleri)`` döner; şerit görselin dışındaysa ``None``.
    """
    strip, light = values[rows, cols], luminance[rows, cols]
    if strip.size == 0 or min(light.shape) == 0:
        return None
    length, channels = strip.shape[along], strip.shape[2]
    centers: list[float] = []
    colors: list[np.ndarray] = []
    spreads: list[np.ndarray] = []
    for start in range(0, length, step):
        stop = min(length, start + step)
        part = strip[:, start:stop] if along == 1 else strip[start:stop]
        part_light = light[:, start:stop] if along == 1 else light[start:stop]
        paper = part.reshape(-1, channels)[(part_light >= np.percentile(part_light, 55)).ravel()]
        if paper.size == 0:
            continue
        centers.append((start + stop - 1) / 2.0)
        colors.append(np.median(paper, axis=0))
        spreads.append(paper.std(axis=0))
    if not centers:
        return None
    positions = np.arange(length, dtype=np.float32)
    table = np.stack(colors)
    edge = np.stack([np.interp(positions, centers, table[:, channel]) for channel in range(channels)], axis=1)
    return edge.astype(np.float32), np.median(np.stack(spreads), axis=0), colors


def _is_fat(mask: np.ndarray, side: int) -> bool:
    """Maskede en az ``side`` × ``side`` büyüklüğünde dolu bir bölge var mı? (zemin geniştir, yazı incedir)"""
    if min(mask.shape) <= side:
        return bool(mask.all())
    both = _long_runs(mask, side) & _long_runs(mask.T, side).T
    return int(both.sum()) >= side * side // 2


def _upsample(grid: np.ndarray, step: int, shape: tuple[int, int]) -> np.ndarray:
    """Karo ızgarasını (her hücre ``step`` piksel) yumuşak geçişle tam çözünürlüğe büyütür."""
    image = Image.fromarray(np.ascontiguousarray(grid, dtype=np.float32))
    full = image.resize((grid.shape[1] * step, grid.shape[0] * step), Image.BILINEAR)
    return np.asarray(full)[: shape[0], : shape[1]]


def _box_count(mask: np.ndarray, radius: int) -> np.ndarray:
    """Her pikselin (2·radius+1)² komşuluğundaki dolu piksel sayısı."""
    size = 2 * radius + 1
    total = np.cumsum(np.cumsum(np.pad(mask, ((radius + 1, radius), (radius + 1, radius))).astype(np.int32),
                                axis=0), axis=1)
    return total[size:, size:] - total[:-size, size:] - total[size:, :-size] + total[:-size, :-size]


def _local_background(values: np.ndarray, label: np.ndarray, colors: list[np.ndarray], step: int,
                      reach: int) -> np.ndarray:
    """Her piksel için yerel zemin rengi.

    ``label`` her pikselin hangi zemin rengine ait olduğunu (yoksa -1) bildirir.
    Görüntü karolara bölünür, her zemin için karo ortalamaları alınır ve yumuşak
    geçişle büyütülür. Her piksele, hemen yanında (``reach`` piksel içinde) en çok
    bulunan zeminin yerel rengi verilir; yakınında zemin yoksa çevresinde en yaygın
    olan seçilir. Böylece gölgeli taramalarda ton farkı, renkli hücrelerde ise
    hücrenin kendi rengi korunur.
    """
    height, width, channels = values.shape
    rows, cols = -(-height // step), -(-width // step)
    pad = ((0, rows * step - height), (0, cols * step - width))
    background = np.empty_like(values)
    strongest: np.ndarray | None = None
    for index, color in enumerate(colors):
        member = label == index
        weight = np.pad(member.astype(np.float32), pad)
        count = weight.reshape(rows, step, cols, step).sum(axis=(1, 3))
        total = np.pad(values * member[..., None], (*pad, (0, 0)))
        total = total.reshape(rows, step, cols, step, channels).sum(axis=(1, 3))
        known = count >= 0.05 * step * step
        mean = np.where(known[..., None], total / np.maximum(count, 1.0)[..., None], color)
        share = _upsample(count, step, (height, width)) / float(step * step)  # 0-1: geniş çevredeki pay
        if len(colors) > 1:
            share = share + _box_count(member, reach)  # yakın komşuluk her zaman baskındır
        local = np.stack([_upsample(mean[..., channel], step, (height, width)) for channel in range(channels)], axis=2)
        if strongest is None:
            background[:], strongest = local, share.copy()
        else:
            better = share > strongest
            background[better] = local[better]
            strongest = np.maximum(strongest, share)
    return background


def erase_region(
    pixels: np.ndarray,
    box: tuple[float, float, float, float],
    *,
    keep_lines: bool = True,
    dpi: float = OCR_DPI,
    seed: int = 0,
    protect: np.ndarray | None = None,
) -> tuple[int, tuple[int, int, int, int] | None]:
    """Piksel kutusunun içindeki her şeyi (yazı, damga, leke) zemin rengiyle doldurarak siler.

    ``erase_ink`` tek bir kelime içindir; bu işlev kullanıcının fareyle çizdiği,
    birkaç satırı ya da bir damgayı kapsayabilen serbest kutular içindir:

    * Zemin, kutunun kenarlarının hemen dışındaki renklerden tanınır (kâğıt, renkli
      hücre dolgusu vb.). Kutunun içinde bu renklerde olan pikseller zemindir ve
      hiç değiştirilmez; kâğıdın dokusu aynen kalır.
    * Zemine uymayan her şey silinir ve o noktadaki *yerel* zemin rengiyle
      (kâğıdın kendi gürültüsü eklenerek) doldurulur; gölgeli ya da krem/gri
      taramalarda düz renkli bir dikdörtgen oluşmaz.
    * ``keep_lines`` açıkken kutudan geçen ince, uzun tablo/kenarlık çizgileri korunur.
    * ``protect`` (görselle aynı boyutta ikili maske) verilirse o pikseller değişmez.

    ``pixels`` yerinde değiştirilir. ``(silinen piksel sayısı, değişen bölgenin
    piksel kutusu)`` döndürür; değişiklik yoksa ``(0, None)``.
    """
    height, width = pixels.shape[:2]
    x0, x1 = (min(max(int(round(value)), 0), width) for value in (box[0], box[2]))
    y0, y1 = (min(max(int(round(value)), 0), height) for value in (box[1], box[3]))
    if x1 - x0 < 2 or y1 - y0 < 2:
        return 0, None

    unit = max(float(dpi), 72.0) / 300.0
    run = int(max(40, round(_MIN_LINE_PX * unit)))  # bundan uzun düz koşular tablo çizgisidir
    margin = run + 8
    ring = max(8, int(round(24 * unit)))
    step = max(12, int(round(30 * unit)))
    grow = max(1, int(round(2 * unit)))

    cx0, cy0 = max(0, x0 - margin), max(0, y0 - margin)
    cx1, cy1 = min(width, x1 + margin), min(height, y1 + margin)
    context = pixels[cy0:cy1, cx0:cx1]  # görünüm: yazılanlar ``pixels``e işlenir
    values = context.astype(np.float32)
    if values.ndim == 2:
        values = values[..., None]
    channels = values.shape[2]
    luminance = values[..., :3] @ _LUMA if channels >= 3 else values.mean(axis=2)
    top, bottom, left, right = y0 - cy0, y1 - cy0, x0 - cx0, x1 - cx0
    inner = (slice(top, bottom), slice(left, right))
    box_h, box_w = bottom - top, right - left

    above = _edge_paper(values, luminance, slice(max(0, top - ring), top), inner[1], 1, step)
    below = _edge_paper(values, luminance, slice(bottom, bottom + ring), inner[1], 1, step)
    before = _edge_paper(values, luminance, inner[0], slice(max(0, left - ring), left), 0, step)
    after = _edge_paper(values, luminance, inner[0], slice(right, right + ring), 0, step)
    edges = [edge for edge in (above, below, before, after) if edge]
    if not edges:
        return 0, None  # kutu görselin tamamını kaplıyor: örneklenecek zemin yok
    noise = np.clip(np.median(np.stack([edge[1] for edge in edges]), axis=0), 0.0, 6.0).astype(np.float32)
    tolerance = max(14.0, 3.5 * float(noise.max()) + 6.0)

    # Yakın çevre: kutu + kenar şeritleri (zemin renkleri burada aranır)
    near = (slice(max(0, top - ring), bottom + ring), slice(max(0, left - ring), right + ring))
    near_values = values[near]
    near_inner = (slice(top - near[0].start, bottom - near[0].start),
                  slice(left - near[1].start, right - near[1].start))

    # Kenar renklerini grupla; yalnızca geniş bir alan kaplayanlar zemindir (ince çizgi/yazı değildir)
    groups: list[list[np.ndarray]] = []
    for color in (color for edge in edges for color in edge[2]):
        for group in groups:
            if float(np.abs(group[0] - color).max()) <= 10.0:
                group.append(color)
                break
        else:
            groups.append([color])
    side = max(5, int(round(8 * unit)))
    label = np.full(near_values.shape[:2], -1, np.int16)
    grounds: list[np.ndarray] = []
    for group in sorted(groups, key=len, reverse=True)[:6]:
        color = np.median(np.stack(group), axis=0)
        match = np.abs(near_values - color).max(axis=2) <= tolerance
        if _is_fat(match, side):
            label[match & (label < 0)] = len(grounds)
            grounds.append(color)

    # Kutunun içindeki baskın ton, kenarlardakinden biraz farklıysa (ışık farkı) onu da zemin say
    inside_light = luminance[inner]
    histogram = np.convolve(np.bincount(inside_light.astype(np.int32).ravel().clip(0, 255), minlength=256),
                            np.ones(9), mode="same")
    mode = float(np.argmax(histogram))
    members = np.abs(inside_light - mode) <= 8.0
    if grounds and members.mean() >= 0.3:
        color = np.median(values[inner][members][:20000], axis=0)
        distance = min(float(np.abs(color - ground).max()) for ground in grounds)
        if tolerance < distance <= 3.0 * tolerance:
            match = np.abs(near_values - color).max(axis=2) <= tolerance
            if _is_fat(match, side):
                label[match & (label < 0)] = len(grounds)
                grounds.append(color)

    visible: np.ndarray | None = None  # zemin olmayan her şey (çizgi tespiti için)
    if grounds and (label[near_inner] >= 0).mean() >= 0.02:
        background = _local_background(near_values, label, grounds, step, 3 * grow + 2)[near_inner]
        target = label[near_inner] < 0
        if keep_lines:
            visible = np.ones(values.shape[:2], bool)
            for ground in grounds:
                visible &= np.abs(values - ground).max(axis=2) > tolerance
    else:
        # Kutunun içinde tanınan bir zemin yok (ör. fotoğraf): kenar renklerini içeri doğru yay
        layers: list[np.ndarray] = []
        if above or below:
            first, last = (above or below)[0], (below or above)[0]
            mix = np.linspace(0.0, 1.0, box_h, dtype=np.float32)[:, None, None]
            layers.append((1.0 - mix) * first[None, :, :] + mix * last[None, :, :])
        if before or after:
            first, last = (before or after)[0], (after or before)[0]
            mix = np.linspace(0.0, 1.0, box_w, dtype=np.float32)[None, :, None]
            layers.append((1.0 - mix) * first[:, None, :] + mix * last[:, None, :])
        background = layers[0] if len(layers) == 1 else (layers[0] + layers[1]) / 2.0
        target = np.abs(values[inner] - background).max(axis=2) > max(8.0, 3.5 * float(noise.max()))
        if keep_lines:
            light = background[..., :3] @ _LUMA if channels >= 3 else background.mean(axis=2)
            visible = luminance < float(np.median(light)) - 25.0

    allowed = np.ones((box_h, box_w), bool)
    if visible is not None:
        lines = _thin_lines(visible, run, max(10, int(round(24 * unit))))  # ≤ ~2 mm: çift çizgiler de sığar
        allowed &= ~_grow(lines, grow)[inner]
    if protect is not None:
        allowed &= ~protect[y0:y1, x0:x1]
    # Silinen mürekkebin çevresindeki soluk hale (tarama bulanıklığı, JPEG izi) de temizlenir;
    # mürekkepten uzaktaki hafif ton farkları ise kâğıt dokusudur ve bırakılır.
    faint = np.abs(values[inner] - background).max(axis=2) > max(6.0, 2.0 * float(noise.max()))
    target = target | (faint & _grow(target, 4 * grow))
    mask = _grow(target & allowed, grow) & allowed
    count = int(mask.sum())
    if not count:
        return 0, None

    rng = np.random.default_rng(seed)
    fill = background[mask] + rng.normal(0.0, 1.0, (count, channels)).astype(np.float32) * noise
    fill = np.clip(np.rint(fill), 0, 255).astype(np.uint8)
    region = context[inner]
    region[mask] = fill[:, 0] if context.ndim == 2 else fill
    rows, cols = np.nonzero(mask)
    return count, (x0 + int(cols.min()), y0 + int(rows.min()), x0 + int(cols.max()) + 1, y0 + int(rows.max()) + 1)
