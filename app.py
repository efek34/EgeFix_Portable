"""FixPDF — Satış & Planlama Belge Stüdyosu.

Tamamen çevrimdışı çalışan Streamlit arayüzü: PDF'leri ve taranmış görselleri
firma ve tarihe göre ayırır, metin/tarih değiştirir ya da siler (aranarak,
önizlemede fareyle alan seçerek ya da sayfadaki kelimelerden seçerek), yeni
metin ekler, boyaları (vurgu ve zemin dolgularını) temizler, kalemleri Excel'e
aktarır, hazır Excel dosyalarını Türkçe sıralar ve dosyaları küçültür. Taranmış belgeler bilgisayardaki Tesseract ile
(çevrimdışı OCR) okunur. Hiçbir yapay zekâ servisi, bulut hizmeti ya da
internet bağlantısı kullanılmaz.
"""

from __future__ import annotations

import hashlib
import io
import re
import time
from pathlib import Path

import streamlit as st
from PIL import Image, ImageDraw, ImageFont
from streamlit import config as st_config

try:  # PyMuPDF'in güncel adı "pymupdf"; eski sürümlerde yalnızca "fitz" bulunur
    import pymupdf as fitz
except ImportError:  # pragma: no cover
    import fitz

from core import (
    COMPRESSION_PRESETS,
    DEFAULT_PRESET,
    MASTER_SHEET,
    POSITION_PRESETS,
    SORT_NONE,
    SORT_PRESETS,
    TEXT_COLORS,
    add_text_to_pdf,
    canvas_box_to_pdf,
    canvas_objects_to_rects,
    compress_pdf,
    dataframe_to_excel_bytes,
    edit_area_in_pdf,
    edit_text_in_pdf,
    edit_word_in_pdf,
    extract_line_items,
    find_company_column,
    format_size,
    list_page_words,
    load_document_bytes,
    ocr_status,
    read_excel_tables,
    remove_highlights_in_pdf,
    resolve_sort_choice,
    scanned_page_indexes,
    sort_choices,
    sort_dataframe,
    split_pdf_by_company_and_date,
)
from core.splitter import PdfError, open_pdf, tr_lower
from core.text_editor import MODE_DELETE, MODE_REPLACE, SOURCE_OCR

try:  # önizleme üzerinde fareyle kutu çizme bileşeni (tamamen yerel çalışır)
    from streamlit_drawable_canvas import st_canvas
except Exception:  # noqa: BLE001 - kurulu değilse alan koordinatla belirlenir
    st_canvas = None

st.set_page_config(layout="wide", page_title="FixPDF | Akıllı Belge Stüdyosu", page_icon="⚡")

# --------------------------------------------------------------------------- #
# Sabitler
# --------------------------------------------------------------------------- #
PREVIEW_DPI = 150
MAX_HISTORY = 8
UPLOAD_TYPES = ["pdf", "png", "jpg", "jpeg"]

TAB_SPLIT = "✂️ Ayır"
TAB_EDIT = "✏️ Değiştir / Sil"
TAB_ADD = "➕ Ekle"
TAB_CLEAN = "🧹 Boya Sil"
TAB_EXCEL = "📊 Excel"
TAB_COMPRESS = "📦 Küçült"
TABS = [TAB_SPLIT, TAB_EDIT, TAB_ADD, TAB_CLEAN, TAB_EXCEL, TAB_COMPRESS]

EDIT_REPLACE = "Bul ve Değiştir"
EDIT_DELETE = "Metni Tamamen Sil"
EDIT_AREA = "Fareyle Alan Seç"
EDIT_WORD = "Sayfadan Kelime Seç"
EDIT_MODES = [EDIT_REPLACE, EDIT_DELETE, EDIT_AREA, EDIT_WORD]
AUTO = "Otomatik"
AREA_SIZES = [AUTO, 6, 7, 8, 9, 10, 11, 12, 14, 16, 18, 20, 24, 28, 36, 48]
AREA_COLORS = [AUTO, *TEXT_COLORS]
AREA_WIDTHS = [560, 680, 800, 920, 1040]  # çizim alanının genişlik seçenekleri (piksel)
EXCEL_TYPES = ["xlsx", "xls"]
SORT_SECOND_NONE = "— Yok —"
CUSTOM_POSITION = "Özel Koordinat (X / Y)"
POSITIONS = [*POSITION_PRESETS, CUSTOM_POSITION]
PRESET_NAMES = list(COMPRESSION_PRESETS)
PRESET_LOW, PRESET_MEDIUM, PRESET_MAX = PRESET_NAMES

SCOPE_ALL = "Tüm sayfalar"
SCOPE_CURRENT = "Geçerli sayfa"
SCOPE_CUSTOM = "Seçili sayfalar"

OCR_BADGE = "🔍 Taranmış Belge Algılandı — Çevrimdışı OCR Aktif"
COMMAND_EXAMPLES = (
    "`firma ve tarihe göre ayır` · `excele aktar` · `boyaları kaldır` · `pdf'i küçült` · "
    "`07.07.2026 -> 15.09.2026` · `01.01.2025 tarihini 25.12.2026 yap` · "
    "`\"TASLAK\" metnini sil` · `\"ONAYLANDI\" ekle sağ üst`"
)

# --------------------------------------------------------------------------- #
# Tema (Koyu Mod / Açık Mod)
# --------------------------------------------------------------------------- #
THEME_DARK, THEME_LIGHT = "dark", "light"
THEME_BUTTON = {THEME_LIGHT: "🌙 Koyu Mod", THEME_DARK: "☀️ Açık Mod"}  # düğme, geçilecek modu gösterir
THEME_QUERY = {THEME_DARK: "koyu", THEME_LIGHT: "acik"}

# Arayüzün kendi bileşenleri için CSS değişkenleri
THEME_VARS = {
    THEME_DARK: {
        "bg": "#0E1117", "card": "#161B22", "border": "#30363D", "text": "#E6EDF3",
        "muted": "#8B949E", "accent": "#6366F1", "accent2": "#8B5CF6",
        "soft": "rgba(99, 102, 241, .16)", "input": "#0E1117",
        "shadow": "0 10px 30px rgba(0, 0, 0, .45)", "glow": "rgba(99, 102, 241, .18)",
        "ok": "#3FB950", "ok-soft": "rgba(63, 185, 80, .16)", "paper": "#30363D",
    },
    THEME_LIGHT: {
        "bg": "#F8FAFC", "card": "#FFFFFF", "border": "#E2E8F0", "text": "#0F172A",
        "muted": "#64748B", "accent": "#4F46E5", "accent2": "#7C3AED",
        "soft": "rgba(79, 70, 229, .08)", "input": "#F8FAFC",
        "shadow": "0 6px 24px rgba(15, 23, 42, .07)", "glow": "rgba(99, 102, 241, .10)",
        "ok": "#059669", "ok-soft": "rgba(16, 185, 129, .14)", "paper": "#CBD5E1",
    },
}
# Streamlit'in yerleşik bileşenleri (girdi kutuları, tablo, açılır menüler) için tema ayarları
THEME_OPTIONS = {
    THEME_DARK: {
        "base": "dark", "primaryColor": "#6366F1", "backgroundColor": "#0E1117",
        "secondaryBackgroundColor": "#0E1117", "textColor": "#E6EDF3", "borderColor": "#30363D",
        "dataframeHeaderBackgroundColor": "#161B22", "showWidgetBorder": True, "baseRadius": "medium",
    },
    THEME_LIGHT: {
        "base": "light", "primaryColor": "#4F46E5", "backgroundColor": "#F8FAFC",
        "secondaryBackgroundColor": "#F8FAFC", "textColor": "#0F172A", "borderColor": "#E2E8F0",
        "dataframeHeaderBackgroundColor": "#F1F5F9", "showWidgetBorder": True, "baseRadius": "medium",
    },
}

