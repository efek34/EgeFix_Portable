"""Firma ve tarihe göre PDF ayırma.

Her sayfanın metni ``fitz`` (PyMuPDF) ile okunur; taranmış (resim) sayfalarda
çevrimdışı OCR devreye girer. Firma adı (öncelikle alıcı/“SAYIN” bloğu) ve belge
tarihi tespit edilir, sayfalar ``FirmaAdi_GG-AA-YYYY.pdf`` biçiminde adlandırılıp
bellekte tek bir ZIP arşivinde toplanır. Tamamen çevrimdışı çalışır.
"""

from __future__ import annotations

import io
import re
import unicodedata
import zipfile
from dataclasses import dataclass, field
from datetime import date
from typing import Iterable

from PIL import Image, ImageOps

try:  # PyMuPDF'in güncel adı "pymupdf"; eski sürümlerde yalnızca "fitz" bulunur
    import pymupdf as fitz
except ImportError:  # pragma: no cover
    import fitz

from .ocr_helper import OcrPage, ocr_available, ocr_pages, scanned_page_indexes

UNKNOWN_COMPANY = "BilinmeyenFirma"
UNKNOWN_DATE = "TarihYok"


class PdfError(ValueError):
    """Kullanıcıya gösterilebilecek, Türkçe mesaj taşıyan PDF hatası."""


# --------------------------------------------------------------------------- #
# Ortak yardımcılar
# --------------------------------------------------------------------------- #
def open_pdf(pdf_bytes: bytes) -> fitz.Document:
    """PDF'i bellekten açar; bozuk veya şifreli dosyalarda anlaşılır hata verir."""
    if not pdf_bytes:
        raise PdfError("PDF dosyası boş görünüyor.")
    try:
        doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    except Exception as exc:  # noqa: BLE001 - kullanıcıya sade mesaj veriyoruz
        raise PdfError("PDF dosyası açılamadı. Dosya bozuk olabilir.") from exc
    if doc.needs_pass:
        doc.close()
        raise PdfError("Bu PDF şifre korumalı. Lütfen önce şifresini kaldırın.")
    if doc.page_count == 0:
        doc.close()
        raise PdfError("PDF dosyasında hiç sayfa yok.")
    return doc


IMAGE_EXTENSIONS = (".png", ".jpg", ".jpeg")
_A4 = (595.276, 841.890)  # punto


def is_pdf_bytes(data: bytes) -> bool:
    return b"%PDF-" in (data or b"")[:1024]


def image_to_pdf(image_bytes: bytes) -> bytes:
    """PNG / JPG görseli tek sayfalık bir PDF'e çevirir (tarama gibi işlenebilsin diye).

    Görselin çözünürlük bilgisi mantıklıysa sayfa gerçek boyutunda, değilse A4'e
    sığacak biçimde oluşturulur. Telefonla çekilen fotoğraflardaki yön bilgisi
    (EXIF) uygulanır; saydam alanlar beyaz zemine oturtulur.
    """
    if not image_bytes:
        raise PdfError("Görsel dosyası boş görünüyor.")
    try:
        image = Image.open(io.BytesIO(image_bytes))
        image.load()
    except Exception as exc:  # noqa: BLE001
        raise PdfError("Görsel açılamadı. Dosya bozuk ya da desteklenmeyen bir biçimde olabilir.") from exc

    source_format = (image.format or "").upper()
    orientation = image.getexif().get(0x0112, 1) if hasattr(image, "getexif") else 1
    dpi = image.info.get("dpi") or (0, 0)
    stream = image_bytes
    keep_original = source_format == "JPEG" and image.mode in ("L", "RGB") and orientation in (None, 0, 1)
    if not keep_original:
        image = ImageOps.exif_transpose(image)
        if image.mode in ("RGBA", "LA") or (image.mode == "P" and "transparency" in image.info):
            rgba = image.convert("RGBA")
            flat = Image.new("RGB", rgba.size, (255, 255, 255))
            flat.paste(rgba, mask=rgba.getchannel("A"))
            image = flat
        elif image.mode not in ("1", "L", "RGB"):
            image = image.convert("RGB")
        buffer = io.BytesIO()
        if source_format == "JPEG":
            image.save(buffer, "JPEG", quality=92)
        else:
            image.save(buffer, "PNG", optimize=True)
        stream = buffer.getvalue()

    width_px, height_px = image.size
    try:
        dpi_x, dpi_y = float(dpi[0]), float(dpi[1])
    except (TypeError, ValueError, IndexError):
        dpi_x = dpi_y = 0.0
    width = width_px * 72.0 / dpi_x if dpi_x >= 50 else 0.0
    height = height_px * 72.0 / dpi_y if dpi_y >= 50 else 0.0
    if not (200 <= max(width, height) <= 1300 and min(width, height) >= 100):
        # Çözünürlük bilgisi yok ya da anlamsız (ör. 72 dpi fotoğraf): A4'e sığdır
        box = _A4 if height_px >= width_px else _A4[::-1]
        scale = min(box[0] / width_px, box[1] / height_px)
        width, height = width_px * scale, height_px * scale

    doc = fitz.open()
    try:
        page = doc.new_page(width=width, height=height)
        page.insert_image(page.rect, stream=stream)
        return doc.tobytes(garbage=3, deflate=True)
    except Exception as exc:  # noqa: BLE001
        raise PdfError("Görsel PDF'e dönüştürülemedi.") from exc
    finally:
        doc.close()


