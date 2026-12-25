"""PDF küçültme (sıkıştırma).

Taranmış ve normal PDF'lerdeki görseller seçilen çözünürlüğe indirilip JPEG
olarak yeniden kodlanır; kullanılmayan nesneler atılır, akışlar sıkıştırılır
ve gömülü yazı tipleri yalnızca kullanılan harflere indirgenir. Tamamen
çevrimdışı çalışır; sonuç hiçbir zaman özgün dosyadan büyük olmaz.
"""

from __future__ import annotations

import io
from dataclasses import dataclass, field

from PIL import Image

try:  # PyMuPDF'in güncel adı "pymupdf"; eski sürümlerde yalnızca "fitz" bulunur
    import pymupdf as fitz
except ImportError:  # pragma: no cover
    import fitz

from .splitter import PdfError, open_pdf

# Ön ayar adı → (hedef DPI, JPEG kalitesi)
COMPRESSION_PRESETS: dict[str, tuple[int, int]] = {
    "Düşük Sıkıştırma (Yüksek Kalite)": (150, 80),
    "Orta Sıkıştırma (Dengeli - E-posta İdeal)": (110, 60),
    "Maksimum Küçültme (En Küçük Boyut)": (85, 45),
}
DEFAULT_PRESET = "Orta Sıkıştırma (Dengeli - E-posta İdeal)"

_MIN_PIXELS = 96 * 96      # bundan küçük görseller (ikon, çizgi) olduğu gibi bırakılır
_DPI_SLACK = 1.08          # hedefin en fazla %8 üstündeki görseller yeniden örneklenmez
_MIN_GAIN = 0.92           # yeni görsel en az %8 küçük değilse eskisi korunur


def format_size(size: int) -> str:
    """Bayt değerini okunaklı yazar: ``3,09 MB`` / ``804 KB`` / ``512 B``."""
    if size >= 1024 * 1024:
        return f"{size / (1024 * 1024):.2f}".replace(".", ",") + " MB"
    if size >= 1024:
        return f"{size / 1024:.0f} KB"
    return f"{size} B"


@dataclass
class CompressReport:
    """Küçültme sonucu: önceki/sonraki boyut ve kazanç."""

    preset: str
    dpi: int
    quality: int
    original_size: int = 0
    compressed_size: int = 0
    images_total: int = 0
    images_recompressed: int = 0
    warnings: list[str] = field(default_factory=list)

    @property
    def saved_bytes(self) -> int:
        return max(0, self.original_size - self.compressed_size)

    @property
    def reduction_percent(self) -> float:
        if not self.original_size:
            return 0.0
        return round(100.0 * self.saved_bytes / self.original_size, 1)

    @property
    def changed(self) -> bool:
        return self.compressed_size < self.original_size

    @property
    def original_label(self) -> str:
        return format_size(self.original_size)

    @property
    def compressed_label(self) -> str:
        return format_size(self.compressed_size)

    @property
    def saved_label(self) -> str:
        return format_size(self.saved_bytes)

    @property
    def summary(self) -> str:
        percent = f"{self.reduction_percent:.1f}".replace(".", ",")
        return f"{self.original_label} → {self.compressed_label} (%{percent} küçüldü)"


def _display_dpi(doc: fitz.Document) -> dict[int, float]:
    """Her görselin sayfada basıldığı en düşük çözünürlük (en büyük gösterim boyutu belirleyicidir)."""
    dpi: dict[int, float] = {}
    for page in doc:
        try:
            infos = page.get_image_info(xrefs=True)
        except Exception:  # noqa: BLE001
            continue
        for info in infos:
            xref = info.get("xref", 0)
            x0, y0, x1, y1 = info["bbox"]
            width_pt, height_pt = abs(x1 - x0), abs(y1 - y0)
            if xref <= 0 or width_pt < 1 or height_pt < 1:
                continue
            a, b, c, d, _, _ = info["transform"]
            if abs(a) + abs(d) < abs(b) + abs(c):  # 90° döndürülmüş yerleşim
                width_pt, height_pt = height_pt, width_pt
            shown = max(info["width"] * 72.0 / width_pt, info["height"] * 72.0 / height_pt)
            dpi[xref] = min(dpi.get(xref, shown), shown)
    return dpi


def _key(doc: fitz.Document, xref: int, name: str) -> tuple[str, str]:
    try:
        return doc.xref_get_key(xref, name)
    except Exception:  # noqa: BLE001
        return ("null", "null")