CSS = """
<style>
:root { __THEME_VARS__ }
html, body, .stApp, .stApp p, .stApp label, .stApp li, .stApp input, .stApp textarea, .stApp button,
.stApp h1, .stApp h2, .stApp h3, .stApp h4 {
    font-family: "Segoe UI", "Inter", system-ui, -apple-system, sans-serif;
}
.stApp {
    background:
        radial-gradient(1100px 520px at 8% -8%, var(--fx-glow), transparent 62%),
        radial-gradient(900px 480px at 100% 0%, var(--fx-glow), transparent 58%),
        var(--fx-bg);
    color: var(--fx-text);
}
.block-container { padding-top: 1rem; padding-bottom: 2rem; max-width: 1720px; }
header[data-testid="stHeader"] { background: transparent; }
#MainMenu, footer { visibility: hidden; }
[data-testid="stAppDeployButton"], [data-testid="stMainMenu"] { display: none !important; }

/* Üst başlık çubuğu */
.st-key-fxheader {
    background: linear-gradient(120deg, #1e1b4b 0%, #4338ca 52%, #7c3aed 100%);
    border-radius: 18px; padding: 16px 26px; margin-bottom: 6px;
    box-shadow: 0 12px 32px rgba(67, 56, 202, .30); border: 1px solid rgba(255, 255, 255, .08);
}
.fx-brand h1 { color: #fff; font-size: 1.5rem; font-weight: 700; margin: 0; padding: 0; letter-spacing: -.01em; }
.fx-brand p { margin: .25rem 0 .55rem; color: rgba(255, 255, 255, .86); font-size: .93rem; }
.fx-badges { display: flex; gap: 8px; flex-wrap: wrap; }
.fx-badge {
    background: rgba(255, 255, 255, .14); border: 1px solid rgba(255, 255, 255, .25); color: #fff;
    border-radius: 999px; padding: 3px 12px; font-size: .76rem; font-weight: 600; white-space: nowrap;
}
.st-key-theme_toggle button {
    background: rgba(255, 255, 255, .14); color: #fff; border: 1px solid rgba(255, 255, 255, .38);
    border-radius: 999px; font-weight: 700; backdrop-filter: blur(6px); white-space: nowrap;
}
.st-key-theme_toggle button:hover, .st-key-theme_toggle button:focus:not(:active) {
    background: rgba(255, 255, 255, .28); color: #fff; border-color: #fff;
}
.st-key-theme_toggle button p { color: #fff; }

/* Kartlar */
div[class*="st-key-fxcard_"] {
    background: var(--fx-card); border: 1px solid var(--fx-border) !important; border-radius: 16px;
    box-shadow: var(--fx-shadow);
}
.fx-title { font-size: 1.04rem; font-weight: 700; margin: 0 0 .15rem; color: var(--fx-text); }
.fx-sub { font-size: .86rem; color: var(--fx-muted); margin: 0 0 .5rem; }
.fx-empty {
    border: 1.5px dashed var(--fx-accent); border-radius: 16px; padding: 56px 24px;
    text-align: center; background: var(--fx-soft);
}
.fx-empty .icon { font-size: 2.6rem; }
.fx-empty h3 { margin: .4rem 0 .2rem; font-size: 1.15rem; color: var(--fx-text); }
.fx-empty p { margin: 0; color: var(--fx-muted); font-size: .92rem; }
.fx-label {
    display: inline-block; font-size: .78rem; font-weight: 700; letter-spacing: .04em;
    text-transform: uppercase; padding: 3px 10px; border-radius: 999px; margin-bottom: 6px;
}
.fx-before { background: rgba(100, 116, 139, .18); color: var(--fx-muted); }
.fx-after { background: var(--fx-ok-soft); color: var(--fx-ok); }
.fx-ocr {
    display: flex; align-items: center; gap: 8px; background: var(--fx-soft); color: var(--fx-text);
    border: 1px solid var(--fx-accent); border-radius: 12px; padding: 8px 12px; margin: 2px 0 4px;
    font-weight: 700; font-size: .86rem; line-height: 1.3;
}
.fx-ocr small { display: block; font-weight: 500; color: var(--fx-muted); font-size: .78rem; }
.fx-chip {
    display: inline-block; background: var(--fx-soft); color: var(--fx-text); border: 1px solid var(--fx-border);
    border-radius: 999px; padding: 2px 10px; font-size: .78rem; font-weight: 600; margin: 0 4px 4px 0;
}

/* Düğmeler */
.stButton > button, .stDownloadButton > button, .stFormSubmitButton > button {
    border-radius: 10px; font-weight: 600; transition: transform .08s ease, box-shadow .15s ease;
}
.stButton > button[kind="primary"], .stDownloadButton > button[kind="primary"],
.stFormSubmitButton > button[kind="primary"],
button[data-testid="stBaseButton-primary"], button[data-testid="stBaseButton-primaryFormSubmit"] {
    background: linear-gradient(135deg, #4f46e5 0%, #7c3aed 100%); color: #fff; border: 0;
    box-shadow: 0 4px 14px rgba(79, 70, 229, .32);
}
.stButton > button[kind="primary"]:hover, .stDownloadButton > button[kind="primary"]:hover,
.stFormSubmitButton > button[kind="primary"]:hover,
button[data-testid="stBaseButton-primary"]:hover, button[data-testid="stBaseButton-primaryFormSubmit"]:hover {
    transform: translateY(-1px); box-shadow: 0 7px 18px rgba(79, 70, 229, .42); color: #fff;
}
button[data-testid="stBaseButton-primary"] p, button[data-testid="stBaseButton-primaryFormSubmit"] p { color: #fff; }

/* Sekmeler: dar panelde satır atlayabilen hap biçimli düğmeler */
.stTabs [role="tablist"] {
    gap: 6px; flex-wrap: wrap; padding: 2px 0 8px; overflow: visible; border: 0; box-shadow: none;
}
.stTabs > div[data-orientation="horizontal"] { overflow: visible; border: 0; box-shadow: none; }
.stTabs [data-testid="stTab"] {
    height: auto; min-height: 0; padding: 5px 11px; margin: 0; border-radius: 999px;
    border: 1px solid var(--fx-border); background: var(--fx-input); color: var(--fx-text); cursor: pointer;
}
.stTabs [data-testid="stTab"] p { font-size: .83rem; font-weight: 600; white-space: nowrap; color: var(--fx-text); }
.stTabs [data-testid="stTab"]:hover { border-color: var(--fx-accent); }
.stTabs [data-testid="stTab"][aria-selected="true"] {
    background: linear-gradient(135deg, #4f46e5 0%, #7c3aed 100%); border-color: transparent;
    box-shadow: 0 3px 10px rgba(79, 70, 229, .35);
}
.stTabs [data-testid="stTab"][aria-selected="true"] p { color: #fff; }
.stTabs .react-aria-SelectionIndicator { display: none !important; }

[data-testid="InputInstructions"] { display: none !important; }
[data-testid="stFileUploaderDropzone"] {
    border-radius: 14px; border: 1.5px dashed var(--fx-accent); background: var(--fx-soft);
}
/* Yükleme alanının yerleşik İngilizce metinlerini Türkçeleştir */
[data-testid="stFileUploaderDropzone"] button [data-testid="stMarkdownContainer"] p { font-size: 0 !important; }
[data-testid="stFileUploaderDropzone"] button [data-testid="stMarkdownContainer"] p::after {
    content: "Dosya Seç"; font-size: .875rem;
}
[data-testid="stFileUploaderDropzoneInstructions"] * { font-size: 0 !important; line-height: 0 !important; }
[data-testid="stFileUploaderDropzoneInstructions"]::after {
    content: "PDF, PNG ya da JPG dosyasını buraya sürükleyin · en çok __MAX_UPLOAD__ MB";
    font-size: .8rem; color: var(--fx-muted);
}
.st-key-excel_upload [data-testid="stFileUploaderDropzoneInstructions"]::after {
    content: "Excel dosyasını (.xlsx / .xls) buraya sürükleyin · en çok __MAX_UPLOAD__ MB";
}
.fx-select {
    display: flex; align-items: center; gap: 8px; flex-wrap: wrap; background: var(--fx-ok-soft); color: var(--fx-text);
    border: 1px solid var(--fx-ok); border-radius: 12px; padding: 7px 12px; margin: 2px 0 6px;
    font-weight: 600; font-size: .84rem; line-height: 1.35;
}
.fx-select.none { background: var(--fx-soft); border: 1px dashed var(--fx-accent); font-weight: 500; }
.fx-select small { color: var(--fx-muted); font-weight: 500; }
.fx-hint {
    background: var(--fx-soft); border: 1px solid var(--fx-border); border-radius: 12px; padding: 8px 12px;
    font-size: .84rem; color: var(--fx-text); margin: 0 0 6px; line-height: 1.4;
}
.st-key-fxcanvas { border-radius: 8px; overflow-x: auto; padding-top: 2.4rem; }
[data-testid="stImage"] img, [data-testid="stImageContainer"] img {
    border-radius: 8px; border: 1px solid var(--fx-paper);
    box-shadow: 0 3px 16px rgba(15, 23, 42, .18);
}
[data-testid="stTextInput"] input, [data-testid="stTextArea"] textarea { border-radius: 10px; }
[data-testid="stMetric"] {
    background: var(--fx-soft); border: 1px solid var(--fx-border); border-radius: 14px; padding: 10px 14px;
}
</style>
"""

HEADER = """
<div class="fx-brand">
  <h1>⚡ FixPDF — Satış &amp; Planlama Belge Stüdyosu</h1>
  <p>PDF ve taranmış belgeleri ayırın, düzeltin, temizleyin, küçültün; kalemleri Excel'e aktarın.</p>
  <div class="fx-badges">
    <span class="fx-badge">🔒 %100 çevrimdışı</span>
    <span class="fx-badge">🔍 Çevrimdışı OCR (Türkçe + İngilizce)</span>
    <span class="fx-badge">📄 Belgeleriniz bilgisayarınızda kalır</span>
  </div>
</div>
"""


def current_theme() -> str:
    ss = st.session_state
    if ss.get("theme") not in (THEME_DARK, THEME_LIGHT):
        ss["theme"] = THEME_DARK if st.query_params.get("tema") == THEME_QUERY[THEME_DARK] else THEME_LIGHT
    return ss["theme"]


def toggle_theme() -> None:
    ss = st.session_state
    ss["theme"] = THEME_LIGHT if current_theme() == THEME_DARK else THEME_DARK
    st.query_params["tema"] = THEME_QUERY[ss["theme"]]  # sayfa yenilense de tercih korunur


def sync_theme() -> None:
    """Seçilen temayı Streamlit'in yerleşik bileşenlerine de uygular.

    Tema ayarları sunucu tarafında güncellenir; tarayıcı yeni renkleri bir
    sonraki çalıştırmada aldığı için değişiklik olduysa sayfa bir kez yenilenir.
    """
    changed = False
    for key, value in THEME_OPTIONS[current_theme()].items():
        try:
            if st_config.get_option(f"theme.{key}") != value:
                st_config.set_option(f"theme.{key}", value)
                changed = True
        except Exception:  # noqa: BLE001 - eski Streamlit sürümünde olmayan ayar
            continue
    if changed:
        st.rerun()


def theme_css(max_upload: int) -> str:
    variables = " ".join(f"--fx-{name}: {value};" for name, value in THEME_VARS[current_theme()].items())
    return CSS.replace("__THEME_VARS__", variables).replace("__MAX_UPLOAD__", str(max_upload))


# --------------------------------------------------------------------------- #
# Oturum durumu
# --------------------------------------------------------------------------- #
STATE_DEFAULTS = {
    "doc": None, "doc_key": "", "doc_name": "", "original": None, "upload_id": None,
    "history": [], "result": None, "result_seq": 0, "flash": [], "flash_shown": False, "flash_hold_until": 0.0,
    "page_sel": 1, "show_grid": False, "cmd_text": "",
    "split_merge": False,
    "edit_mode": EDIT_REPLACE, "edit_find": "", "edit_new": "",
    "add_text": "", "add_position": POSITION_PRESETS[0], "add_x": 50.0, "add_y": 50.0,
    "add_size": 12, "add_color": "Siyah", "add_bold": False,
    "clean_gray": True, "clean_empty": False,
    "compress_preset": DEFAULT_PRESET, "doc_from_image": False,
    "area_text": "", "area_keep_lines": True, "area_size": AUTO, "area_color": AUTO, "area_bold": False,
    "area_manual": False, "area_x0": 50.0, "area_y0": 50.0, "area_x1": 250.0, "area_y1": 80.0,
    "area_width": 680, "area_cache": None, "word_new": "",
    "excel_upload_id": None, "excel_tables": None, "excel_name": "",
}


def init_state() -> None:
    for key, value in STATE_DEFAULTS.items():
        if key not in st.session_state:
            st.session_state[key] = list(value) if isinstance(value, list) else value


def digest(data: bytes) -> str:
    return hashlib.md5(data).hexdigest()  # noqa: S324 - yalnızca önbellek anahtarı


FLASH_HOLD_SECONDS = 4.0  # çizim alanı yeniden kurulurken sayfa bir kez daha çizilir; mesaj o arada kaybolmasın


def flash(level: str, message: str) -> None:
    ss = st.session_state
    if ss.flash_shown:  # ekranda tutulan eski mesajlar, yenisi gelince kalkar
        ss.flash, ss.flash_shown = [], False
    ss.flash.append((level, message))


def hold_flash() -> None:
    """Sıradaki mesajları kısa süre ekranda tutar (çizim alanının kendi yenilemesi onları silmesin)."""
    st.session_state.flash_hold_until = time.monotonic() + FLASH_HOLD_SECONDS


def render_flash(area) -> None:
    ss = st.session_state
    holding = time.monotonic() < ss.flash_hold_until
    if ss.flash_shown and not holding:
        ss.flash = []  # tutma süresi doldu; daha önce gösterilenler yinelenmez
    messages = list(ss.flash)
    if holding and messages:
        ss.flash_shown = True
    else:
        ss.flash, ss.flash_shown = [], False
    show = {"success": area.success, "info": area.info, "warning": area.warning, "error": area.error}
    icons = {"success": "✅", "info": "ℹ️", "warning": "⚠️", "error": "⛔"}
    for level, message in messages:
        show.get(level, area.info)(message, icon=icons.get(level))


def load_document(data: bytes, name: str, upload_id: str) -> None:
    """Yüklenen PDF'i ya da görseli (PNG/JPG → tek sayfalık PDF) çalışma belgesi yapar."""
    ss = st.session_state
    try:
        pdf, from_image = load_document_bytes(data, name)
        with open_pdf(pdf) as doc:
            pages = doc.page_count
    except PdfError as exc:
        ss.update(doc=None, original=None, doc_key="", doc_name="", upload_id=upload_id,
                  history=[], result=None, page_sel=1, doc_from_image=False)
        flash("error", f"**{name}** yüklenemedi: {exc}")
        return
    ss.update(doc=pdf, original=pdf, doc_key=digest(pdf), doc_name=name, upload_id=upload_id,
              history=[], result=None, page_sel=1, doc_from_image=from_image)
    intro = (f"**{name}** yüklendi — görsel tek sayfalık PDF'e dönüştürüldü." if from_image
             else f"**{name}** yüklendi — {pages} sayfa.")
    flash("success", f"{intro} Soldaki araçlardan birini seçin ya da komut çubuğuna ne yapmak "
                     "istediğinizi yazın.")


def clear_document() -> None:
    st.session_state.update(doc=None, original=None, doc_key="", doc_name="", upload_id=None,
                            history=[], result=None, page_sel=1, doc_from_image=False)


def commit_edit(new_bytes: bytes, pages: list[int], title: str, summary: str,
                metrics: dict | None = None) -> None:
    """Düzenlenmiş belgeyi çalışma belgesi yapar ve Önce/Sonra karşılaştırmasını hazırlar."""
    ss = st.session_state
    before = ss.doc
    ss.history = (ss.history + [before])[-MAX_HISTORY:]
    ss.doc, ss.doc_key = new_bytes, digest(new_bytes)
    ss.result_seq += 1
    ss.result = {"kind": "compare", "title": title, "summary": summary,
                 "before": before, "before_key": digest(before), "pages": pages, "metrics": metrics}
    if pages and ss.page_sel not in pages:
        ss.page_sel = pages[0]