def load_document_bytes(data: bytes, name: str = "") -> tuple[bytes, bool]:
    """Yüklenen dosyayı PDF baytlarına çevirir; ``(pdf, görselden_mi)`` döndürür."""
    if is_pdf_bytes(data):
        return data, False
    if name.lower().endswith(IMAGE_EXTENSIONS) or not name.lower().endswith(".pdf"):
        return image_to_pdf(data), True
    return data, False  # .pdf uzantılı ama bozuk: open_pdf anlaşılır hata verir


_CHAR_FIXES = str.maketrans({
    "\u00a0": " ", "\u2007": " ", "\u202f": " ",   # bölünemez boşluklar
    "\u00ad": "-", "\u2010": "-", "\u2011": "-",   # yumuşak/özel tireler
    "\u037e": ";",
})


def normalize_text(text: str) -> str:
    """PDF'ten gelen metindeki bölünemez boşluk ve özel tireleri sadeleştirir."""
    return (text or "").translate(_CHAR_FIXES)


def tr_upper(text: str) -> str:
    """Türkçe kurallarına uygun büyük harfe çevirir (i → İ, ı → I)."""
    return text.replace("i", "İ").replace("ı", "I").upper()


def tr_lower(text: str) -> str:
    """Türkçe kurallarına uygun küçük harfe çevirir (İ → i, I → ı)."""
    return text.replace("İ", "i").replace("I", "ı").lower()


# --------------------------------------------------------------------------- #
# Firma adı tespiti
# --------------------------------------------------------------------------- #
_FOLD_UPPER = str.maketrans("ÇĞİÖŞÜÂÎÛ", "CGIOSUAIU")


def fold_upper(text: str) -> str:
    """Büyük harfe çevirip Türkçe harfleri ASCII'ye indirger (uzunluk korunur).

    OCR çoğu zaman Ş/S, İ/I, Ğ/G gibi harfleri karıştırdığı için anahtar kelime
    aramaları bu sadeleştirilmiş metin üzerinde yapılır.
    """
    return tr_upper(text).translate(_FOLD_UPPER)


_L = "A-Z0-9"  # kelime sınırı için harf/rakam kümesi (sadeleştirilmiş metinde)

# Tek başına bile şirket unvanına işaret eden güçlü ekler
_STRONG_RE = re.compile(
    rf"(?<![{_L}])(?:LTD|LIMITED|ANONIM|SIRKETI?|STI|A\.\s?S|HOLDING|KOOP(?:ERATIFI)?)(?![{_L}])\.?"
    rf"|(?<=\s)AS\.?(?=\s*$)"
)
# Unvanda sık geçen ama tek başına yanıltıcı olabilen ekler (örn. "Tic. Sicil No", "Org. San. Bölgesi")
_WEAK_RE = re.compile(rf"(?<![{_L}])(?:SANAYI|TICARET|SAN|TIC)(?![{_L}])\.?")
_ANY_KEYWORD_RE = re.compile(f"{_STRONG_RE.pattern}|{_WEAK_RE.pattern}")
_NOT_COMPANY_RE = re.compile(
    r"SICIL|MERSIS|ODASI|VERGI|V\.D\.|BOLGE|ORGANIZE|\bOSB\b|\bMAH\b|\bCAD\b|\bSOK\b|\bNO\s*:|"
    r"\bTEL\b|FAKS|\bFAX\b|WWW|@|IBAN"
)