def _recompress_image(doc: fitz.Document, xref: int, shown_dpi: float, dpi: int, quality: int) -> bool:
    """Görseli hedef çözünürlüğe indirip JPEG olarak yeniden yazar; küçülmediyse dokunmaz."""
    if _key(doc, xref, "ImageMask")[1] == "true" or _key(doc, xref, "Mask")[0] != "null":
        return False  # maske görselleri ve renk anahtarlı saydamlık JPEG ile bozulur
    if _key(doc, xref, "BitsPerComponent")[1] == "1":
        return False  # siyah-beyaz (faks) taramalar zaten çok küçüktür
    old_size = len(doc.xref_stream_raw(xref) or b"")
    if not old_size:
        return False

    pix = fitz.Pixmap(doc, xref)
    if pix.width * pix.height < _MIN_PIXELS or pix.colorspace is None:
        return False
    if pix.alpha:
        pix = fitz.Pixmap(pix, 0)  # saydamlık ayrı bir SMask nesnesinde durur
    if pix.colorspace.n not in (1, 3):
        pix = fitz.Pixmap(fitz.csRGB, pix)
    mode = "L" if pix.n == 1 else "RGB"
    image = Image.frombytes(mode, (pix.width, pix.height), pix.samples)

    scale = dpi / shown_dpi if shown_dpi > dpi * _DPI_SLACK else 1.0
    if scale < 1.0:
        size = (max(1, round(image.width * scale)), max(1, round(image.height * scale)))
        image = image.resize(size, Image.LANCZOS)

    buffer = io.BytesIO()
    image.save(buffer, "JPEG", quality=quality, optimize=True)
    data = buffer.getvalue()
    if len(data) >= old_size * _MIN_GAIN:
        return False

    doc.update_stream(xref, data, compress=False)
    doc.xref_set_key(xref, "Filter", "/DCTDecode")
    doc.xref_set_key(xref, "Width", str(image.width))
    doc.xref_set_key(xref, "Height", str(image.height))
    doc.xref_set_key(xref, "BitsPerComponent", "8")
    doc.xref_set_key(xref, "ColorSpace", "/DeviceGray" if mode == "L" else "/DeviceRGB")
    for name in ("DecodeParms", "Decode", "Interpolate"):
        if _key(doc, xref, name)[0] != "null":
            doc.xref_set_key(xref, name, "null")
    return True


def compress_pdf(pdf_bytes: bytes, preset: str = DEFAULT_PRESET) -> tuple[bytes, CompressReport]:
    """PDF'i seçilen ön ayarla küçültür; (yeni PDF, rapor) döndürür.

    Ön ayarlar: “Düşük Sıkıştırma (Yüksek Kalite)” 150 DPI / kalite 80,
    “Orta Sıkıştırma (Dengeli - E-posta İdeal)” 110 DPI / kalite 60,
    “Maksimum Küçültme (En Küçük Boyut)” 85 DPI / kalite 45.
    Kayıt sırasında ``garbage=4`` ve ``deflate=True`` uygulanır. Sonuç özgün
    dosyadan küçük değilse özgün dosya aynen döndürülür.
    """
    if preset not in COMPRESSION_PRESETS:
        raise PdfError(f"Bilinmeyen sıkıştırma ayarı: {preset}")
    dpi, quality = COMPRESSION_PRESETS[preset]
    report = CompressReport(preset=preset, dpi=dpi, quality=quality,
                            original_size=len(pdf_bytes), compressed_size=len(pdf_bytes))

    doc = open_pdf(pdf_bytes)
    try:
        shown = _display_dpi(doc)
        report.images_total = len(shown)
        failed = 0
        for xref, shown_dpi in shown.items():
            try:
                if _recompress_image(doc, xref, shown_dpi, dpi, quality):
                    report.images_recompressed += 1
            except Exception:  # noqa: BLE001 - tek bir görsel işlenemediyse olduğu gibi kalır
                failed += 1
        if failed:
            report.warnings.append(f"{failed} görsel yeniden sıkıştırılamadı; olduğu gibi bırakıldı.")

        try:  # gömülü yazı tiplerinde yalnızca kullanılan harfleri bırak
            doc.subset_fonts()
        except Exception:  # noqa: BLE001
            pass

        options = dict(garbage=4, deflate=True, deflate_images=True, deflate_fonts=True, clean=False)
        try:
            data = doc.tobytes(use_objstms=1, **options)
        except Exception:  # noqa: BLE001 - eski PyMuPDF sürümleri
            data = doc.tobytes(**options)
    finally:
        doc.close()

    try:  # güvenlik ağı: sonuç açılabiliyor ve sayfa sayısı aynı mı?
        with fitz.open(stream=data, filetype="pdf") as check, fitz.open(stream=pdf_bytes, filetype="pdf") as source:
            valid = check.page_count == source.page_count
    except Exception:  # noqa: BLE001
        valid = False
    if not valid:
        report.warnings.append("Sıkıştırılan dosya doğrulanamadı; özgün dosya korundu.")
        return pdf_bytes, report
    if len(data) >= len(pdf_bytes):
        report.images_recompressed = 0
        return pdf_bytes, report
    report.compressed_size = len(data)
    return data, report