def undo_last() -> None:
    ss = st.session_state
    if ss.history:
        ss.doc = ss.history.pop()
        ss.doc_key = digest(ss.doc)
        ss.result = None
        flash("info", "Son işlem geri alındı.")


def reset_to_original() -> None:
    ss = st.session_state
    if ss.original is not None:
        ss.doc, ss.doc_key = ss.original, digest(ss.original)
        ss.history, ss.result = [], None
        flash("info", "Belge, yüklediğiniz özgün hâline döndürüldü.")


def close_result() -> None:
    st.session_state.result = None


def step_page(delta: int, total: int) -> None:
    st.session_state.page_sel = min(max(st.session_state.page_sel + delta, 1), total)


def go_to_page(number: int) -> None:
    st.session_state.page_sel = number


# --------------------------------------------------------------------------- #
# Önizleme
# --------------------------------------------------------------------------- #
@st.cache_data(show_spinner=False, max_entries=32)
def page_sizes(doc_key: str, _pdf: bytes) -> list[tuple[float, float]]:
    """Her sayfanın görünen boyutu (punto)."""
    with fitz.open(stream=_pdf, filetype="pdf") as doc:
        return [(page.rect.width, page.rect.height) for page in doc]


@st.cache_data(show_spinner=False, max_entries=32)
def scanned_pages(doc_key: str, _pdf: bytes) -> list[int]:
    """Taranmış (resim tabanlı) sayfaların 1 tabanlı numaraları."""
    with fitz.open(stream=_pdf, filetype="pdf") as doc:
        return [index + 1 for index in scanned_page_indexes(doc)]


@st.cache_data(show_spinner=False, max_entries=32)
def scan_resolution(doc_key: str, _pdf: bytes) -> int | None:
    """Taranmış sayfalardaki tam sayfa görsellerin en düşük çözünürlüğü (DPI)."""
    lowest: float | None = None
    with fitz.open(stream=_pdf, filetype="pdf") as doc:
        for index in scanned_page_indexes(doc):
            page = doc[index]
            area = abs(page.rect.width * page.rect.height) or 1.0
            for info in page.get_image_info():
                x0, y0, x1, y1 = info["bbox"]
                if (x1 - x0) * (y1 - y0) < 0.5 * area or x1 - x0 < 1:
                    continue
                dpi = max(info["width"], info["height"]) * 72.0 / max(x1 - x0, y1 - y0)
                lowest = dpi if lowest is None else min(lowest, dpi)
    return round(lowest) if lowest else None


def low_resolution_note() -> None:
    """Düşük çözünürlüklü taramalarda OCR hatalarının artabileceğini hatırlatır."""
    ss = st.session_state
    if ss.doc is None or not ocr_status().available:
        return
    dpi = scan_resolution(ss.doc_key, ss.doc)
    if dpi is not None and dpi < 140:
        flash("info", f"Bu tarama düşük çözünürlüklü (yaklaşık {dpi} DPI). OCR bazı harf ve rakamları "
                      "yanlış okuyabilir; sonuçları gözden geçirin. En iyi sonuç için 200–300 DPI tarayın.")


def has_scans() -> bool:
    ss = st.session_state
    return ss.doc is not None and bool(scanned_pages(ss.doc_key, ss.doc))


def busy(message: str) -> str:
    """İlerleme metni; taranmış belgelerde OCR'ın çalıştığını da belirtir."""
    if has_scans() and ocr_status().available:
        return f"{message} Taranmış sayfalar çevrimdışı OCR ile okunuyor…"
    return message


@st.cache_resource(show_spinner=False)
def guide_font(size: int):
    for path in (r"C:\Windows\Fonts\arialbd.ttf", r"C:\Windows\Fonts\arial.ttf"):
        try:
            return ImageFont.truetype(path, size)
        except OSError:
            continue
    return ImageFont.load_default()