_LABEL_RE = re.compile(
    r"^\s*(?:SAYIN|FIRMA(?:\s+(?:ADI|UNVANI))?|UNVANI?|MUSTERI(?:\s+ADI)?|ALICI|SATICI|"
    r"TEDARIKCI|CARI(?:\s+(?:ADI|HESAP))?|GONDEREN|KIME)\s*[:\-–]?\s+"
)
# Alıcı / muhatap bloğunu başlatan etiketler
_BUYER_RE = re.compile(
    r"^\W{0,3}(?P<label>SAYIN|ALICI(?:\s+(?:FIRMA|UNVANI?|ADI))?|MUSTERI(?:\s+(?:FIRMA|UNVANI?|ADI))?)"
    r"\s*(?P<sep>[:;.\-]?)\s*(?P<rest>.*)$"
)
_CONTACT_RE = re.compile(
    r"^\W*(?:TEL|TELEFON|FAKS|FAX|GSM|CEP|E-?POSTA|E-?MAIL|WEB|WWW|ADRES|VERGI|V\.?\s?D|TARIH|"
    r"SAYFA|SIP|NO\b|TC\b|MERSIS|TIC\.?\s*SICIL)"
)
_GENERIC_RECIPIENTS = {"YETKILI", "ILGILI", "ILGILI KISI", "MUSTERIMIZ", "YETKILILER", "FIRMA YETKILISI"}
_DOC_TITLES = {
    "FATURA", "E-FATURA", "E-ARSIV FATURA", "E-ARSIV", "PROFORMA", "PROFORMA FATURA",
    "TEKLIF", "TEKLIF FORMU", "FIYAT TEKLIFI", "SIPARIS", "SIPARIS FORMU", "SIPARIS TEYIT FORMU",
    "SIPARIS DETAYI FORMU", "SATIS SIPARISI", "SATIN ALMA SIPARISI", "IRSALIYE",
    "SEVK IRSALIYESI", "E-IRSALIYE", "SAYIN", "TARIH", "ASLI", "SURET", "NUSHA",
}


def _letters(text: str) -> int:
    return len(re.findall(r"[^\W\d_]", text))


def _trim_company(line: str) -> str:
    """Satırı firma unvanının bittiği yerde keser ve baştaki etiketi atar."""
    folded = fold_upper(line)
    source = line if len(folded) == len(line) else folded

    end = 0
    for match in _ANY_KEYWORD_RE.finditer(folded):
        end = match.end()
    name = source[:end] if end else source

    label = _LABEL_RE.match(fold_upper(name))
    if label:
        name = name[label.end():]
    return name.strip(" \t:;,-–|'\"“”‘’")


def _only_keywords(name: str) -> bool:
    """Ad yalnızca unvan eklerinden mi oluşuyor? (örn. "LİMİTED ŞİRKETİ")"""
    rest = _ANY_KEYWORD_RE.sub(" ", fold_upper(name))
    rest = re.sub(r"\bVE\b|[\s.,&\-]", "", rest)
    return len(rest) < 2


def _name_like(cell: str) -> bool:
    """Hücre bir firma/kişi adı olabilir mi? (iletişim etiketleri ve sayılar elenir)"""
    cell = cell.strip()
    folded = fold_upper(cell)
    if _letters(cell) < 3 or _CONTACT_RE.match(folded):
        return False
    if folded.strip(" :.,-") in _DOC_TITLES:
        return False
    return _letters(cell) >= 0.5 * len(cell.replace(" ", ""))


def _buyer_company(lines: list[str]) -> str | None:
    """“SAYIN :”, “ALICI:” ya da “MÜŞTERİ:” bloğundaki alıcı firma adını bulur."""
    for index, line in enumerate(lines):
        cells = [cell.strip() for cell in line.split("\t") if cell.strip()]
        if not cells:
            continue
        match = _BUYER_RE.match(fold_upper(cells[0]))
        if not match:
            continue
        rest = cells[0][match.start("rest"):].strip() if len(fold_upper(cells[0])) == len(cells[0]) else ""
        if match.group("label") != "SAYIN" and not match.group("sep") and rest:
            continue  # "MÜŞTERİ TARAFINDAN ..." gibi cümleler etiket değildir

        candidate: str | None = None
        where = index
        if _name_like(rest):
            candidate = rest
        else:
            candidate = next((cell for cell in cells[1:] if _name_like(cell)), None)
            if candidate is None:
                for offset in range(1, 5):  # etiketin altındaki satırlar
                    if index + offset >= len(lines):
                        break
                    following = [c.strip() for c in lines[index + offset].split("\t") if c.strip()]
                    candidate = next((cell for cell in following if _name_like(cell)), None)
                    if candidate is not None:
                        where = index + offset
                        break
        if candidate is None:
            continue
        if fold_upper(candidate).strip(" ,.:;") in _GENERIC_RECIPIENTS:
            continue

        # Unvan alt satıra taşmışsa ("... SANAYİ VE" / "TİCARET LİMİTED ŞİRKETİ") birleştir
        if not _STRONG_RE.search(fold_upper(candidate)) and where + 1 < len(lines):
            below = next((c.strip() for c in lines[where + 1].split("\t") if c.strip()), "")
            folded_below = fold_upper(below)
            if (below and len(below.split()) <= 6 and _STRONG_RE.search(folded_below)
                    and not _NOT_COMPANY_RE.search(folded_below)):
                candidate = f"{candidate} {below}"

        name = _trim_company(candidate)
        if _letters(name) >= 3 and not _only_keywords(name):
            return name
    return None


def detect_company(text: str) -> str | None:
    """Metindeki firma adını bulur.

    Önce alıcı/muhatap bloğuna bakılır (“SAYIN”, “SAYIN :”, “ALICI”, “MÜŞTERİ”);
    yoksa şirket eki taşıyan ilk satır seçilir (LTD, ŞTİ, A.Ş., ANONİM, SANAYİ,
    TİCARET, HOLDİNG, KOOP). Satıcı ve alıcı birlikte geçiyorsa alıcı tercih edilir.
    """
    lines = [ln.strip() for ln in normalize_text(text).splitlines() if ln.strip()]
    buyer = _buyer_company(lines)
    if buyer:
        return buyer

    cells = [cell.strip() for line in lines for cell in line.split("\t") if cell.strip()]
    weak_candidate: str | None = None
    for idx, line in enumerate(cells):
        folded = fold_upper(line)
        strong = _STRONG_RE.search(folded)
        weak = _WEAK_RE.search(folded)
        if not strong and not weak:
            continue
        if not strong and _NOT_COMPANY_RE.search(folded):
            continue

        name = _trim_company(line)
        # Unvan iki satıra bölünmüşse ("ABC OTOMOTİV SAN. VE TİC." / "LTD. ŞTİ.")
        if _only_keywords(name) and idx > 0:
            name = _trim_company(f"{cells[idx - 1]} {line}")
        if _only_keywords(name):
            continue

        if strong:
            return name
        if weak_candidate is None:
            weak_candidate = name
    return weak_candidate


def _prominent_header(page: fitz.Page) -> str | None:
    """Şirket eki bulunamazsa sayfanın üst kısmındaki en belirgin başlık satırını döndürür."""
    candidates: list[tuple[float, float, str]] = []  # (punto, y, metin)
    try:
        blocks = page.get_text("dict").get("blocks", [])
    except Exception:  # noqa: BLE001
        blocks = []

    for block in blocks:
        if block.get("type") != 0:
            continue
        for line in block.get("lines", []):
            spans = line.get("spans", [])
            text = normalize_text("".join(span.get("text", "") for span in spans)).strip()
            if _letters(text) < 3:
                continue
            folded = fold_upper(text).strip(" :.-")
            if folded in _DOC_TITLES or folded.startswith("SAYFA"):
                continue
            if _DATE_RE.fullmatch(text.strip()):
                continue
            size = max((span.get("size", 0.0) for span in spans), default=0.0)
            candidates.append((size, line["bbox"][1], text))
    return _pick_header(candidates, page.rect.height)