def draw_guides(png: bytes, scale: float, size: tuple[float, float], grid: bool,
                marker: tuple[float, float] | None, boxes: tuple = ()) -> bytes:
    """Önizlemeye koordinat ızgarasını (punto), seçili X/Y noktasını ve seçim kutularını çizer."""
    image = Image.open(io.BytesIO(png)).convert("RGBA")
    layer = Image.new("RGBA", image.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(layer)
    font = guide_font(max(11, int(9 * scale)))
    width, height = image.size

    def label(x: float, y: float, text: str, color=(55, 48, 163, 255)) -> None:
        box = draw.textbbox((x, y), text, font=font)
        draw.rectangle((box[0] - 3, box[1] - 2, box[2] + 3, box[3] + 2), fill=(255, 255, 255, 215))
        draw.text((x, y), text, font=font, fill=color)

    if grid:
        for value in range(0, int(size[0]) + 1, 50):
            major = value % 100 == 0
            x = value * scale
            draw.line([(x, 0), (x, height)], fill=(79, 70, 229, 120 if major else 55), width=2 if major else 1)
        for value in range(0, int(size[1]) + 1, 50):
            major = value % 100 == 0
            y = value * scale
            draw.line([(0, y), (width, y)], fill=(79, 70, 229, 120 if major else 55), width=2 if major else 1)
        for value in range(100, int(size[0]) + 1, 100):
            label(value * scale + 4, 4, str(value))
        for value in range(100, int(size[1]) + 1, 100):
            label(4, value * scale + 4, str(value))
        label(4, 4, "X→ / Y↓ (pt)")

    for x0, y0, x1, y1 in boxes:  # seçili alan / kelime
        frame = (x0 * scale - 3, y0 * scale - 3, x1 * scale + 3, y1 * scale + 3)
        draw.rectangle(frame, fill=(99, 102, 241, 55), outline=(79, 70, 229, 255), width=3)

    if marker is not None:
        mx, my = marker[0] * scale, marker[1] * scale
        red = (220, 38, 38, 255)
        draw.line([(mx - 26, my), (mx + 26, my)], fill=red, width=3)
        draw.line([(mx, my - 26), (mx, my + 26)], fill=red, width=3)
        draw.ellipse((mx - 7, my - 7, mx + 7, my + 7), outline=red, width=3)
        text = f"X {marker[0]:.0f} · Y {marker[1]:.0f}"
        tx = min(mx + 12, width - 190)
        ty = my + 12 if my + 44 < height else my - 40
        label(max(tx, 4), ty, text, color=red)

    out = io.BytesIO()
    Image.alpha_composite(image, layer).convert("RGB").save(out, format="PNG")
    return out.getvalue()


@st.cache_data(show_spinner=False, max_entries=96)
def render_page(doc_key: str, index: int, grid: bool, marker: tuple[float, float] | None,
                _pdf: bytes, boxes: tuple = ()) -> bytes:
    """Sayfayı 150 DPI net bir PNG olarak üretir; ``boxes`` (punto) seçim kutuları olarak çizilir."""
    with fitz.open(stream=_pdf, filetype="pdf") as doc:
        page = doc[index]
        png = page.get_pixmap(dpi=PREVIEW_DPI, alpha=False).tobytes("png")
        size = (page.rect.width, page.rect.height)
    if grid or marker is not None or boxes:
        png = draw_guides(png, PREVIEW_DPI / 72, size, grid, marker, boxes)
    return png


@st.cache_data(show_spinner=False, max_entries=48)
def canvas_background(doc_key: str, index: int, grid: bool, _pdf: bytes) -> bytes:
    """Çizim alanının zemini: sayfa önizlemesi (tarayıcıya hızlı gitmesi için JPEG)."""
    image = Image.open(io.BytesIO(render_page(doc_key, index, grid, None, _pdf))).convert("RGB")
    out = io.BytesIO()
    image.save(out, format="JPEG", quality=88)
    return out.getvalue()


@st.cache_data(show_spinner=False, max_entries=64)
def page_words(doc_key: str, index: int, _pdf: bytes) -> list[dict]:
    """Sayfada tespit edilen kelimeler (gerçek metin ya da OCR), okuma sırasıyla."""
    return [
        {"text": word.text, "rect": tuple(round(value, 2) for value in word.rect), "line": word.line,
         "ocr": word.source == SOURCE_OCR}
        for word in list_page_words(_pdf, index)
    ]


# --------------------------------------------------------------------------- #
# Fareyle alan seçimi ve kelime seçici
# --------------------------------------------------------------------------- #
def active_tab() -> str:
    return st.session_state.get("tool_tab") or TAB_SPLIT


def edit_view() -> str | None:
    """“Değiştir / Sil” sekmesi açıksa seçili işlem türünü döndürür."""
    ss = st.session_state
    return ss.edit_mode if ss.doc is not None and active_tab() == TAB_EDIT else None


def manual_area() -> bool:
    """Alan fareyle mi, yoksa elle girilen koordinatla mı belirleniyor?"""
    return bool(st.session_state.area_manual) or st_canvas is None


def canvas_size(page_w: float, page_h: float) -> tuple[int, int]:
    width = int(st.session_state.area_width)
    return width, max(1, round(width * page_h / page_w))


def canvas_key() -> str:
    """Çizim alanının anahtarı: belge ya da sayfa değişince eski kutular temizlenir."""
    ss = st.session_state
    return f"area_canvas_{ss.doc_key[:12]}_{ss.page_sel}_{ss.area_width}"


def area_rects() -> list[tuple[float, float, float, float]]:
    """Geçerli sayfada seçili alan(lar), PDF puntosu olarak."""
    ss = st.session_state
    if ss.doc is None:
        return []
    page_size = page_sizes(ss.doc_key, ss.doc)[ss.page_sel - 1]
    if manual_area():
        x0, x1 = sorted((float(ss.area_x0), float(ss.area_x1)))
        y0, y1 = sorted((float(ss.area_y0), float(ss.area_y1)))
        box = canvas_box_to_pdf((x0, y0, x1 - x0, y1 - y0), page_size, page_size)
        return [box] if box else []
    key = canvas_key()
    try:  # bileşenin en güncel değeri, bu çalıştırmada henüz çizilmeden önce de okunabilir
        drawing = (dict(ss[key]).get("drawing") or {}).get("raw") if key in ss else None
    except Exception:  # noqa: BLE001
        drawing = None
    if drawing is None:
        cached = ss.area_cache
        return list(cached[1]) if cached and cached[0] == key else []
    return canvas_objects_to_rects(drawing, canvas_size(*page_size), page_size)


def word_key() -> str:
    ss = st.session_state
    return f"word_pick_{ss.doc_key[:12]}_{ss.page_sel}"


def selected_word() -> dict | None:
    """Kelime seçicide seçili kelime (yoksa ``None``)."""
    ss = st.session_state
    choice = ss.get(word_key())
    if ss.doc is None or choice is None:
        return None
    words = page_words(ss.doc_key, ss.page_sel - 1, ss.doc)
    return words[choice] if isinstance(choice, int) and 0 <= choice < len(words) else None


def word_labels(words: list[dict]) -> list[str]:
    """Açılır listede gösterilecek, yinelenen kelimeleri de ayırt eden etiketler."""
    seen: dict[tuple[str, int], int] = {}
    labels = []
    for word in words:
        key = (word["text"], word["line"])
        seen[key] = seen.get(key, 0) + 1
        repeat = f" · {seen[key]}. geçiş" if seen[key] > 1 else ""
        labels.append(f"{word['text']}   ·   satır {word['line']}{repeat}")
    return labels


# --------------------------------------------------------------------------- #
# Sayfa kapsamı
# --------------------------------------------------------------------------- #
def parse_page_spec(spec: str, total: int) -> list[int]:
    """"1, 3, 5-7" biçimindeki ifadeyi 0 tabanlı sayfa listesine çevirir."""
    pages: set[int] = set()
    for part in re.split(r"[,;\s]+", (spec or "").strip()):
        if not part:
            continue
        match = re.fullmatch(r"(\d+)(?:\s*[-–]\s*(\d+))?", part)
        if not match:
            raise PdfError(f"Sayfa ifadesi anlaşılamadı: “{part}”. Örnek: 1, 3, 5-7")
        first = int(match.group(1))
        last = int(match.group(2) or first)
        if first > last:
            first, last = last, first
        if first < 1 or last > total:
            raise PdfError(f"Sayfa numaraları 1 ile {total} arasında olmalıdır.")
        pages.update(range(first - 1, last))
    if not pages:
        raise PdfError("Lütfen en az bir sayfa numarası yazın. Örnek: 1, 3, 5-7")
    return sorted(pages)


def page_scope(prefix: str, total: int):
    """Araçlar için sayfa kapsamı seçimi. Seçimi çözen bir işlev döndürür."""
    choice = st.radio("Sayfa kapsamı", [SCOPE_ALL, SCOPE_CURRENT, SCOPE_CUSTOM], horizontal=True,
                      key=f"{prefix}_scope")
    spec = ""
    if choice == SCOPE_CUSTOM:
        spec = st.text_input("Sayfalar", key=f"{prefix}_pages", placeholder="örn. 1, 3, 5-7",
                             help="Virgülle ayırın, aralık için tire kullanın.")

    def resolve() -> list[int] | None:
        if choice == SCOPE_ALL:
            return None
        if choice == SCOPE_CURRENT:
            return [st.session_state.page_sel - 1]
        return parse_page_spec(spec, total)

    return resolve


def pages_text(pages: list[int]) -> str:
    return ", ".join(str(p) for p in pages)


# --------------------------------------------------------------------------- #
# İş akışları (sekmeler ve komut çubuğu ortak kullanır)
# --------------------------------------------------------------------------- #
def guarded(action) -> None:
    """İş akışını çalıştırır; hataları kullanıcıya Türkçe ve sade biçimde gösterir."""
    if st.session_state.doc is None:
        flash("warning", "Önce sol taraftan bir PDF ya da görsel (PNG / JPG) yükleyin.")
        return
    try:
        action()
    except PdfError as exc:
        flash("error", str(exc))
    except Exception as exc:  # noqa: BLE001
        flash("error", f"İşlem tamamlanamadı: {exc}")


_PAGE_WARNING_RE = re.compile(r"^Sayfa (\d+): (.+)$")


def flash_warnings(warnings: list[str]) -> None:
    """Uyarıları gösterir; yalnızca sayfa numarası farklı olanları tek satırda toplar."""
    grouped: dict[str, list[str]] = {}
    for warning in warnings:
        match = _PAGE_WARNING_RE.match(warning)
        if match:
            grouped.setdefault(match.group(2), []).append(match.group(1))
        else:
            grouped.setdefault(warning, [])
    for message, pages in grouped.items():
        flash("warning", f"Sayfa {', '.join(pages)}: {message}" if pages else message)


def ocr_missing_note() -> str:
    return ("Bu belge taranmış (resim) sayfalar içeriyor ancak çevrimdışı OCR motoru (Tesseract) "
            "kullanılamıyor: " + (ocr_status().message or "kurulum bulunamadı."))


def run_split(merge: bool = False) -> None:
    def action() -> None:
        ss = st.session_state
        with st.spinner(busy("Sayfalar firma ve tarihe göre ayrılıyor…")):
            result = split_pdf_by_company_and_date(ss.doc, merge_consecutive=merge)
        ss.result_seq += 1
        ss.result = {"kind": "split", "files": result.files, "zip": result.zip_bytes,
                     "ocr_pages": result.ocr_pages}
        extra = f" {result.ocr_pages} sayfa çevrimdışı OCR ile okundu." if result.ocr_pages else ""
        flash("success", f"Belge {len(result.files)} dosyaya ayrıldı.{extra} Dosya listesi ve ZIP indirme "
                         "bağlantısı önizleme panelinde.")
        if result.unread_pages:
            flash("warning", ocr_missing_note())
        elif result.ocr_pages:
            low_resolution_note()
    guarded(action)


def run_edit(find: str, new: str, mode: str, pages: list[int] | None = None) -> None:
    def action() -> None:
        ss = st.session_state
        label = "değiştiriliyor" if mode == MODE_REPLACE else "siliniyor"
        with st.spinner(busy(f"Metin {label}…")):
            data, report = edit_text_in_pdf(ss.doc, find, new, mode=mode, pages=pages)
        if not report.count:
            if has_scans() and ocr_status().available:
                hint = ("Taranmış sayfalar OCR ile de arandı. Yazımı kontrol edin ya da daha kısa bir "
                        "ifade (ör. tek kelime) deneyin.")
            else:
                hint = "Yazımı kontrol edin."
            flash("warning", f"“{find.strip()}” ifadesi seçilen sayfalarda bulunamadı. {hint}")
            flash_warnings(report.warnings)
            return
        via_ocr = " · taranmış sayfada OCR ile bulundu" if report.ocr_pages else ""
        if mode == MODE_REPLACE:
            title = "Bul ve Değiştir"
            summary = (f"“{find.strip()}” → “{new.strip()}” · {report.count} yerde değiştirildi "
                       f"(sayfa {pages_text(report.pages)}){via_ocr}")
        else:
            title = "Metni Tamamen Sil"
            summary = (f"“{find.strip()}” · {report.count} yerden silindi "
                       f"(sayfa {pages_text(report.pages)}){via_ocr}")
        commit_edit(data, report.pages, title, summary)
        flash("success", summary)
        flash_warnings(report.warnings)
    guarded(action)


def run_area(rects: list, text: str = "") -> None:
    """Önizlemede seçilen alan(lar)ı siler; ``text`` verilirse yerine o metni yazar."""
    def action() -> None:
        ss = st.session_state
        writing = bool(text.strip())
        if not rects:
            how = ("koordinatları girin" if manual_area()
                   else "sağdaki önizlemede fareyle sürükleyerek bir kutu çizin")
            flash("warning", f"Önce bir alan seçin: {how}.")
            return
        size = None if ss.area_size == AUTO else float(ss.area_size)
        color = None if ss.area_color == AUTO else ss.area_color
        with st.spinner("Seçili alana metin yazılıyor…" if writing else "Seçili alan siliniyor…"):
            data, report = edit_area_in_pdf(
                ss.doc, ss.page_sel - 1, rects, text if writing else "", keep_lines=bool(ss.area_keep_lines),
                fontsize=size, color=color, bold=True if ss.area_bold else None,
            )
        if not report.count:
            flash("info", "Seçili alanda silinecek yazı ya da işaret bulunamadı.")
            flash_warnings(report.warnings)
            return
        count = f"{report.count} alan" if report.count > 1 else "Seçili alan"
        if writing:
            title = "Seçili Alana Metin Yaz"
            shown = " / ".join(line.strip() for line in text.strip().splitlines() if line.strip())
            summary = f"{count} temizlendi ve “{shown}” yazıldı (sayfa {ss.page_sel})"
        else:
            title = "Seçili Alanı Sil"
            summary = f"{count} silindi (sayfa {ss.page_sel})"
        commit_edit(data, report.pages, title, summary)
        flash("success", summary)
        flash_warnings(report.warnings)
        hold_flash()
        st.rerun()  # soldaki seçim özeti ve çizim alanı yeni belgeyle hemen tazelensin
    guarded(action)


def run_word(word: dict | None, new: str, mode: str) -> None:
    """Kelime seçiciden seçilen kelimeyi siler ya da değiştirir."""
    def action() -> None:
        ss = st.session_state
        if word is None:
            flash("warning", "Önce listeden bir kelime seçin.")
            return
        with st.spinner("Kelime değiştiriliyor…" if mode == MODE_REPLACE else "Kelime siliniyor…"):
            data, report = edit_word_in_pdf(ss.doc, ss.page_sel - 1, word["rect"], new, mode=mode)
        if not report.count:
            flash("warning", f"“{word['text']}” kelimesi işlenemedi. Kelimeyi listeden yeniden seçin.")
            flash_warnings(report.warnings)
            return
        where = f"sayfa {ss.page_sel}, satır {word['line']}"
        via_ocr = " · OCR ile bulundu" if word["ocr"] else ""
        if mode == MODE_REPLACE:
            summary = f"“{word['text']}” → “{new.strip()}” · seçilen kelime değiştirildi ({where}){via_ocr}"
        else:
            summary = f"“{word['text']}” · seçilen kelime silindi ({where}){via_ocr}"
        commit_edit(data, report.pages, EDIT_WORD, summary)
        flash("success", summary)
        flash_warnings(report.warnings)
        st.rerun()  # kelime listesi düzenlenmiş belgeden yeniden okunsun
    guarded(action)


def open_excel_table() -> None:
    """Yüklenen Excel dosyasının seçili sayfasını sonuç tablosu olarak açar."""
    ss = st.session_state
    tables = ss.excel_tables or {}
    if not tables:
        return
    sheet = ss.get("excel_sheet") if ss.get("excel_sheet") in tables else next(iter(tables))
    ss.result_seq += 1
    ss.result = {"kind": "excel", "source": "excel", "frame": tables[sheet], "ocr_pages": [],
                 "name": Path(ss.excel_name).stem or "tablo", "sheet": sheet}


def load_excel(data: bytes, name: str, upload_id: str) -> None:
    """Yüklenen .xlsx / .xls dosyasını okur ve tabloyu önizleme panelinde açar."""
    ss = st.session_state
    ss.excel_upload_id = upload_id
    try:
        tables = read_excel_tables(data, name)
    except PdfError as exc:
        ss.excel_tables, ss.excel_name = None, ""
        flash("error", str(exc))
        return
    except Exception as exc:  # noqa: BLE001
        ss.excel_tables, ss.excel_name = None, ""
        flash("error", f"**{name}** okunamadı: {exc}")
        return
    ss.excel_tables, ss.excel_name = tables, name
    ss["excel_sheet"] = next(iter(tables))
    open_excel_table()
    rows = len(tables[ss["excel_sheet"]])
    more = f" Dosyada {len(tables)} dolu sayfa var; “Çalışma sayfası” listesinden seçebilirsiniz." if len(tables) > 1 else ""
    flash("success", f"**{name}** okundu — {rows} satır.{more} Tabloyu önizleme panelinde sıralayıp "
                     "Excel olarak indirebilirsiniz.")


def clear_excel() -> None:
    ss = st.session_state
    ss.excel_upload_id, ss.excel_tables, ss.excel_name = None, None, ""
    if ss.result and ss.result.get("kind") == "excel" and ss.result.get("source") == "excel":
        ss.result = None


def run_add_text(text: str, position: str, x: float | None, y: float | None, size: float,
                 color: str, bold: bool, pages: list[int] | None = None) -> None:
    def action() -> None:
        ss = st.session_state
        custom = position == CUSTOM_POSITION
        with st.spinner("Metin ekleniyor…"):
            data, report = add_text_to_pdf(
                ss.doc, text, pages=pages, position=POSITION_PRESETS[0] if custom else position,
                x=x if custom else None, y=y if custom else None,
                fontsize=size, color=color, bold=bold,
            )
        if not report.count:
            flash("warning", "Metin eklenecek sayfa bulunamadı.")
            return
        where = f"X {x:.0f} · Y {y:.0f}" if custom else position
        summary = f"Metin eklendi · {where} · {report.count} sayfa (sayfa {pages_text(report.pages)})"
        commit_edit(data, report.pages, "Yeni Metin Ekle", summary)
        flash("success", summary)
        flash_warnings(report.warnings)
    guarded(action)


def run_clean(include_gray: bool = True, include_empty: bool = False,
              pages: list[int] | None = None) -> None:
    def action() -> None:
        ss = st.session_state
        with st.spinner("Boyalar temizleniyor…"):
            data, report = remove_highlights_in_pdf(
                ss.doc, pages=pages, include_gray=include_gray, only_behind_text=not include_empty
            )
        flash_warnings(report.warnings)
        if not report.count:
            note = "Temizlenecek vurgu ya da renkli zemin dolgusu bulunamadı."
            if has_scans():
                note += (" Taranmış sayfalarda boyalar görselin parçasıdır; yalnızca sonradan eklenen "
                         "vurgu ve işaretler kaldırılabilir.")
            flash("info", note)
            return
        summary = (f"{report.annotations} vurgu/işaret ve {report.fills} zemin dolgusu kaldırıldı "
                   f"(sayfa {pages_text(report.pages)})")
        commit_edit(data, report.pages, "Boya Sil", summary)
        flash("success", summary)
    guarded(action)


def run_excel(pages: list[int] | None = None) -> None:
    def action() -> None:
        ss = st.session_state
        with st.spinner(busy("Kalemler okunuyor…")):
            frame = extract_line_items(ss.doc, pages=pages)
        unread = frame.attrs.get("unread_pages") or []
        if frame.empty:
            flash("warning", ocr_missing_note() if unread else
                  "Bu belgede tablo ya da kalem satırı bulunamadı.")
            return
        ocr_used = frame.attrs.get("ocr_pages") or []
        ss.result_seq += 1
        ss.result = {"kind": "excel", "frame": frame, "ocr_pages": ocr_used}
        extra = f" ({len(ocr_used)} sayfa çevrimdışı OCR ile)" if ocr_used else ""
        flash("success", f"{len(frame)} satır okundu{extra}. Tabloyu önizleme panelinde düzenleyip "
                         "Excel olarak indirebilirsiniz.")
        if unread:
            flash("warning", ocr_missing_note())
        elif ocr_used:
            low_resolution_note()
    guarded(action)


def run_compress(preset: str = DEFAULT_PRESET) -> None:
    def action() -> None:
        ss = st.session_state
        with st.spinner("Belge küçültülüyor…"):
            data, report = compress_pdf(ss.doc, preset)
        flash_warnings(report.warnings)
        if not report.changed:
            flash("info", f"Belge zaten yeterince küçük ({report.original_label}); bu ayarla daha fazla "
                          "küçültülemedi.")
            return
        total = len(page_sizes(ss.doc_key, ss.doc))
        metrics = {
            "before": report.original_label, "after": report.compressed_label, "saved": report.saved_label,
            "percent": f"%{report.reduction_percent:.1f}".replace(".", ","),
            "detail": (f"{preset} · {report.dpi} DPI · JPEG kalite {report.quality} · "
                       f"{report.images_recompressed}/{report.images_total} görsel yeniden sıkıştırıldı"),
        }
        commit_edit(data, list(range(1, total + 1)), "PDF Küçült", report.summary, metrics=metrics)
        flash("success", f"Belge küçültüldü: {report.summary}.")
    guarded(action)


# --------------------------------------------------------------------------- #
# Akıllı Türkçe komut çubuğu (yalnızca kural ve anahtar kelime tabanlı)
# --------------------------------------------------------------------------- #
_FOLD = str.maketrans("çğıöşü", "cgiosu")
_QUOTED_RE = re.compile(r'["“”«»]([^"“”«»]+)["“”«»]')
_ARROW_RE = re.compile(r"^(.+?)\s*(?:->|=>|→|⇒|>>)\s*(.+)$")
_DATE_TOKEN_RE = re.compile(r"(?<!\d)(?:\d{1,2}[./]\d{1,2}[./]\d{4}|\d{4}-\d{1,2}-\d{1,2})(?!\d)")
_NOUN = r"(?:tarihini|tarihlerini|metnini|metinini|yazisini|ifadesini|kelimesini|sozcugunu|degerini|notunu|damgasini)"
_TO_RE = re.compile(rf"^(.+?)\s+{_NOUN}\s+(.+?)\s+(?:yap|olarak degistir|ile degistir|olarak guncelle|olsun)\W*$")
_INSTEAD_RE = re.compile(r"^(.+?)\s+yerine\s+(.+?)\s+(?:yaz|yazilsin|koy|olsun|gelsin)\W*$")
_WITH_RE = re.compile(r"^(\S+)\s+(.+?)\s+ile\s+degistir\W*$")
_DELETE_RE = re.compile(rf"^(.+?)\s+(?:{_NOUN}\s+)?(?:sil|kaldir|temizle)\W*$")
_ADD_RE = re.compile(rf"^(.+?)\s+(?:{_NOUN}\s+)?ekle\b")
_LEADING_POSITION_RE = re.compile(
    r"^(?:(?:sag|sol)\s+(?:ust|alt)\w*(?:\s+kose\w*)?|(?:sayfa\w*\s+)?orta\w*)\s+"
)
_SUFFIX_RE = re.compile(r"['’](?:y?[iıuü]|n[iıuü])$")
_GENERIC_TARGETS = {
    "metni", "metin", "metini", "yazi", "yaziyi", "bunu", "sunu", "yeni metin", "not", "bir not",
    "yeni not", "damga", "kase", "yeni yazi", "yazi", "tarih", "tarihi", "bir metin",
}
_POSITION_WORDS = (
    (re.compile(r"sag\s+ust"), "Sağ Üst Köşe"),
    (re.compile(r"sol\s+ust"), "Sol Üst Köşe"),
    (re.compile(r"sag\s+alt"), "Sağ Alt Köşe"),
    (re.compile(r"sol\s+alt"), "Sol Alt Köşe"),
    (re.compile(r"\borta"), "Sayfa Ortası"),
)


def fold(text: str) -> str:
    """Karşılaştırma için metni Türkçe küçük harfe çevirip ASCII'ye indirger (uzunluk korunur)."""
    return tr_lower(text).translate(_FOLD)


def _clean_operand(text: str) -> str:
    text = text.strip().strip('"“”«»').strip()
    return _SUFFIX_RE.sub("", text).strip()


def _position_in(folded: str) -> str:
    for pattern, name in _POSITION_WORDS:
        if pattern.search(folded):
            return name
    return POSITION_PRESETS[0]


def parse_command(command: str) -> dict | None:
    """Türkçe doğal dil komutunu kural tabanlı olarak çözer; anlaşılamazsa ``None`` döndürür."""
    text = " ".join((command or "").split())
    if not text:
        return None
    folded = fold(text)

    def piece(match: re.Match, group: int) -> str:
        return _clean_operand(text[match.start(group):match.end(group)])

    # 1) Ok işaretiyle değiştirme: "01.01.2025 -> 25.12.2026"
    arrow = _ARROW_RE.match(text)
    if arrow:
        new = re.sub(r"\s+(?:yap|olsun|olarak değiştir)\W*$", "", arrow.group(2), flags=re.IGNORECASE)
        return {"action": "replace", "find": _clean_operand(arrow.group(1)), "new": _clean_operand(new)}

    # 2) Tırnak içindeki ifadeler
    quoted = [q.strip() for q in _QUOTED_RE.findall(text) if q.strip()]
    if len(quoted) >= 2 and re.search(r"degistir|\byap\b|\byaz\b|cevir|guncelle|olsun|yerine", folded):
        return {"action": "replace", "find": quoted[0], "new": quoted[1]}
    if len(quoted) == 1:
        if re.search(r"\b(?:sil|kaldir|temizle)\b", folded):
            return {"action": "delete", "find": quoted[0]}
        if re.search(r"\b(?:ekle|yaz|bas|damgala)\b|damga|kase", folded):
            return {"action": "add", "text": quoted[0], "position": _position_in(_QUOTED_RE.sub(" ", folded))}

    # 3) Küçültme / sıkıştırma
    if re.search(r"kucult|sikistir|compress|boyutu\w*\s+(?:dusur|azalt)", folded):
        if re.search(r"maksimum|en kucuk|en cok|en fazla|cok kucult|iyice", folded):
            preset = PRESET_MAX
        elif re.search(r"dusuk sikistir|yuksek kalite|kaliteli|hafif|az sikistir|biraz", folded):
            preset = PRESET_LOW
        else:
            preset = PRESET_MEDIUM
        return {"action": "compress", "preset": preset}

    # 4) Boya / vurgu temizleme
    if re.search(r"boya|vurgu|fosfor|highlight|isaretleme|renkli|dolgu|zemin reng", folded):
        return {"action": "clean"}

    # 4) "A tarihini B yap", "A yerine B yaz", "A'yı B ile değiştir"
    for pattern in (_TO_RE, _INSTEAD_RE, _WITH_RE):
        match = pattern.match(folded)
        if match:
            return {"action": "replace", "find": piece(match, 1), "new": piece(match, 2)}

    # 5) İki tarih + değiştirme fiili: "01.01.2025 olanları 25.12.2026 olarak güncelle"
    dates = _DATE_TOKEN_RE.findall(text)
    if len(dates) == 2 and re.search(r"\byap\b|degistir|guncelle|cevir|olsun", folded):
        return {"action": "replace", "find": dates[0], "new": dates[1]}

    # 6) Ayırma
    if re.search(r"\bayir|\bbol\b|\bbolu|parcala|split", folded):
        return {"action": "split", "merge": bool(re.search(r"birlestir|tek dosya", folded))}

    # 7) Excel
    if re.search(r"excel|xlsx|tablo|kalem|\bsatirlari\b", folded):
        return {"action": "excel"}

    # 8) Metin silme
    match = _DELETE_RE.match(folded)
    if match:
        target = piece(match, 1)
        if fold(target) in _GENERIC_TARGETS:
            return {"action": "open", "tab": TAB_EDIT, "mode": EDIT_DELETE}
        return {"action": "delete", "find": target}
    if re.search(r"\b(?:sil|kaldir)\b", folded):
        return {"action": "open", "tab": TAB_EDIT, "mode": EDIT_DELETE}

    # 9) Metin ekleme
    match = _ADD_RE.match(folded)
    if match:
        start, end = match.start(1), match.end(1)
        lead = _LEADING_POSITION_RE.match(folded[start:end])
        if lead:
            start += lead.end()
        target = _clean_operand(text[start:end])
        if target and fold(target) not in _GENERIC_TARGETS:
            return {"action": "add", "text": target, "position": _position_in(folded)}
        return {"action": "open", "tab": TAB_ADD, "position": _position_in(folded)}
    if re.search(r"\bekle\b|damga|kase", folded):
        return {"action": "open", "tab": TAB_ADD, "position": _position_in(folded)}

    # 10) Yalnızca "değiştir" denmişse ilgili sekmeyi aç
    if re.search(r"degistir|guncelle|duzelt", folded):
        return {"action": "open", "tab": TAB_EDIT, "mode": EDIT_REPLACE}
    return None


def handle_command(command: str) -> None:
    """Komutu çözer, ilgili sekmeyi seçer, alanları doldurur ve iş akışını tetikler."""
    ss = st.session_state
    parsed = parse_command(command)
    if parsed is None:
        if command.strip():
            flash("warning", f"Komut anlaşılamadı: “{command.strip()}”. Örnekler: {COMMAND_EXAMPLES}")
        else:
            flash("info", f"Bir komut yazın. Örnekler: {COMMAND_EXAMPLES}")
        return

    action = parsed["action"]
    if action == "split":
        ss.tool_tab, ss.split_merge = TAB_SPLIT, parsed["merge"]
        run_split(parsed["merge"])
    elif action == "excel":
        ss.tool_tab = TAB_EXCEL
        run_excel()
    elif action == "clean":
        ss.tool_tab = TAB_CLEAN
        run_clean(ss.clean_gray, ss.clean_empty)
    elif action == "compress":
        ss.tool_tab, ss.compress_preset = TAB_COMPRESS, parsed["preset"]
        run_compress(parsed["preset"])
    elif action == "replace":
        ss.tool_tab, ss.edit_mode = TAB_EDIT, EDIT_REPLACE
        ss.edit_find, ss.edit_new = parsed["find"], parsed["new"]
        run_edit(parsed["find"], parsed["new"], MODE_REPLACE)
    elif action == "delete":
        ss.tool_tab, ss.edit_mode, ss.edit_find = TAB_EDIT, EDIT_DELETE, parsed["find"]
        run_edit(parsed["find"], "", MODE_DELETE)
    elif action == "add":
        ss.tool_tab, ss.add_text, ss.add_position = TAB_ADD, parsed["text"], parsed["position"]
        run_add_text(parsed["text"], parsed["position"], None, None, ss.add_size, ss.add_color, ss.add_bold)
    elif action == "open":
        ss.tool_tab = parsed["tab"]
        if "mode" in parsed:
            ss.edit_mode = parsed["mode"]
        if "position" in parsed:
            ss.add_position = parsed["position"]
        hints = {
            TAB_EDIT: "“Değiştir / Sil” sekmesi açıldı. Aranacak metni yazıp **Uygula**'ya basın.",
            TAB_ADD: "“Ekle” sekmesi açıldı. Eklenecek metni yazıp **Metni Ekle**'ye basın.",
        }
        flash("info", hints.get(parsed["tab"], "İlgili sekme açıldı."))


# --------------------------------------------------------------------------- #
# Arayüz parçaları
# --------------------------------------------------------------------------- #
def header_bar() -> None:
    """Üst başlık çubuğu: ürün adı, rozetler ve Koyu Mod / Açık Mod düğmesi."""
    with st.container(key="fxheader"):
        col_brand, col_theme = st.columns([6.2, 1], vertical_alignment="center")
        col_brand.markdown(HEADER, unsafe_allow_html=True)
        col_theme.button(THEME_BUTTON[current_theme()], key="theme_toggle", on_click=toggle_theme,
                         width="stretch", help="Koyu ve açık görünüm arasında geçiş yapar.")


def upload_card() -> None:
    with st.container(border=True, key="fxcard_upload"):
        st.markdown('<p class="fx-title">📁 Belge</p>', unsafe_allow_html=True)
        uploaded = st.file_uploader(
            "PDF ya da taranmış görsel yükleyin", type=UPLOAD_TYPES, accept_multiple_files=False,
            help="PDF, PNG ya da JPG yükleyebilirsiniz. Görseller tek sayfalık PDF'e dönüştürülür; "
                 "dosya bilgisayarınızdan dışarı çıkmaz.",
        )
        ss = st.session_state
        if uploaded is not None:
            upload_id = f"{uploaded.name}:{uploaded.size}:{getattr(uploaded, 'file_id', '')}"
            if upload_id != ss.upload_id:
                with st.spinner("Belge açılıyor…"):
                    load_document(uploaded.getvalue(), uploaded.name, upload_id)
        elif ss.upload_id is not None:
            clear_document()

        if ss.doc is None:
            return
        total = len(page_sizes(ss.doc_key, ss.doc))
        kind = "görselden PDF" if ss.doc_from_image else "PDF"
        st.caption(f"**{ss.doc_name}** · {kind} · {total} sayfa · {format_size(len(ss.doc))}")
        scans = scanned_pages(ss.doc_key, ss.doc)
        if not scans:
            return
        status = ocr_status()
        if status.available:
            scope = "Tüm sayfalar" if len(scans) == total else f"{len(scans)} sayfa"
            st.markdown(
                f'<div class="fx-ocr"><div>{OCR_BADGE}<small>{scope} resim tabanlı; metinler bilgisayarınızdaki '
                f"Tesseract ile okunur ({' + '.join(status.languages)}).</small></div></div>",
                unsafe_allow_html=True,
            )
            if status.message:
                st.caption(f"ℹ️ {status.message}")
        else:
            st.warning("🔍 Taranmış belge algılandı ancak çevrimdışı OCR kullanılamıyor. "
                       f"{status.message} Kurulumdan sonra uygulamayı yeniden başlatın.", icon="⚠️")


def command_bar() -> tuple[bool, str]:
    with st.container(border=True, key="fxcard_command"):
        st.markdown('<p class="fx-title">⚡ Akıllı Komut Çubuğu</p>', unsafe_allow_html=True)
        with st.form("cmd_form", border=False):
            command = st.text_input(
                "Akıllı komut çubuğu", key="cmd_text", label_visibility="collapsed",
                placeholder="Örn: 07.07.2026 tarihini 15.09.2026 yap",
            )
            submitted = st.form_submit_button("⚡ Komutu Uygula", type="primary", width="stretch")
        with st.expander("Örnek komutlar"):
            st.markdown(COMMAND_EXAMPLES)
    return submitted, command


def area_tools(ready: bool, scans: bool) -> None:
    """“Fareyle Alan Seç” denetimleri: seçili alanı sil ya da alana metin yaz."""
    ss = st.session_state
    st.markdown('<p class="fx-sub">Sağdaki önizlemede <b>fareyle sürükleyerek</b> bir ya da birkaç kutu çizin; '
                'kutunun içini silin ya da yerine kendi metninizi yazın. Normal ve taranmış sayfalarda '
                'çalışır.</p>', unsafe_allow_html=True)
    rects = area_rects() if ready else []
    if rects:
        x0, y0, x1, y1 = rects[-1]
        count = f"{len(rects)} alan seçili" if len(rects) > 1 else "1 alan seçili"
        st.markdown(f'<div class="fx-select">✅ {count} · Sayfa {ss.page_sel}'
                    f'<small>X {x0:.0f}–{x1:.0f} · Y {y0:.0f}–{y1:.0f} pt</small></div>', unsafe_allow_html=True)
    else:
        st.markdown('<div class="fx-select none">🖱️ Henüz alan seçilmedi — önizlemede bir kutu çizin.</div>',
                    unsafe_allow_html=True)

    st.checkbox("Tablo çizgilerini koru", key="area_keep_lines",
                help="Açıkken kutunun içinden geçen tablo ve kenarlık çizgileri silinmez; yalnızca yazı, "
                     "damga ve lekeler temizlenir.")
    if st.button("🧽 Seçili Alanı Sil", type="primary", width="stretch", disabled=not ready,
                 key="btn_area_erase"):
        run_area(rects)

    st.text_area("Alana yazılacak metin", key="area_text", height=68, placeholder="örn. 15.09.2026")
    col_size, col_color = st.columns(2)
    col_size.selectbox("Yazı boyutu", AREA_SIZES, key="area_size",
                       format_func=lambda value: "Otomatik (belgeye uydur)" if value == AUTO else f"{value} pt")
    col_color.selectbox("Yazı rengi", AREA_COLORS, key="area_color")
    st.checkbox("Kalın yazı", key="area_bold")
    if st.button("✍️ Seçili Alana Metin Yaz", type="primary", width="stretch", disabled=not ready,
                 key="btn_area_write"):
        if ss.area_text.strip():
            run_area(rects, ss.area_text)
        else:
            flash("warning", "Lütfen seçili alana yazılacak metni girin.")
    st.caption("Alandaki eski içerik silinir ve metin aynı yere yazılır. “Otomatik” seçiliyken yazı boyutu ve "
               "rengi alandaki (alan boşsa en yakın) yazıya uydurulur."
               + (" Taranmış sayfalarda yazı, çevresindeki kâğıt rengiyle doldurularak silinir." if scans else ""))

    with st.expander("⌨️ Alanı koordinatla belirle"):
        if st_canvas is None:
            st.caption("Çizim bileşeni yüklenemedi; alanı aşağıdaki koordinatlarla belirleyin.")
        else:
            st.toggle("Fare yerine koordinat kullan", key="area_manual",
                      help="Açıkken önizlemede çizim yapılmaz; aşağıdaki kutu kullanılır ve sayfada gösterilir.")
        col_x0, col_y0 = st.columns(2)
        col_x0.number_input("Sol (X, pt)", min_value=0.0, step=5.0, key="area_x0")
        col_y0.number_input("Üst (Y, pt)", min_value=0.0, step=5.0, key="area_y0")
        col_x1, col_y1 = st.columns(2)
        col_x1.number_input("Sağ (X, pt)", min_value=0.0, step=5.0, key="area_x1")
        col_y1.number_input("Alt (Y, pt)", min_value=0.0, step=5.0, key="area_y1")
        st.caption("Koordinatlar sayfanın sol üst köşesinden punto (pt) cinsindendir; önizlemedeki "
                   "**Koordinat kılavuzu** ile okuyabilirsiniz.")


def word_tools(ready: bool, scans: bool) -> None:
    """“Sayfadan Kelime Seç” denetimleri: tespit edilen kelimeyi listeden seçip sil / değiştir."""
    ss = st.session_state
    st.markdown('<p class="fx-sub">Geçerli sayfada tespit edilen kelimelerden birini listeden seçin '
                '(yazarak arayabilirsiniz); elle yazmadan tek tıkla silin ya da değiştirin. Yalnızca '
                'seçtiğiniz geçiş etkilenir.</p>', unsafe_allow_html=True)
    if ready and active_tab() != TAB_EDIT:
        return  # sekme açık değilken sayfayı (özellikle OCR ile) boşuna okuma
    words: list[dict] = []
    if ready:
        try:
            with st.spinner(busy("Sayfadaki kelimeler okunuyor…")):
                words = page_words(ss.doc_key, ss.page_sel - 1, ss.doc)
        except Exception as exc:  # noqa: BLE001
            st.warning(f"Kelimeler okunamadı: {exc}", icon="⚠️")
    labels = word_labels(words)
    choice = st.selectbox(
        f"Sayfa {ss.page_sel} · tespit edilen kelimeler ({len(words)})", list(range(len(words))),
        index=None, format_func=lambda number: labels[number], key=word_key() if ready else "word_pick_none",
        placeholder="Kelime seçin ya da yazarak arayın…", disabled=not words,
    )
    word = words[choice] if choice is not None and choice < len(words) else None
    if word is not None:
        x0, y0, x1, y1 = word["rect"]
        source = "OCR ile okundu" if word["ocr"] else "belge metni"
        st.markdown(f'<div class="fx-select">✅ “{word["text"]}” · satır {word["line"]}'
                    f'<small>{source} · önizlemede işaretlendi</small></div>', unsafe_allow_html=True)
    elif ready and not words:
        st.caption(ocr_missing_note() if scans and not ocr_status().available
                   else "Bu sayfada kelime bulunamadı.")
    st.text_input("Yeni metin (değiştirmek için)", key="word_new", placeholder="örn. 15.09.2026")
    col_delete, col_replace = st.columns(2)
    if col_delete.button("🗑️ Kelimeyi Sil", width="stretch", disabled=word is None, key="btn_word_delete"):
        run_word(word, "", MODE_DELETE)
    if col_replace.button("✏️ Kelimeyi Değiştir", type="primary", width="stretch", disabled=word is None,
                          key="btn_word_replace"):
        if ss.word_new.strip():
            run_word(word, ss.word_new, MODE_REPLACE)
        else:
            flash("warning", "Lütfen seçili kelimenin yerine yazılacak metni girin.")
    if scans:
        st.caption("🔍 Taranmış sayfalarda kelimeler çevrimdışı OCR ile okunur; OCR bazı harfleri "
                   "karıştırabilir.")


def tools_card(total: int) -> None:
    ss = st.session_state
    ready = ss.doc is not None
    scans = has_scans()
    with st.container(border=True, key="fxcard_tools"):
        st.markdown('<p class="fx-title">🧰 Araçlar</p>', unsafe_allow_html=True)
        if not ready:
            st.caption("Araçları kullanmak için önce bir PDF ya da görsel yükleyin.")
        tab_split, tab_edit, tab_add, tab_clean, tab_excel, tab_compress = st.tabs(
            TABS, key="tool_tab", on_change="rerun"
        )

        # -- 1) Firma ve tarihe göre ayır --------------------------------------
        with tab_split:
            st.markdown('<p class="fx-sub">Her sayfadaki alıcı firmayı (“SAYIN”, “ALICI”, “MÜŞTERİ” bloğu) '
                        've belge tarihini bulur; sayfaları <b>FirmaAdi_GG-AA-YYYY.pdf</b> biçiminde '
                        'adlandırıp tek ZIP dosyasında toplar.</p>', unsafe_allow_html=True)
            st.checkbox("Aynı firma ve tarihe ait ardışık sayfaları tek dosyada birleştir",
                        key="split_merge", help="Çok sayfalı sipariş ve faturaların bölünmemesi için işaretleyin.")
            if st.button("✂️ Firma ve Tarihe Göre Ayır", type="primary", width="stretch",
                         disabled=not ready, key="btn_split"):
                run_split(ss.split_merge)

        # -- 2) Metin / tarih değiştir, metin sil ------------------------------
        with tab_edit:
            mode = st.radio("İşlem", EDIT_MODES, horizontal=True, key="edit_mode")
            if mode == EDIT_AREA:
                area_tools(ready, scans)
            elif mode == EDIT_WORD:
                word_tools(ready, scans)
            else:
                st.text_input("Aranacak metin / tarih", key="edit_find", placeholder="örn. 07.07.2026")
                if mode == EDIT_REPLACE:
                    st.text_input("Yeni metin / tarih", key="edit_new", placeholder="örn. 15.09.2026")
                    st.caption("Eski metin belgeden kaldırılır; yenisi aynı konuma, aynı boy ve renkle yazılır.")
                else:
                    st.caption("Metin belgeden tamamen kaldırılır ve yeri zemin rengiyle kapatılır.")
                if scans:
                    st.caption("🔍 Taranmış sayfalarda metin OCR ile bulunur; yazı kâğıt rengiyle silinir.")
                resolve = page_scope("edit", total)
                if st.button("✏️ Uygula", type="primary", width="stretch", disabled=not ready, key="btn_edit"):
                    try:
                        pages = resolve()
                    except PdfError as exc:
                        flash("error", str(exc))
                    else:
                        run_edit(ss.edit_find, ss.edit_new if mode == EDIT_REPLACE else "",
                                 MODE_REPLACE if mode == EDIT_REPLACE else MODE_DELETE, pages)

        # -- 3) Yeni metin / damga ekle ----------------------------------------
        with tab_add:
            st.text_area("Eklenecek metin", key="add_text", height=80,
                         placeholder="örn. ONAYLANDI — 15.09.2026")
            position = st.selectbox("Konum", POSITIONS, key="add_position")
            if position == CUSTOM_POSITION:
                col_x, col_y = st.columns(2)
                col_x.number_input("X (pt, soldan)", min_value=0.0, step=5.0, key="add_x")
                col_y.number_input("Y (pt, üstten)", min_value=0.0, step=5.0, key="add_y")
                st.caption("Metnin sol üst köşesi bu noktaya yerleşir. Önizlemedeki **Koordinat kılavuzu** "
                           "açıkken kırmızı artı işareti seçtiğiniz noktayı gösterir.")
            col_size, col_color = st.columns(2)
            col_size.number_input("Yazı boyutu", min_value=6, max_value=96, step=1, key="add_size")
            col_color.selectbox("Yazı rengi", list(TEXT_COLORS), key="add_color")
            st.checkbox("Kalın yazı", key="add_bold")
            resolve_add = page_scope("add", total)
            if st.button("➕ Metni Ekle", type="primary", width="stretch", disabled=not ready, key="btn_add"):
                try:
                    pages = resolve_add()
                except PdfError as exc:
                    flash("error", str(exc))
                else:
                    run_add_text(ss.add_text, position, ss.add_x, ss.add_y, ss.add_size,
                                 ss.add_color, ss.add_bold, pages)

        # -- 4) Boya sil ----------------------------------------------------------
        with tab_clean:
            st.markdown('<p class="fx-sub">Fosforlu kalem vurgularını, altı/üstü çizili işaretleri, '
                        'kutu ve serbest çizimleri ve metin arkasındaki renkli zemin dolgularını kaldırır. '
                        'Metin, tablo çizgileri ve kenarlıklar korunur.</p>', unsafe_allow_html=True)
            st.checkbox("Gri tonlu zemin dolgularını da kaldır", key="clean_gray")
            st.checkbox("Metin içermeyen boş renkli alanları da temizle", key="clean_empty",
                        help="Kapalıyken yalnızca arkasında yazı olan dolgular kaldırılır; "
                             "logo ve grafik gibi öğeler korunur.")
            resolve_clean = page_scope("clean", total)
            if st.button("🧹 Boyaları Sil", type="primary", width="stretch", disabled=not ready,
                         key="btn_clean"):
                try:
                    pages = resolve_clean()
                except PdfError as exc:
                    flash("error", str(exc))
                else:
                    run_clean(ss.clean_gray, ss.clean_empty, pages)

        # -- 5) Kalemleri oku ve Excel'e aktar ----------------------------------
        with tab_excel:
            st.markdown('<p class="fx-sub">Tabloları ve kalem satırlarını (sipariş no, ürün, miktar, fiyat, '
                        'vade, termin, toplamlar) okur. Her satıra kaynak sayfa, firma ve tarih eklenir; '
                        'tabloyu indirmeden önce düzenleyebilirsiniz.</p>', unsafe_allow_html=True)
            if scans:
                st.caption("🔍 Taranmış sayfalarda satır ve sütunlar OCR kelime konumlarından kurulur.")
            resolve_excel = page_scope("excel", total)
            if st.button("📊 Kalemleri Oku", type="primary", width="stretch", disabled=not ready,
                         key="btn_excel"):
                try:
                    pages = resolve_excel()
                except PdfError as exc:
                    flash("error", str(exc))
                else:
                    run_excel(pages)

            st.divider()
            st.markdown('<p class="fx-sub"><b>Hazır Excel dosyası</b> — Elinizdeki bir .xlsx / .xls dosyasını '
                        'yükleyin; Türkçe alfabe ve gerçek tarih sırasıyla sıralayıp, isterseniz her firmayı '
                        'ayrı sayfaya ayırarak yeniden indirin. PDF yüklemeniz gerekmez.</p>',
                        unsafe_allow_html=True)
            sheet_file = st.file_uploader(
                "Excel dosyası yükleyin (.xlsx / .xls)", type=EXCEL_TYPES, accept_multiple_files=False,
                key="excel_upload", label_visibility="collapsed",
                help="Dosya yalnızca bilgisayarınızda okunur; dışarı gönderilmez.",
            )
            if sheet_file is not None:
                sheet_id = f"{sheet_file.name}:{sheet_file.size}:{getattr(sheet_file, 'file_id', '')}"
                if sheet_id != ss.excel_upload_id:
                    with st.spinner("Excel dosyası okunuyor…"):
                        load_excel(sheet_file.getvalue(), sheet_file.name, sheet_id)
                tables = ss.excel_tables or {}
                if len(tables) > 1:
                    st.selectbox("Çalışma sayfası", list(tables), key="excel_sheet", on_change=open_excel_table,
                                 format_func=lambda name: f"{name} · {len(tables[name])} satır")
                shown = ss.result or {}
                if tables and not (shown.get("kind") == "excel" and shown.get("source") == "excel"):
                    st.button("📂 Excel Tablosunu Aç", on_click=open_excel_table, width="stretch",
                              key="btn_excel_open", help="Yüklenen Excel dosyasını önizleme panelinde yeniden açar.")
            elif ss.excel_upload_id is not None:
                clear_excel()

        # -- 6) PDF küçült --------------------------------------------------------
        with tab_compress:
            st.markdown('<p class="fx-sub">Taranmış ve normal PDF\'lerin boyutunu çevrimdışı küçültür: '
                        'görseller seçilen çözünürlüğe indirilir, gereksiz veriler atılır.</p>',
                        unsafe_allow_html=True)
            preset = st.radio(
                "Sıkıştırma düzeyi", PRESET_NAMES, key="compress_preset",
                captions=[f"{dpi} DPI · JPEG kalite {quality}" for dpi, quality in COMPRESSION_PRESETS.values()],
            )
            if ready:
                st.caption(f"Geçerli boyut: **{format_size(len(ss.doc))}**")
            if scans:
                st.caption("💡 Küçültmeyi en son adımda yapın: düşük çözünürlük, sonraki OCR okumalarının "
                           "doğruluğunu azaltır.")
            if st.button("📦 PDF'i Küçült", type="primary", width="stretch", disabled=not ready,
                         key="btn_compress"):
                run_compress(preset)


def status_card() -> None:
    ss = st.session_state
    if ss.doc is None or not ss.history:
        return
    stem = Path(ss.doc_name).stem or "belge"
    with st.container(border=True, key="fxcard_status"):
        st.markdown('<p class="fx-title">💾 Düzenlenmiş Belge</p>', unsafe_allow_html=True)
        st.caption(f"{len(ss.history)} işlem uygulandı · {format_size(len(ss.doc))}. "
                   "Yeni işlemler düzenlenmiş belgenin üzerine yapılır.")
        st.download_button("⬇️ Düzenlenmiş PDF'i İndir", data=ss.doc, file_name=f"{stem}_duzenlendi.pdf",
                           mime="application/pdf", type="primary", width="stretch", key="dl_doc")
        col_undo, col_reset = st.columns(2)
        col_undo.button("↩️ Geri Al", on_click=undo_last, width="stretch", key="btn_undo",
                        help="Son işlemi geri alır.")
        col_reset.button("🔄 Orijinale Dön", on_click=reset_to_original, width="stretch", key="btn_reset",
                         help="Tüm işlemleri geri alıp yüklediğiniz belgeye döner.")


def split_result(result: dict) -> None:
    ss = st.session_state
    files = result["files"]
    stem = Path(ss.doc_name).stem or "belge"
    head, close = st.columns([5, 1], vertical_alignment="center")
    head.markdown(f"**✂️ Ayırma sonucu — {len(files)} dosya oluşturuldu**")
    close.button("Kapat ✕", on_click=close_result, width="stretch", key="close_split")
    rows = [
        {
            "Dosya Adı": item.filename,
            "Firma": item.company,
            "Tarih": item.date,
            "Sayfa": pages_text(item.pages) if len(item.pages) <= 2 else f"{item.pages[0]}-{item.pages[-1]}",
            "Okuma": "OCR" if item.ocr else "Metin",
            "Boyut": format_size(item.size),
        }
        for item in files
    ]
    st.dataframe(rows, width="stretch", hide_index=True, height=min(38 * (len(rows) + 1) + 4, 330))
    if result.get("ocr_pages"):
        st.caption("🔍 Firma ve tarih bilgileri taranmış sayfalardan çevrimdışı OCR ile okundu; "
                   "dosya adlarını indirmeden önce gözden geçirin.")
    st.download_button(f"⬇️ Tümünü ZIP Olarak İndir ({len(files)} PDF)", data=result["zip"],
                       file_name=f"{stem}_ayrilmis.zip", mime="application/zip", type="primary",
                       key=f"dl_zip_{ss.result_seq}")
    st.divider()


def sort_summary(frame, choices: list[str]) -> str:
    """Uygulanan sıralamayı sade Türkçeyle özetler."""
    parts = []
    for choice in choices:
        resolved = resolve_sort_choice(frame, choice)
        if resolved and all(resolved[0] != part[0] for part in parts):
            parts.append((resolved[0], "artan" if resolved[1] else "azalan"))
    return " → ".join(f"{column} ({direction})" for column, direction in parts)


def excel_result(result: dict) -> None:
    """Okunan / yüklenen tabloyu sıralama denetimleri, canlı önizleme ve Excel indirme ile gösterir."""
    ss = st.session_state
    seq = ss.result_seq
    frame = result["frame"]
    from_excel = result.get("source") == "excel"
    stem = result.get("name") or Path(ss.doc_name).stem or "belge"
    title = f"📊 Excel tablosu — {result.get('sheet', '')}" if from_excel else "📊 Okunan kalemler"
    head, close = st.columns([5, 1], vertical_alignment="center")
    head.markdown(f"**{title} · {len(frame)} satır** · hücrelere çift tıklayarak düzenleyebilir, satır ekleyip "
                  "silebilirsiniz.")
    close.button("Kapat ✕", on_click=close_result, width="stretch", key="close_excel")
    if result.get("ocr_pages"):
        st.caption(f"🔍 Sayfa {pages_text(result['ocr_pages'])} çevrimdışı OCR ile okundu. OCR harf ve "
                   "rakamları karıştırabilir; indirmeden önce değerleri gözden geçirin.")

    # Sıralama ölçütleri (Türk alfabesi + gerçek tarih sırası)
    choices = sort_choices(frame)
    col_first, col_second = st.columns(2)
    first = col_first.selectbox(
        "Sıralama Kriteri 1 (Birincil)", [SORT_NONE, *choices], key=f"excel_sort1_{seq}",
        help="Hazır ölçütlerden birini ya da tablodaki herhangi bir sütunu seçin. Ç, Ğ, İ, Ö, Ş, Ü harfleri "
             "Türk alfabesine göre; GG.AA.YYYY ve GG/AA/YYYY tarihleri gerçek tarih olarak sıralanır.")
    second = col_second.selectbox(
        "Sıralama Kriteri 2 (İkincil - Opsiyonel)", [SORT_SECOND_NONE, *choices], key=f"excel_sort2_{seq}",
        help="Birincil ölçütte eşit olan satırlar bu ölçüte göre sıralanır (ör. önce firma, sonra tarih).")
    picked = [choice for choice in (first, second) if choice not in (SORT_NONE, SORT_SECOND_NONE)]
    for choice in picked:
        if choice in SORT_PRESETS and resolve_sort_choice(frame, choice) is None:
            st.caption(f"⚠️ “{choice}” için uygun bir sütun bulunamadı; listeden sütun adını seçerek sıralayın.")
    summary = sort_summary(frame, picked)
    if summary:
        st.caption(f"↕️ Sıralama: {summary} · boş hücreler sonda kalır")

    split = st.checkbox("Her firmayı Excel içinde ayrı sayfaya (Sheet) da ayır", key=f"excel_split_{seq}",
                        help=f"İndirilen dosyada sıralı ana sayfa ({MASTER_SHEET}) ile birlikte her firma için "
                             "ayrı bir sayfa bulunur.")
    company = None
    if split:
        columns = [str(column) for column in frame.columns]
        detected = find_company_column(frame)
        company = st.selectbox("Firma sütunu", columns, index=columns.index(detected) if detected in columns else 0,
                               key=f"excel_company_{seq}",
                               help="Sayfalara ayırmada kullanılacak sütun. Otomatik bulunur; gerekirse değiştirin.")
        if detected is None:
            st.caption("ℹ️ Firma sütunu otomatik bulunamadı; doğru sütunu yukarıdan seçin.")

    # Sıralama değiştiğinde o ana kadarki düzenlemeler korunur: son düzenlenen tablo yeniden sıralanır
    signature = (first, second)
    if result.get("sort_sig") != signature:
        result["view"] = sort_dataframe(result.get("edited", frame), picked)
        result["sort_sig"] = signature
        result["rev"] = result.get("rev", 0) + 1
    edited = st.data_editor(result["view"], num_rows="dynamic", width="stretch", hide_index=True,
                            height=360, key=f"excel_editor_{seq}_{result['rev']}")
    result["edited"] = edited

    try:
        workbook = dataframe_to_excel_bytes(edited, sheet_name=MASTER_SHEET, company_column=company)
    except Exception as exc:  # noqa: BLE001
        st.error(f"Excel dosyası hazırlanamadı: {exc}", icon="⛔")
    else:
        suffix = "sirali" if (from_excel or summary) else "kalemler"
        col_download, col_note = st.columns([2, 3], vertical_alignment="center")
        col_download.download_button(
            "⬇️ Excel Olarak İndir (.xlsx)", data=workbook, file_name=f"{stem}_{suffix}.xlsx",
            mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            type="primary", key=f"dl_xlsx_{seq}",
        )
        if company:
            firms = len({" ".join(str(value).split()) for value in edited[company]})
            col_note.caption(f"Dosya: **{MASTER_SHEET}** (sıralı ana sayfa) + {firms} firma sayfası")
        else:
            col_note.caption(f"Dosya: **{MASTER_SHEET}** sayfası · {len(edited)} satır")
    st.divider()


def compress_metrics(result: dict) -> None:
    """Küçültme sonucunu önceki/yeni boyut ve kazanç olarak gösterir."""
    ss = st.session_state
    metrics = result["metrics"]
    stem = Path(ss.doc_name).stem or "belge"
    col_before, col_after, col_saved = st.columns(3)
    col_before.metric("Önceki Boyut", metrics["before"])
    col_after.metric("Yeni Boyut", metrics["after"], delta=f"-{metrics['percent']}", delta_color="inverse")
    col_saved.metric("Kazanç", metrics["saved"], delta=f"{metrics['percent']} daha küçük")
    st.caption(metrics["detail"])
    st.download_button("⬇️ Küçültülmüş PDF'i İndir", data=ss.doc, file_name=f"{stem}_kucuk.pdf",
                       mime="application/pdf", type="primary", key=f"dl_small_{ss.result_seq}")


def area_canvas(index: int, grid: bool, page_size: tuple[float, float]) -> None:
    """Sayfa önizlemesinin üzerinde fareyle kutu çizilen etkileşimli alan."""
    ss = st.session_state
    col_hint, col_width = st.columns([3, 2], vertical_alignment="center")
    col_hint.markdown(
        '<div class="fx-hint">🖱️ <b>Fareyle alan seçin:</b> sayfanın üzerinde sürükleyerek kutu çizin (birden çok '
        'kutu çizebilirsiniz). Ardından soldaki <b>Seçili Alanı Sil</b> ya da <b>Seçili Alana Metin Yaz</b> '
        'düğmesine basın. Kutuları geri almak için imleci sayfanın üstüne getirince beliren araç çubuğunu '
        'kullanın.</div>', unsafe_allow_html=True)
    col_width.select_slider("Önizleme genişliği", AREA_WIDTHS, key="area_width",
                            format_func=lambda value: f"{value} px",
                            help="Çizim alanının ekrandaki genişliği. Küçük yazıları seçerken büyütün.")
    canvas_w, canvas_h = canvas_size(*page_size)
    key = canvas_key()
    with st.container(key="fxcanvas"):
        drawn = st_canvas(
            fill_color="rgba(99, 102, 241, 0.18)", stroke_width=2, stroke_color="#6366F1",
            background_image=canvas_background(ss.doc_key, index, grid, ss.doc), update_streamlit=True,
            height=canvas_h, width=canvas_w, drawing_mode="rect", key=key,
        )
    ss.area_cache = (key, canvas_objects_to_rects(drawn.json_data, (canvas_w, canvas_h), page_size))


def preview_panel() -> None:
    ss = st.session_state
    with st.container(border=True, key="fxcard_preview"):
        st.markdown('<p class="fx-title">🖥️ Canlı PDF &amp; Sonuç Önizleme Paneli</p>', unsafe_allow_html=True)
        result = ss.result
        if result and result["kind"] == "excel":
            excel_result(result)  # yüklenen Excel dosyaları PDF olmadan da gösterilir
        if ss.doc is None:
            if result and result["kind"] == "excel":
                st.caption("📄 PDF önizlemesi için sol taraftan bir PDF ya da taranmış görsel yükleyin.")
                return
            st.markdown(
                '<div class="fx-empty"><div class="icon">📄</div><h3>Henüz bir belge yüklenmedi</h3>'
                "<p>Sol taraftan bir PDF ya da taranmış görsel (PNG / JPG) yükleyin. Sayfalar burada net bir "
                "önizlemeyle görünür; çalıştırdığınız her işlemin sonucu da bu panelde canlı olarak "
                "gösterilir. Hazır bir Excel dosyasını sıralamak için <b>📊 Excel</b> sekmesini kullanın.</p></div>",
                unsafe_allow_html=True,
            )
            return

        sizes = page_sizes(ss.doc_key, ss.doc)
        total = len(sizes)
        if result and result["kind"] == "split":
            split_result(result)

        # Sayfa gezinme denetimleri
        col_prev, col_sel, col_next, col_grid = st.columns([1.15, 1.3, 1.15, 1.5], vertical_alignment="center")
        col_prev.button("◀ Önceki Sayfa", on_click=step_page, args=(-1, total), width="stretch",
                        disabled=ss.page_sel <= 1, key="btn_prev")
        col_sel.selectbox("Sayfa", list(range(1, total + 1)), key="page_sel",
                          format_func=lambda n: f"Sayfa {n} / {total}", label_visibility="collapsed")
        col_next.button("Sonraki Sayfa ▶", on_click=step_page, args=(1, total), width="stretch",
                        disabled=ss.page_sel >= total, key="btn_next")
        col_grid.toggle("Koordinat kılavuzu", key="show_grid",
                        help="Sayfanın üzerine punto (pt) cinsinden X/Y ızgarası çizer. "
                             "Yeni metin eklerken konumu kolayca belirlemenizi sağlar.")

        index = ss.page_sel - 1
        grid = bool(ss.show_grid)
        marker = None
        if grid and ss.get("add_position") == CUSTOM_POSITION:
            marker = (float(ss.add_x), float(ss.add_y))

        # “Değiştir / Sil” sekmesindeki seçim türüne göre önizleme: çizim alanı ya da işaretli kutular
        view = edit_view()
        drawing = view == EDIT_AREA and not manual_area()
        boxes: tuple = ()
        if view == EDIT_AREA and manual_area():
            boxes = tuple(area_rects())
        elif view == EDIT_WORD:
            word = selected_word()
            boxes = (word["rect"],) if word else ()

        if result and result["kind"] == "compare":
            head, close = st.columns([5, 1], vertical_alignment="center")
            head.markdown(f"**{result['title']}** — {result['summary']}")
            close.button("Kapat ✕", on_click=close_result, width="stretch", key="close_compare")
            changed = result["pages"]
            if result.get("metrics"):
                compress_metrics(result)
            elif len(changed) > 1:
                st.caption("Değişen sayfalara git:")
                shown = changed[:12]
                columns = st.columns([1] * len(shown) + [max(1, 14 - len(shown))])
                for column, number in zip(columns, shown):
                    column.button(str(number), on_click=go_to_page, args=(number,), width="stretch",
                                  key=f"jump_{number}", type="primary" if number == ss.page_sel else "secondary")
            if ss.page_sel not in changed:
                st.caption("ℹ️ Bu sayfada değişiklik yapılmadı.")
            if drawing:  # çizim alanı tam genişlikte kalır; önceki hâl isteğe bağlı açılır
                area_canvas(index, grid, sizes[index])
                with st.expander("Önceki hâlini göster (Önce)"):
                    st.image(render_page(result["before_key"], index, grid, None, result["before"]),
                             width="stretch")
            else:
                col_before, col_after = st.columns(2)
                with col_before:
                    st.markdown('<span class="fx-label fx-before">Önce</span>', unsafe_allow_html=True)
                    st.image(render_page(result["before_key"], index, grid, None, result["before"]),
                             width="stretch")
                with col_after:
                    st.markdown('<span class="fx-label fx-after">Sonra</span>', unsafe_allow_html=True)
                    st.image(render_page(ss.doc_key, index, grid, marker, ss.doc, boxes), width="stretch")
        elif drawing:
            area_canvas(index, grid, sizes[index])
        else:
            st.image(render_page(ss.doc_key, index, grid, marker, ss.doc, boxes), width="stretch")

        width, height = sizes[index]
        scanned = " · taranmış sayfa (OCR)" if ss.page_sel in scanned_pages(ss.doc_key, ss.doc) else ""
        st.caption(f"Sayfa {ss.page_sel} / {total} · boyut {width:.0f} × {height:.0f} pt · "
                   f"önizleme {PREVIEW_DPI} DPI{scanned} · koordinatlar sayfanın sol üst köşesinden ölçülür")


# --------------------------------------------------------------------------- #
# Sayfa akışı
# --------------------------------------------------------------------------- #
def main() -> None:
    init_state()
    sync_theme()
    max_upload = st.get_option("server.maxUploadSize") or 200
    st.markdown(theme_css(max_upload), unsafe_allow_html=True)
    header_bar()
    flash_area = st.container()

    left, right = st.columns([1, 2], gap="medium")
    with left:
        upload_card()
        ss = st.session_state
        total = len(page_sizes(ss.doc_key, ss.doc)) if ss.doc is not None else 1
        if ss.page_sel > total or ss.page_sel < 1:
            ss.page_sel = 1
        submitted, command = command_bar()
        if submitted:
            handle_command(command)
        tools_card(total)
        status_card()
    with right:
        preview_panel()

    render_flash(flash_area)


if __name__ == "__main__":
    main()