def _prominent_header_ocr(ocr: OcrPage, page_height: float) -> str | None:
    """Taranmış sayfada üst kısımdaki en iri yazılı satırı döndürür."""
    candidates: list[tuple[float, float, str]] = []
    for line in ocr.lines:
        text = " ".join(word.text for word in line.cells[0]) if line.cells else ""
        folded = fold_upper(text).strip(" :.-")
        if _letters(text) < 4 or folded in _DOC_TITLES or folded.startswith("SAYFA"):
            continue
        if _CONTACT_RE.match(folded) or _NOT_COMPANY_RE.search(folded):
            continue
        heights = sorted(word.rect.height for word in line.cells[0])
        candidates.append((heights[len(heights) // 2], line.rect.y0, text))
    return _pick_header(candidates, page_height)


def _pick_header(candidates: list[tuple[float, float, str]], page_height: float) -> str | None:
    if not candidates:
        return None
    limit = page_height * 0.4
    top = [c for c in candidates if c[1] <= limit] or candidates
    top.sort(key=lambda c: (-round(c[0], 1), c[1]))
    return top[0][2]


# --------------------------------------------------------------------------- #
# Tarih tespiti
# --------------------------------------------------------------------------- #
_DATE_RE = re.compile(
    r"(?<!\d)(?:(?P<d>\d{1,2})[./](?P<m>\d{1,2})[./](?P<y>\d{4})"
    r"|(?P<y2>\d{4})-(?P<m2>\d{1,2})-(?P<d2>\d{1,2}))(?!\d)"
)
# OCR noktayı virgül okuyabilir ("07,08,2026") ya da araya boşluk koyabilir
_DATE_LOOSE_RE = re.compile(
    r"(?<!\d)(?:(?P<d>\d{1,2})\s?(?P<sep>[.,/])\s?(?P<m>\d{1,2})\s?(?P=sep)\s?(?P<y>\d{4})"
    r"|(?P<y2>\d{4})-(?P<m2>\d{1,2})-(?P<d2>\d{1,2}))(?!\d)"
)
_PRIMARY_DATE_RE = re.compile(
    r"(?:SIPARIS|BELGE|FATURA|DUZENLE\w*|TEKLIF|IRSALIYE|EVRAK)\s*\.?\s*TARIH"
)
_SECONDARY_DATE_RE = re.compile(
    r"VADE|TESLIM|SEVK|ODEME|SON\s|GECERLILIK|BASIM|YAZDIR|TERMIN|REV\b|REVIZYON"
)


def _valid_dates(text: str, loose: bool = False) -> list[tuple[int, int, str]]:
    """Metindeki geçerli tarihleri (başlangıç, bitiş, GG.AA.YYYY) olarak döndürür."""
    found: list[tuple[int, int, str]] = []
    for match in (_DATE_LOOSE_RE if loose else _DATE_RE).finditer(text):
        if match.group("d"):
            day, month, year = match.group("d"), match.group("m"), match.group("y")
        else:
            day, month, year = match.group("d2"), match.group("m2"), match.group("y2")
        try:
            parsed = date(int(year), int(month), int(day))
        except ValueError:
            continue
        if not 1900 <= parsed.year <= 2100:
            continue
        found.append((match.start(), match.end(), parsed.strftime("%d.%m.%Y")))
    return found


def detect_date(text: str, *, loose: bool = False) -> str | None:
    """Belge tarihini bulur (GG.AA.YYYY, GG/AA/YYYY, YYYY-AA-GG) ve GG.AA.YYYY döndürür.

    Öncelik sırası: “Sipariş Tarihi / Belge Tarihi / Fatura Tarihi” etiketli
    tarih, ardından herhangi bir “Tarih” etiketli tarih, sonra ilk tarih. Vade,
    termin, teslim gibi ikincil tarihler yalnızca başka seçenek yoksa kullanılır.
    ``loose`` OCR metinleri içindir (virgüllü/boşluklu yazımları da kabul eder).
    """
    text = normalize_text(text)
    dates = _valid_dates(text, loose)
    if not dates:
        return None

    primary = labelled = plain = None
    for start, end, value in dates:
        before = fold_upper(text[max(0, start - 40):start]).split("\n")[-1]
        after = fold_upper(text[end:end + 10]).split("\n")[0]
        if _SECONDARY_DATE_RE.search(before) or re.match(r"\s*REV", after):
            continue
        if primary is None and _PRIMARY_DATE_RE.search(before):
            primary = value
        if labelled is None and "TARIH" in before:
            labelled = value
        if plain is None:
            plain = value
    return primary or labelled or plain or dates[0][2]


# --------------------------------------------------------------------------- #
# Sayfa analizi ve dosya adı
# --------------------------------------------------------------------------- #
@dataclass
class PageInfo:
    company: str | None
    date: str | None
    scanned: bool = False   # sayfa resim tabanlı mı?
    ocr: bool = False       # bilgiler OCR ile mi okundu?

    @property
    def company_label(self) -> str:
        return self.company or UNKNOWN_COMPANY

    @property
    def date_label(self) -> str:
        return self.date or UNKNOWN_DATE


def analyze_document(doc: fitz.Document, pages: Iterable[int] | None = None) -> dict[int, PageInfo]:
    """Sayfalardaki firma adını ve tarihi tespit eder.

    Seçilebilir metni olan sayfalarda doğrudan PDF metni, taranmış (resim)
    sayfalarda çevrimdışı OCR metni kullanılır.
    """
    indexes = list(range(doc.page_count) if pages is None else pages)
    scanned = set(scanned_page_indexes(doc, indexes))
    recognised = ocr_pages(doc, sorted(scanned)) if scanned and ocr_available() else {}

    infos: dict[int, PageInfo] = {}
    for index in indexes:
        page = doc[index]
        native = normalize_text(page.get_text("text"))
        ocr = recognised.get(index)
        if ocr:
            text = ocr.text + ("\n" + native if native.strip() else "")
            company = detect_company(text) or _prominent_header_ocr(ocr, page.rect.height)
            infos[index] = PageInfo(company, detect_date(text, loose=True), scanned=True, ocr=True)
        else:
            company = detect_company(native) or _prominent_header(page)
            infos[index] = PageInfo(company, detect_date(native), scanned=index in scanned)
    return infos


def analyze_page(page: fitz.Page) -> PageInfo:
    """Bir sayfadaki firma adını ve tarihi tespit eder (gerekirse OCR ile)."""
    return analyze_document(page.parent, [page.number])[page.number]


_TR_ASCII = str.maketrans({
    "ç": "c", "Ç": "C", "ğ": "g", "Ğ": "G", "ı": "i", "İ": "I",
    "ö": "o", "Ö": "O", "ş": "s", "Ş": "S", "ü": "u", "Ü": "U",
})
_RESERVED_NAMES = {
    "CON", "PRN", "AUX", "NUL",
    *(f"COM{i}" for i in range(1, 10)),
    *(f"LPT{i}" for i in range(1, 10)),
}


def sanitize_filename(name: str, *, keep_dots: bool = False, max_len: int = 60) -> str:
    """Metni güvenli bir dosya adı parçasına çevirir.

    Türkçe karakterler ASCII karşılıklarına dönüştürülür (ç→c, ğ→g, ı→i, ö→o,
    ş→s, ü→u), geçersiz yol karakterleri atılır, boşluklar ``_`` olur.
    """
    text = normalize_text(name).translate(_TR_ASCII)
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    text = re.sub(r'[<>:"/\\|?*\x00-\x1f]', " ", text)
    if not keep_dots:
        # "A.S." gibi kısaltmaları bitiştir (A.Ş. → AS), kalan noktaları boşluk yap
        text = re.sub(r"\b([A-Za-z])\.\s?([A-Za-z])\b\.?", r"\1\2", text)
        text = text.replace(".", " ")
    text = re.sub(r"[^A-Za-z0-9._\- ]", " ", text)
    text = re.sub(r"\s+", "_", text.strip())
    text = re.sub(r"_+", "_", text).strip("._- ")
    text = text[:max_len].rstrip("._- ")
    if text.upper() in _RESERVED_NAMES:
        text = f"_{text}"
    return text


def short_company_name(name: str, words: int = 3) -> str:
    """Dosya adı için firma adının ilk birkaç kelimesini alır ("VE" gibi bağlaçlar atlanır)."""
    tokens = [token for token in normalize_text(name).split()
              if fold_upper(token).strip(".,&-") not in ("", "VE")]
    return " ".join(tokens[:words])


def build_filename_stem(info: PageInfo) -> str:
    """Firma ve tarihten dosya adını üretir: ``MODATEKS_DOKUMA_SANAYI_07-07-2026``."""
    company = sanitize_filename(short_company_name(info.company or "")) or UNKNOWN_COMPANY
    when = info.date.replace(".", "-") if info.date else UNKNOWN_DATE
    return f"{company}_{when}"


# --------------------------------------------------------------------------- #
# Ayırma
# --------------------------------------------------------------------------- #
@dataclass
class SplitFile:
    filename: str
    company: str
    date: str
    pages: list[int]  # 1 tabanlı sayfa numaraları
    size: int
    ocr: bool = False


@dataclass
class SplitResult:
    files: list[SplitFile] = field(default_factory=list)
    zip_bytes: bytes = b""
    ocr_pages: int = 0       # OCR ile okunan sayfa sayısı
    unread_pages: int = 0    # taranmış olup okunamayan (OCR yok) sayfa sayısı


def _unique_name(stem: str, used: set[str]) -> str:
    """Aynı ad daha önce kullanıldıysa sonuna _2, _3 ... ekler."""
    candidate = stem
    counter = 2
    while candidate.lower() in used:
        candidate = f"{stem}_{counter}"
        counter += 1
    used.add(candidate.lower())
    return f"{candidate}.pdf"


def split_pdf_by_company_and_date(
    pdf_bytes: bytes, *, merge_consecutive: bool = False
) -> SplitResult:
    """PDF'i firma ve tarihe göre ayırır, sonucu ZIP olarak döndürür.

    Her dosya doğrudan tespit edilen firma ve tarihle adlandırılır
    (``FirmaAdi_GG-AA-YYYY.pdf``); aynı ad yeniden oluşursa ``_2``, ``_3`` eklenir.
    ``merge_consecutive`` açıksa aynı firma ve tarihe ait art arda gelen sayfalar
    tek dosyada toplanır. Taranmış sayfalar çevrimdışı OCR ile okunur.
    """
    src = open_pdf(pdf_bytes)
    try:
        infos = analyze_document(src)

        groups: list[tuple[int, int, PageInfo]] = []  # (ilk, son, bilgi) - 0 tabanlı
        for index in range(src.page_count):
            info = infos[index]
            if (
                merge_consecutive
                and groups
                and groups[-1][2].company == info.company
                and groups[-1][2].date == info.date
            ):
                first, _, first_info = groups[-1]
                groups[-1] = (first, index, first_info)
            else:
                groups.append((index, index, info))

        result = SplitResult(
            ocr_pages=sum(1 for info in infos.values() if info.ocr),
            unread_pages=sum(1 for info in infos.values() if info.scanned and not info.ocr),
        )
        used: set[str] = set()
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
            for first, last, info in groups:
                filename = _unique_name(build_filename_stem(info), used)

                part = fitz.open()
                part.insert_pdf(src, from_page=first, to_page=last)
                data = part.tobytes(garbage=3, deflate=True)
                part.close()

                archive.writestr(filename, data)
                result.files.append(
                    SplitFile(
                        filename=filename,
                        company=info.company_label,
                        date=info.date_label,
                        pages=list(range(first + 1, last + 2)),
                        size=len(data),
                        ocr=info.ocr,
                    )
                )
        result.zip_bytes = buffer.getvalue()
        return result
    finally:
        src.close()
