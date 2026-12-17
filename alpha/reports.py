"""Downloadable PDF research and portfolio reports using only the standard library.

A small purpose-built PDF writer (Helvetica core fonts, A4, multi-page, tables,
shaded KPI cards, headers and footers with page numbers) keeps the runtime free
of third-party dependencies. Every report embeds the same labels, citations and
disclaimers as the on-screen analysis.
"""
from __future__ import annotations

import math
import re
import unicodedata
from datetime import datetime, timezone

from . import chat as chatmod
from . import cse_data, fundamentals as F, research, status

PAGE_W, PAGE_H = 595.28, 841.89
MARGIN_X = 42.0
TOP = 46.0
BOTTOM = 44.0
CONTENT_W = PAGE_W - 2 * MARGIN_X

INK = (0.09, 0.13, 0.17)
MUTED = (0.36, 0.41, 0.46)
ACCENT = (0.05, 0.36, 0.42)
RULE = (0.80, 0.83, 0.86)
PANEL = (0.945, 0.957, 0.965)

# Helvetica advance widths (per 1000 units) for ASCII 32..126
_W = [278, 278, 355, 556, 556, 889, 667, 191, 333, 333, 389, 584, 278, 333, 278, 278,
      556, 556, 556, 556, 556, 556, 556, 556, 556, 556, 278, 278, 584, 584, 584, 556,
      1015, 667, 667, 722, 722, 667, 611, 778, 722, 278, 500, 667, 556, 833, 722, 778,
      667, 778, 722, 667, 611, 722, 667, 944, 667, 667, 611, 278, 278, 278, 469, 556,
      333, 556, 556, 500, 556, 556, 278, 556, 556, 222, 222, 500, 222, 833, 556, 556,
      556, 556, 333, 500, 278, 556, 500, 722, 500, 500, 500, 334, 260, 334, 584]

_TRANSLIT = {
    "\u2014": "-", "\u2013": "-", "\u2212": "-", "\u2018": "'", "\u2019": "'", "\u201c": '"', "\u201d": '"',
    "\u00d7": "x", "\u2192": "->", "\u00b7": "-", "\u2022": "-", "\u2026": "...", "\u2248": "~", "\u00b1": "+/-",
    "\u2265": ">=", "\u2264": "<=", "\u20b9": "Rs ", "\u00a0": " ", "\u2010": "-", "\u2011": "-",
}


def _txt(s) -> str:
    s = "" if s is None else str(s)
    for k, v in _TRANSLIT.items():
        s = s.replace(k, v)
    s = unicodedata.normalize("NFKD", s)
    s = "".join(ch for ch in s if ord(ch) < 128 and (ch >= " " or ch == "\n"))
    return s.replace("\t", " ")


def _esc(s: str) -> str:
    return _txt(s).replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def _str_width(s: str, size: float, bold: bool = False) -> float:
    total = 0.0
    for ch in _txt(s):
        o = ord(ch)
        total += (_W[o - 32] if 32 <= o <= 126 else 556)
    return total * size / 1000.0 * (1.04 if bold else 1.0)


def _wrap(s: str, width: float, size: float, bold: bool = False) -> list[str]:
    text = _txt(s)
    out: list[str] = []
    for raw_para in text.split("\n"):
        words = raw_para.split()
        if not words:
            out.append("")
            continue
        line = ""
        for w in words:
            candidate = (line + " " + w) if line else w
            if _str_width(candidate, size, bold) <= width or not line:
                if _str_width(candidate, size, bold) > width and not line:
                    # hard-split an overlong token
                    chunk = ""
                    for ch in w:
                        if _str_width(chunk + ch, size, bold) > width and chunk:
                            out.append(chunk)
                            chunk = ch
                        else:
                            chunk += ch
                    line = chunk
                else:
                    line = candidate
            else:
                out.append(line)
                line = w
        if line:
            out.append(line)
    return out


def _money(v) -> str:
    try:
        x = float(v)
    except (TypeError, ValueError):
        return "Data unavailable"
    if not math.isfinite(x):
        return "Data unavailable"
    sign = "-" if x < 0 else ""
    a = abs(x)
    if a >= 1e12:
        return f"{sign}Rs {a / 1e12:,.2f}T"
    if a >= 1e9:
        return f"{sign}Rs {a / 1e9:,.2f}B"
    if a >= 1e6:
        return f"{sign}Rs {a / 1e6:,.2f}M"
    if a >= 1e3:
        return f"{sign}Rs {a / 1e3:,.1f}K"
    return f"{sign}Rs {a:,.2f}"


def _rs(v) -> str:
    try:
        x = float(v)
    except (TypeError, ValueError):
        return "Data unavailable"
    if not math.isfinite(x):
        return "Data unavailable"
    return f"{'-' if x < 0 else ''}Rs {abs(x):,.2f}"


def _pct(v, digits: int = 1) -> str:
    if v is None:
        return "Data unavailable"
    try:
        return f"{float(v) * 100:,.{digits}f}%"
    except (TypeError, ValueError):
        return "Data unavailable"


def _spct(v, digits: int = 1) -> str:
    if v is None:
        return "Data unavailable"
    try:
        return f"{float(v) * 100:+,.{digits}f}%"
    except (TypeError, ValueError):
        return "Data unavailable"


def _short_dt(value) -> str:
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).strftime("%d %b %Y %H:%M UTC")
    except Exception:
        return str(value or "")[:16]


def _num(v, digits: int = 2) -> str:
    try:
        x = float(v)
        return f"{x:,.{digits}f}"
    except (TypeError, ValueError):
        return "-"


class Pdf:
    def __init__(self, running_title: str = "CSE Alpha research", footer_note: str = ""):
        self.running_title = _txt(running_title)[:110]
        self.footer_note = _txt(footer_note or "General information only - not investment advice.")[:150]
        self.pages: list[list[str]] = [[]]
        self.y = PAGE_H - TOP
        self._start_page()

    # --- page and primitives -------------------------------------------------
    def _start_page(self):
        self.y = PAGE_H - TOP
        # running header
        self.raw(f"BT /F1 7.2 Tf {MUTED[0]} {MUTED[1]} {MUTED[2]} rg {MARGIN_X:.2f} {PAGE_H - 28:.2f} Td ({_esc('SIMPLY CSE  |  CSE ALPHA')}) Tj ET")
        right = self.running_title
        rw = _str_width(right, 7.2)
        self.raw(f"BT /F1 7.2 Tf {MUTED[0]} {MUTED[1]} {MUTED[2]} rg {PAGE_W - MARGIN_X - rw:.2f} {PAGE_H - 28:.2f} Td ({_esc(right)}) Tj ET")
        self.line(MARGIN_X, PAGE_H - 34, PAGE_W - MARGIN_X, PAGE_H - 34, RULE, 0.6)
        self.y = PAGE_H - TOP

    def _end_page(self):
        idx = len(self.pages)
        foot_y = 26.0
        self.raw(f"BT /F1 7 Tf {MUTED[0]} {MUTED[1]} {MUTED[2]} rg {MARGIN_X:.2f} {foot_y:.2f} Td ({_esc(self.footer_note)}) Tj ET")
        right = f"Page {idx}"
        rw = _str_width(right, 7)
        self.raw(f"BT /F1 7 Tf {MUTED[0]} {MUTED[1]} {MUTED[2]} rg {PAGE_W - MARGIN_X - rw:.2f} {foot_y:.2f} Td ({_esc(right)}) Tj ET")
        self.line(MARGIN_X, foot_y + 10, PAGE_W - MARGIN_X, foot_y + 10, RULE, 0.5)

    def raw(self, cmd: str):
        self.pages[-1].append(cmd)

    def new_page(self):
        self._end_page()
        self.pages.append([])
        self._start_page()

    def ensure(self, height: float):
        if self.y - height < BOTTOM:
            self.new_page()

    def line(self, x1, y1, x2, y2, color=RULE, width=0.6):
        self.raw(f"{width:.2f} w {color[0]} {color[1]} {color[2]} RG {x1:.2f} {y1:.2f} m {x2:.2f} {y2:.2f} l S")

    def rect(self, x, y, w, h, fill=PANEL, stroke=None, width=0.5):
        cmd = f"{fill[0]} {fill[1]} {fill[2]} rg {x:.2f} {y:.2f} {w:.2f} {h:.2f} re f"
        self.raw(cmd)
        if stroke:
            self.raw(f"{width:.2f} w {stroke[0]} {stroke[1]} {stroke[2]} RG {x:.2f} {y:.2f} {w:.2f} {h:.2f} re S")

    def text(self, x, y, s, size=9.2, bold=False, color=INK, italic=False, max_width=None):
        s = _txt(s)
        if max_width is not None:
            while s and _str_width(s, size, bold) > max_width:
                s = s[:-1]
            if s != _txt(s):
                pass
        font = "F3" if italic else ("F2" if bold else "F1")
        self.raw(f"BT /{font} {size:.2f} Tf {color[0]} {color[1]} {color[2]} rg {x:.2f} {y:.2f} Td ({_esc(s)}) Tj ET")

    # --- flow blocks -----------------------------------------------------------
    def spacer(self, h: float = 6):
        self.y -= h
        if self.y < BOTTOM:
            self.new_page()

    def title(self, text: str, sub: str | None = None):
        size = 19
        lines = _wrap(text, CONTENT_W, size, True)
        self.ensure(24 + len(lines) * 23 + (20 if sub else 0))
        for ln in lines:
            self.y -= 22
            self.text(MARGIN_X, self.y, ln, size, True, INK)
        if sub:
            for ln in _wrap(sub, CONTENT_W, 9.2):
                self.y -= 12.5
                self.text(MARGIN_X, self.y, ln, 9.2, False, MUTED)
        self.y -= 4
        self.line(MARGIN_X, self.y, MARGIN_X + 90, self.y, ACCENT, 2.2)
        self.line(MARGIN_X + 90, self.y, PAGE_W - MARGIN_X, self.y, RULE, 0.6)
        self.y -= 10

    def h1(self, text: str):
        self.ensure(34)
        self.y -= 15
        self.text(MARGIN_X, self.y, text, 13, True, ACCENT)
        self.y -= 5
        self.line(MARGIN_X, self.y, PAGE_W - MARGIN_X, self.y, RULE, 0.6)
        self.y -= 4

    def h2(self, text: str):
        self.ensure(24)
        self.y -= 12
        self.text(MARGIN_X, self.y, text, 10.2, True, INK)
        self.y -= 3

    def para(self, text: str, size: float = 9.2, color=INK, bold=False, italic=False, indent: float = 0.0, gap: float = 4.0):
        if not text:
            return
        lines = _wrap(text, CONTENT_W - indent, size, bold)
        for ln in lines:
            self.ensure(size * 1.45)
            self.y -= size * 1.42
            self.text(MARGIN_X + indent, self.y, ln, size, bold, color, italic)
        self.y -= gap

    def label_value(self, label: str, value: str, label_w: float = 130.0, size: float = 8.8):
        self.ensure(size * 1.5)
        self.y -= size * 1.42
        self.text(MARGIN_X, self.y, label, size, True, MUTED, max_width=label_w - 6)
        self.text(MARGIN_X + label_w, self.y, value, size, False, INK, max_width=CONTENT_W - label_w)

    def bullets(self, items: list, size: float = 8.8, color=INK, indent: float = 10.0, gap: float = 3.0):
        for item in items or []:
            text = _txt(item)
            if not text:
                continue
            lines = _wrap(text, CONTENT_W - indent - 9, size)
            for i, ln in enumerate(lines):
                self.ensure(size * 1.45)
                self.y -= size * 1.42
                if i == 0:
                    self.text(MARGIN_X + indent, self.y, "-", size, True, MUTED)
                self.text(MARGIN_X + indent + 9, self.y, ln, size, False, color)
        if items:
            self.y -= gap

    def panel(self, lines: list[tuple[str, str]], title: str | None = None, fill=PANEL, accent=ACCENT):
        """Shaded note panel; each entry is (label, text) or ('', text)."""
        size = 8.6
        label_w = 0.0
        for label, _ in lines:
            if label:
                label_w = max(label_w, min(116.0, _str_width(label, size, True) + 2))
        label_col = (label_w + 8) if label_w else 0.0
        text_x = 12 + label_col
        wrap_w = CONTENT_W - text_x - 10
        wrapped: list[tuple[str, str]] = []
        for label, text in lines:
            parts = _wrap(text, wrap_w, size) or [""]
            if label:
                for i, ln in enumerate(parts):
                    wrapped.append((label if i == 0 else "", ln))
            else:
                for ln in parts:
                    wrapped.append(("", ln))
        head = 14.0 if title else 0.0
        height = 11 + head + len(wrapped) * size * 1.4 + 4
        self.ensure(height)
        top = self.y
        self.rect(MARGIN_X, top - height, CONTENT_W, height, fill)
        self.rect(MARGIN_X, top - height, 3.0, height, accent)
        yy = top - 13
        if title:
            self.text(MARGIN_X + 12, yy, title, 9.0, True, accent, max_width=CONTENT_W - 24)
            yy -= 12
        for label, ln in wrapped:
            if label:
                lsize = size
                while lsize > 6.4 and _str_width(label, lsize, True) > label_w + 1:
                    lsize -= 0.2
                self.text(MARGIN_X + 12, yy, label, lsize, True, INK, max_width=label_w + 2)
            self.text(MARGIN_X + 12 + label_col, yy, ln, size, False, INK, max_width=wrap_w + 3)
            yy -= size * 1.4
        self.y = top - height - 8

    def kpi_grid(self, items: list[dict], cols: int = 4):
        """items: [{label, value, sub}] with auto-shrinking text so nothing is clipped."""
        if not items:
            return
        gap = 6.0
        cell_w = (CONTENT_W - gap * (cols - 1)) / cols
        cell_h = 47.0
        rows = [items[i:i + cols] for i in range(0, len(items), cols)]
        for row in rows:
            self.ensure(cell_h + gap)
            top = self.y
            for i, it in enumerate(row):
                x = MARGIN_X + i * (cell_w + gap)
                avail = cell_w - 14
                self.rect(x, top - cell_h, cell_w, cell_h, PANEL, RULE, 0.5)
                label = str(it.get("label") or "")
                lsize = 6.9
                while lsize > 5.4 and _str_width(label, lsize, True) > avail:
                    lsize -= 0.2
                self.text(x + 7, top - 12, label, lsize, True, MUTED, max_width=avail + 1)
                val = str(it.get("value") or "")
                vsize = 12.5
                while vsize > 8 and _str_width(val, vsize, True) > avail:
                    vsize -= 0.5
                self.text(x + 7, top - 28, val, vsize, True, INK, max_width=avail + 1)
                sub = str(it.get("sub") or "")
                if sub:
                    ssize = 6.8
                    while ssize > 5.2 and _str_width(sub, ssize) > avail:
                        ssize -= 0.2
                    if _str_width(sub, ssize) > avail:
                        while sub and _str_width(sub + "..", ssize) > avail:
                            sub = sub[:-1]
                        sub = sub.rstrip() + ".."
                    self.text(x + 7, top - 39.5, sub, ssize, False, MUTED, max_width=avail + 1)
            self.y = top - cell_h - gap

    def table(self, headers: list[str], rows: list[list], widths: list[float], size: float = 7.9,
              note: str | None = None, align_right: set[int] | None = None):
        """Flow table. Widths are relative weights."""
        if not rows:
            return
        align_right = align_right or set()
        total = sum(widths)
        col_w = [CONTENT_W * w / total for w in widths]
        pad = 3.6
        line_h = size * 1.32

        def draw_header():
            hh = line_h + 6.0
            self.ensure(hh + 18)
            top = self.y
            self.rect(MARGIN_X, top - hh, CONTENT_W, hh, (0.90, 0.925, 0.94))
            x = MARGIN_X
            for i, h in enumerate(headers):
                self.text(x + pad, top - line_h - 1.5, h, size, True, INK, max_width=col_w[i] - 2 * pad)
                x += col_w[i]
            self.y = top - hh
            return hh

        draw_header()
        for ridx, row in enumerate(rows):
            cells = []
            max_lines = 1
            for i, cell in enumerate(row):
                wrapped = _wrap("" if cell is None else str(cell), col_w[i] - 2 * pad, size)
                wrapped = wrapped or [""]
                cells.append(wrapped)
                max_lines = max(max_lines, len(wrapped))
            rh = max_lines * line_h + 5.0
            if self.y - rh < BOTTOM + 4:
                self.new_page()
                draw_header()
            top = self.y
            if ridx % 2 == 1:
                self.rect(MARGIN_X, top - rh, CONTENT_W, rh, (0.975, 0.98, 0.985))
            x = MARGIN_X
            for i, wrapped in enumerate(cells):
                yy = top - line_h - 1
                for ln in wrapped:
                    if i in align_right:
                        w = _str_width(ln, size)
                        self.text(x + col_w[i] - pad - w, yy, ln, size, False, INK)
                    else:
                        self.text(x + pad, yy, ln, size, False, INK, max_width=col_w[i] - 2 * pad)
                    yy -= line_h
                x += col_w[i]
            self.line(MARGIN_X, top - rh, PAGE_W - MARGIN_X, top - rh, RULE, 0.4)
            self.y = top - rh
        self.y -= 3
        if note:
            for ln in _wrap(note, CONTENT_W, 7.4):
                self.ensure(11)
                self.y -= 9.4
                self.text(MARGIN_X, self.y, ln, 7.4, False, MUTED, italic=True)
        self.y -= 5

    # --- serialisation ---------------------------------------------------------
    def build(self, title: str = "CSE Alpha report", author: str = "Simply CSE") -> bytes:
        self._end_page()
        objects: dict[int, bytes] = {}
        objects[3] = b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>"
        objects[4] = b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold /Encoding /WinAnsiEncoding >>"
        objects[5] = b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Oblique /Encoding /WinAnsiEncoding >>"
        next_num = 6
        page_nums = []
        for lines in self.pages:
            content = ("\n".join(lines)).encode("latin-1", errors="replace")
            cnum = next_num
            next_num += 1
            pnum = next_num
            next_num += 1
            objects[cnum] = f"<< /Length {len(content)} >>\nstream\n".encode("ascii") + content + b"\nendstream"
            objects[pnum] = (
                f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {PAGE_W:.2f} {PAGE_H:.2f}] "
                f"/Resources << /Font << /F1 3 0 R /F2 4 0 R /F3 5 0 R >> >> /Contents {cnum} 0 R >>"
            ).encode("ascii")
            page_nums.append(pnum)
        objects[1] = b"<< /Type /Catalog /Pages 2 0 R >>"
        objects[2] = ("<< /Type /Pages /Kids [" + " ".join(f"{n} 0 R" for n in page_nums) + f"] /Count {len(page_nums)} >>").encode("ascii")
        info_num = next_num
        next_num += 1
        now = datetime.now(timezone.utc).strftime("D:%Y%m%d%H%M%SZ")
        objects[info_num] = (
            f"<< /Title ({_esc(title)}) /Author ({_esc(author)}) /Creator (Simply CSE - CSE Alpha) /Producer (Simply CSE stdlib PDF writer) /CreationDate ({now}) >>"
        ).encode("latin-1", errors="replace")

        out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
        offsets = {}
        for num in sorted(objects):
            offsets[num] = len(out)
            out += f"{num} 0 obj\n".encode("ascii") + objects[num] + b"\nendobj\n"
        xref_pos = len(out)
        out += f"xref\n0 {next_num}\n".encode("ascii")
        out += b"0000000000 65535 f \n"
        for num in range(1, next_num):
            out += f"{offsets[num]:010d} 00000 n \n".encode("ascii")
        out += (
            f"trailer\n<< /Size {next_num} /Root 1 0 R /Info {info_num} 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n"
        ).encode("ascii")
        return bytes(out)


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------
def _status_panel(pdf: Pdf, data_status: dict, feed_status: dict | None = None):
    act = data_status or {}
    lines = [
        ("Data mode", f"{act.get('mode', 'Data unavailable')}  |  status: {act.get('status', 'Data unavailable')}"),
        ("Data timestamp", f"{_short_dt(act.get('asOf'))}  |  age {act.get('ageHours', '?')} h" + ("  |  STALE - not current" if act.get("isStale") else "")),
        ("Market status", str(act.get("marketStatus") or "Data unavailable")),
        ("Source", str(act.get("source") or "Data unavailable")),
    ]
    if feed_status:
        lines.append(("Licensed feed", f"{feed_status.get('state', 'NOT CONNECTED')} - {str(feed_status.get('note') or '')[:200]}"))
    lines.append(("", str(act.get("note") or "")))
    pdf.panel(lines, title="DATA STATUS & PROVENANCE", fill=(0.94, 0.965, 0.97), accent=ACCENT)


def _stock_kpis(stock: dict) -> list[dict]:
    ch = stock.get("change")
    chp = stock.get("changePct")
    chs = ""
    if ch is not None:
        try:
            chs = f"{float(ch):+,.2f}" + (f" ({float(chp):+.2f}%)" if chp is not None else "")
        except (TypeError, ValueError):
            chs = ""
    rng = ""
    if stock.get("low52") is not None and stock.get("high52") is not None:
        rng = f"52w {stock.get('low52')} - {stock.get('high52')}"
    return [
        {"label": "LAST PRICE (REPORTED)", "value": _rs(stock.get("price")), "sub": chs or "Change data unavailable"},
        {"label": "MARKET CAP (REPORTED)", "value": stock.get("marketCapText") or _money(stock.get("marketCap")), "sub": f"Sector: {stock.get('sector') or '-'}"},
        {"label": "BETA (ASPI) / VOLATILITY", "value": (f"{stock['betaASPI']:.2f}" if stock.get("betaASPI") is not None else "-") + " / " + (f"{stock['volatility']:.1f}%" if stock.get("volatility") is not None else "-"), "sub": rng or "Range data unavailable"},
        {"label": "VOLUME / TRADES (REPORTED)", "value": stock.get("volumeText") or (f"{stock['volume']:,}" if stock.get("volume") is not None else "Data unavailable"), "sub": f"Trades: {stock.get('trades') if stock.get('trades') is not None else '-'}"},
    ]


def _coverage_panel(pdf: Pdf, coverage: dict | None):
    if not coverage:
        return
    pdf.panel([
        ("Coverage", f"{coverage.get('fundamentalsCovered', '?')} of {coverage.get('universe', '?')} CSE ordinary shares have validated annual-report fundamentals ({coverage.get('coveragePct', '?')}%)."),
        ("", str(coverage.get("note") or "Missing figures are shown as data unavailable and are never estimated to fill gaps.")),
    ], title="VERIFIED FUNDAMENTALS COVERAGE", fill=(0.965, 0.96, 0.94), accent=(0.55, 0.38, 0.08))


def _looks_like_annual(value) -> bool:
    return False


# ---------------------------------------------------------------------------
# Stock research report
# ---------------------------------------------------------------------------
def research_report(ticker: str, assumptions: dict | None = None, sotp_input: dict | None = None) -> tuple[bytes, str]:
    a = research.analyse(ticker, assumptions=assumptions, sotp_input=sotp_input)
    if a is None:
        raise ValueError("Unknown ticker")
    stock = a.get("stock") or {}
    code = stock.get("code") or a["ticker"].split(".")[0]
    covered = bool(a.get("covered"))
    name = a.get("name") or stock.get("name") or a["ticker"]
    gen = _short_dt(a.get("generatedAt"))
    pdf = Pdf(running_title=f"{name} ({code}) - CSE Alpha research report",
              footer_note="Simply CSE - CSE Alpha. General information only; not investment advice. Verify against cited filings.")
    pdf.title(f"{name} ({code})", f"{a['ticker']}  |  {a.get('sector') or stock.get('sector') or 'Sector unavailable'}  |  Report generated {gen}  |  Prices: {a.get('dataStatus', {}).get('mode', 'data')} snapshot")
    _status_panel(pdf, a.get("dataStatus") or {}, a.get("feedStatus"))
    pdf.h1("MARKET SNAPSHOT (REPORTED)")
    pdf.kpi_grid(_stock_kpis(stock), cols=4)

    if not covered:
        pdf.h1("VERIFIED FUNDAMENTALS - DATA UNAVAILABLE")
        pdf.panel([
            ("Status", f"No validated annual-report fundamentals have been extracted for {name} ({code}) yet."),
            ("Model outputs", "CSE Alpha does not issue a fundamental score, fair value, dividend yield or model classification for this company. Missing metrics are shown as data unavailable and are never estimated."),
            ("", str((a.get("coverage") or {}).get("note") or "")),
        ], title="NO SCORE OR FAIR VALUE ISSUED", fill=(0.98, 0.955, 0.93), accent=(0.62, 0.32, 0.06))
        _coverage_panel(pdf, a.get("coverage"))
        reps = stock.get("reports") or []
        if reps:
            pdf.h1("LATEST FILINGS (CSE PUBLIC DATA)")
            rows = [[r.get("title") or r.get("type") or "Report", r.get("date") or "-", r.get("url") or "-"] for r in reps[:8]]
            pdf.table(["Filing", "Date", "URL"], rows, [2.2, 0.9, 3.0], size=7.4)
        pdf.h1("SOURCES & DISCLAIMER")
        for s in a.get("sources") or []:
            pdf.label_value(s.get("name") or s.get("type") or "Source", f"{s.get('badge') or ''} {str(s.get('asOf') or '')[:10]} {s.get('url') or ''}")
        pdf.para(a.get("disclaimer") or "", 7.8, MUTED, italic=True)
        return pdf.build(title=f"{name} ({code}) - CSE Alpha report"), f"SimplyCSE_CSEAlpha_{code}_research.pdf"

    sc = a["score"]; val = a["valuation"]; verdict = a["verdict"]; vald = a["validation"]
    pdf.h1("CSE ALPHA SUMMARY")
    pdf.kpi_grid([
        {"label": "ALPHA SCORE (INFERENCE)", "value": f"{sc['score']}/100", "sub": f"{sc['band']} band - {sc['confidence']} confidence - {sc['coveragePct']:.0f}% weight coverage"},
        {"label": "FAIR VALUE (ESTIMATE)", "value": _rs(val.get("central")), "sub": f"Bear {_rs(val.get('bear'))} / Bull {_rs(val.get('bull'))}"},
        {"label": "MARGIN OF SAFETY (CALC)", "value": _pct(verdict.get("marginOfSafety")), "sub": f"Upside to base {_spct(verdict.get('upside'))} - required {_pct(verdict.get('requiredMarginOfSafety'))}"},
        {"label": "VERDICT (INFERENCE)", "value": str(verdict.get("verdict") or "Data unavailable"), "sub": f"Extraction validation: {vald.get('status')} ({vald.get('passed')}/{vald.get('passed', 0) + vald.get('failed', 0)} checks)"},
    ], cols=4)
    if verdict.get("reasons") or verdict.get("redFlags"):
        lines = [("Reasoning", " ".join(verdict.get("reasons") or []))]
        if verdict.get("redFlags"):
            lines.append(("Red flags", "; ".join(verdict["redFlags"])))
        if verdict.get("buyZoneText"):
            lines.append(("Buying zones", str(verdict["buyZoneText"]) + f"  (required margin of safety {_pct(verdict.get('requiredMarginOfSafety'))}; model inference, not a target price)"))
        pdf.panel(lines, title="MODEL VERDICT EXPLANATION", fill=(0.945, 0.957, 0.965), accent=ACCENT)

    # Score breakdown
    pdf.h1("SCORE BREAKDOWN (MODEL INFERENCE)")
    rows = []
    for c in sc["categories"]:
        comps = "; ".join(f"{x['label']}: {x['display']} (score {x['score']:.0f})" for x in (c.get("components") or [])[:3])
        rows.append([c["label"], f"{c['weight']}%", (f"{c['score']:.1f}" if c["available"] else "Data unavailable"), comps or (c.get("note") or "-")])
    pdf.table(["Category", "Weight", "Score", "Components (reported/calculated values)"], rows, [1.25, 0.55, 0.9, 3.9], size=7.8,
              note=str(sc.get("important") or ""), align_right={1, 2})

    # Valuation
    pdf.h1("VALUATION (ESTIMATE BUILT FROM STATED ASSUMPTIONS)")
    pdf.para(
        f"Blended fair value {_rs(val.get('central'))} per share from {len(val.get('applicableMethods') or [])} applicable method(s); "
        f"bear/bull range {_rs(val.get('bear'))} to {_rs(val.get('bull'))}. "
        + (str(val.get("blendFormula") or "")) + " Weights are re-normalised over applicable methods. Fair value is a rule-based estimate, not a target price or forecast."
    )
    vrows = []
    for m in val.get("methods", []):
        vrows.append([
            m["label"], _rs(m.get("base")) if m.get("applicable") else "Not applied", _rs(m.get("bear")) if m.get("applicable") else "-",
            _rs(m.get("bull")) if m.get("applicable") else "-", f"{m.get('weight', 0) * 100:.0f}%" if m.get("applicable") else "-",
            m.get("formula") or "", m.get("reason") or ("Applied" if m.get("applicable") else ""),
        ])
    pdf.table(["Method", "Base", "Bear", "Bull", "Weight", "Formula", "Status / reason"], vrows, [1.05, 0.7, 0.7, 0.7, 0.55, 1.6, 1.9], size=7.4,
              note="Base/bear/bull values are estimates; weights apply to the base fair value.", align_right={1, 2, 3, 4})
    coe = val.get("costOfEquity") or {}; wacc_i = val.get("wacc") or {}
    rate_rows = []
    if coe.get("costOfEquity") is not None:
        rate_rows.append(["Cost of equity", _pct(coe.get("costOfEquity"), 2), f"Risk-free {_pct(coe.get('riskFreeRate'), 2)} + beta {coe.get('beta', 0):.2f} x ERP {_pct(coe.get('equityRiskPremium'), 2)}"])
    if wacc_i.get("wacc") is not None:
        rate_rows.append(["WACC", _pct(wacc_i.get("wacc"), 2), f"Cost of debt {_pct(wacc_i.get('costOfDebt'), 2)} pre-tax / {_pct(wacc_i.get('afterTaxCostOfDebt'), 2)} after tax; equity weight {_pct(wacc_i.get('equityWeight'))}, debt weight {_pct(wacc_i.get('debtWeight'))}"])
    if rate_rows:
        pdf.table(["Discount rate (calculation)", "Rate", "Build-up"], rate_rows, [1.4, 0.7, 4.3], size=7.6, align_right={1})
    for m in val.get("methods", []):
        if m.get("applicable") and m.get("assumptions"):
            pdf.h2(f"Assumptions - {m['label']}")
            pdf.bullets(m["assumptions"], size=8.1)
    na = [m for m in val.get("methods", []) if not m.get("applicable")]
    if na:
        pdf.para("Not applied: " + "; ".join(f"{m['label']} - {m.get('reason')}" for m in na), 7.8, MUTED, italic=True)

    # Validation and data quality
    pdf.h1("DATA QUALITY & VALIDATION")
    pdf.para(
        f"Extraction validation status: {vald.get('status')} - {vald.get('passed', 0)} passed, {vald.get('failed', 0)} failed accounting check(s). "
        + (f"Flagged: " + "; ".join(f"{c['name']} ({c['detail']})" for c in vald.get("checks", []) if not c["passed"]) if vald.get("failed") else "All checks passed within tolerance.")
    )
    chk_rows = [[c["name"], "Passed" if c["passed"] else "FAILED", c["detail"]] for c in vald.get("checks", [])]
    pdf.table(["Accounting check", "Result", "Detail"], chk_rows, [1.75, 0.6, 4.1], size=7.4)
    if a.get("redFlags"):
        pdf.panel([("Red flags", "; ".join(a["redFlags"]))], title="RED FLAGS RAISED BY MODEL RULES", fill=(0.985, 0.94, 0.92), accent=(0.62, 0.2, 0.12))
    if a.get("missingData"):
        pdf.para("Data unavailable (excluded from calculations, never estimated): " + ", ".join(a["missingData"]), 8.0, MUTED)

    # Financial statements (reported)
    pdf.h1("FINANCIAL STATEMENTS (REPORTED FACTS WITH PAGE CITATIONS)")
    unit_ev = (a.get("unit") or {}).get("evidence") or "reporting unit not detected"
    rep = a.get("report") or {}
    pdf.para(
        f"Source: {rep.get('title') or 'annual report'} (reporting unit: {unit_ev}). Figures below are as printed in the filing; "
        "each row carries its PDF page citation. 'Prior' is the comparative column printed alongside the current year.",
        8.0, MUTED,
    )
    mult = (a.get("unit") or {}).get("multiplier")
    stmt_titles = [("income", "Statement of income"), ("balance", "Statement of financial position"), ("cashflow", "Statement of cash flows"), ("perShare", "Per-share data")]
    for key, title in stmt_titles:
        rows_src = (a.get("statements") or {}).get(key) or []
        if not rows_src:
            continue
        pdf.h2(title)
        trows = []
        is_per_share = key == "perShare"
        for r in rows_src:
            cur = r.get("current"); pri = r.get("prior")
            if is_per_share or cur is None:
                c_txt = _num(cur, 2) if cur is not None else "Data unavailable"
                p_txt = _num(pri, 2) if pri is not None else "Data unavailable"
            else:
                divisor = float(mult) if mult else 1.0
                c_txt = f"{cur / divisor:,.0f}" if divisor > 1 else _num(cur, 2)
                p_txt = f"{pri / divisor:,.0f}" if (pri is not None and divisor > 1) else (_num(pri, 2) if pri is not None else "Data unavailable")
            trows.append([r.get("label") or r.get("key"), c_txt, p_txt, f"p.{r.get('page')}" if r.get("page") else "-", r.get("sourceLine") or ""])
        unit_col = "Per share (Rs)" if is_per_share else (f"In {unit_ev}" if mult else "Reported value")
        pdf.table(["Line item", f"Current ({unit_col})", "Prior", "Page", "Extracted source line"], trows, [1.5, 1.05, 0.95, 0.45, 2.5], size=7.3,
                  align_right={1, 2}, note="Reported facts. Page numbers refer to the PDF of the cited CSE filing.")

    # Key ratios & metrics
    pdf.h1("KEY RATIOS & METRICS (CALCULATIONS FROM REPORTED FACTS)")
    mrows = []
    for group in a["metrics"]["groups"]:
        for r in group["rows"]:
            if r["available"]:
                mrows.append([group["group"], r["label"], r["display"], r["kind"], r["formula"]])
            else:
                mrows.append([group["group"], r["label"], "Data unavailable", r["kind"], r["formula"]])
    pdf.table(["Area", "Metric", "Value", "Label", "Formula / basis"], mrows, [1.35, 1.35, 0.9, 0.75, 2.1], size=7.2,
              note="Every metric is either a reported fact or a calculation from reported facts. Missing inputs show 'Data unavailable'.")

    # Strengths / risks
    if a.get("strengths") or a.get("risks"):
        pdf.h1("MODEL OBSERVATIONS (INFERENCES)")
        if a.get("strengths"):
            pdf.h2("Strengths")
            pdf.bullets(a["strengths"], size=8.2)
        if a.get("risks"):
            pdf.h2("Risks & limitations")
            pdf.bullets(a["risks"], size=8.2)

    # Citations appendix
    pdf.h1("FACT CITATIONS (REPORTED FACTS)")
    frows = []
    for f in a.get("facts") or []:
        kind = "per share" if f.get("key") in ("eps_basic", "dps", "nav_per_share") else (f"in {unit_ev}" if mult else "reported")
        v = f.get("value")
        val_txt = _num(v, 2 if str(f.get("key", "")).endswith(("eps_basic", "dps", "nav_per_share")) else 0) if v is not None else "Data unavailable"
        frows.append([f.get("label") or f.get("key"), val_txt, str(f.get("page") or "-"), f.get("confidence") or "-", (f.get("sourceLine") or "")[:160]])
    pdf.table(["Fact", "Value", "Page", "Confidence", "Source line"], frows[:90], [1.25, 0.95, 0.45, 0.65, 2.6], size=7.1,
              align_right={1}, note="Confidence reflects extraction pattern strength, not audit assurance.")
    _coverage_panel(pdf, a.get("coverage") if not covered else {"fundamentalsCovered": (F.coverage_summary().get("coveredStocks") if hasattr(F, "coverage_summary") else None), "universe": (F.coverage_summary().get("totalStocks") if hasattr(F, "coverage_summary") else None), "coveragePct": (F.coverage_summary().get("coveragePct") if hasattr(F, "coverage_summary") else None), "note": "Coverage grows only when an annual report is downloaded, parsed and validated. Figures are never estimated to fill gaps."})
    pdf.h1("SOURCES, METHODOLOGY & DISCLAIMER")
    for s in a.get("sources") or []:
        pdf.label_value((s.get("name") or s.get("type") or "Source")[:70], f"{s.get('badge') or ''} {str(s.get('asOf') or '')[:10]} {s.get('url') or ''}", label_w=170)
    pdf.spacer(2)
    pdf.para(
        "Labels: Reported fact = extracted from the cited filing page; Calculation = deterministic formula from reported facts; "
        "Estimate = valuation model output using stated assumptions; Assumption = stated model or user input; Inference = rule-based score, classification or keyword interpretation. "
        "Scores, fair values, classifications and buying zones are model outputs, not recommendations, target prices or forecasts.",
        7.8, MUTED,
    )
    pdf.para(a.get("disclaimer") or "", 7.8, MUTED, italic=True)
    return pdf.build(title=f"{name} ({code}) - CSE Alpha research report"), f"SimplyCSE_CSEAlpha_{code}_research.pdf"


# ---------------------------------------------------------------------------
# Portfolio report
# ---------------------------------------------------------------------------
def portfolio_report(holdings, cash=0, allocation: dict | None = None, margin: dict | None = None) -> tuple[bytes, str]:
    res = chatmod.P.analyse_portfolio(holdings, cash)
    t = res["totals"]; f = res["fundamentals"]
    gen = _short_dt(res.get("generatedAt"))
    pdf = Pdf(running_title="Portfolio review & analysis report",
              footer_note="Simply CSE - CSE Alpha. General information only; not investment advice. Holdings are user inputs.")
    pdf.title("Portfolio review & analysis", f"Generated {gen}  |  {t['holdingsCount']} holding(s)  |  Prices: {res['dataStatus']['mode']} snapshot")
    _status_panel(pdf, res.get("dataStatus") or {})
    pdf.h1("PORTFOLIO SUMMARY (CALCULATIONS)")
    pdf.kpi_grid([
        {"label": "TOTAL VALUE", "value": _money(t["totalValue"]), "sub": f"Securities {_money(t['marketValue'])} + cash {_money(t['cash'])}"},
        {"label": "RECORDED COST", "value": _money(t["costBasis"]), "sub": "Average purchase price x quantity (user inputs)"},
        {"label": "UNREALISED P&L (CALCULATION)", "value": _money(t["pnl"]), "sub": _spct(t.get("pnlPct")) + " vs recorded cost"},
        {"label": "EST. ANNUAL DIVIDENDS (CALCULATION)", "value": _money(res["dividends"]["estimatedAnnualIncome"]), "sub": "Reported DPS x quantity - not a forecast"},
    ], cols=4)
    pdf.kpi_grid([
        {"label": "FUNDAMENTAL COVERAGE", "value": _pct(f.get("coveredShare")) if f.get("coveredShare") is not None else "Data unavailable", "sub": f"Share of invested value with validated fundamentals ({_money(f.get('coveredMarketValue') or 0)})"},
        {"label": "WEIGHTED CSE ALPHA SCORE (INFERENCE)", "value": f"{f['weightedAlphaScore']:.1f}/100" if f.get("weightedAlphaScore") is not None else "Data unavailable", "sub": "Across covered holdings, weighted by market value"},
        {"label": "WEIGHTED MODEL UPSIDE (ESTIMATE)", "value": _spct(f.get("weightedUpside")) if f.get("weightedUpside") is not None else "Data unavailable", "sub": "To blended base fair value; covered holdings only"},
        {"label": "WEIGHTED BETA TO ASPI (CALCULATION)", "value": f"{f['weightedBetaASPI']:.2f}" if f.get("weightedBetaASPI") is not None else "Data unavailable", "sub": f"Effective holdings {res['allocation'].get('effectiveHoldings', 0):.1f} (Herfindahl)" if res["allocation"].get("effectiveHoldings") else "Beta data unavailable"},
    ], cols=4)

    pdf.h1("HOLDINGS")
    hrows = []
    for r in res["holdings"]:
        al = r.get("alpha") or {}
        hrows.append([
            f"{r['ticker'].split('.')[0]} - {r.get('name') or ''}"[:46], r.get("sector") or "-",
            _num(r["quantity"], 0 if float(r["quantity"]).is_integer() else 2), _num(r["avgPrice"], 2), _num(r["price"], 2),
            _money(r["marketValue"]), _pct(r.get("weight")), _money(r["pnl"]), _spct(r.get("pnlPct")),
            (f"{al.get('score'):.1f}" if al.get("score") is not None else "Data unavailable"), str(al.get("verdict") or "Data unavailable"),
        ])
    pdf.table(["Holding", "Sector", "Qty", "Avg cost", "Price", "Market value", "Weight", "P&L", "P&L %", "Alpha score", "Model verdict"],
              hrows, [1.55, 1.0, 0.5, 0.55, 0.5, 0.78, 0.5, 0.72, 0.55, 0.6, 0.75], size=7.0,
              note="Price and market value: reported snapshot. Cost, weight and P&L: calculations from your inputs. Alpha score and verdict: model estimates/inferences.",
              align_right={2, 3, 4, 5, 6, 7, 8, 9})

    if res.get("flags"):
        pdf.h1("DIAGNOSIS & FLAGS")
        for fl in res["flags"]:
            pdf.panel([(fl.get("severity", "info").upper(), fl.get("text") or "")],
                      fill=(0.985, 0.95, 0.93) if fl.get("severity") == "warn" else (0.945, 0.957, 0.965),
                      accent=(0.62, 0.25, 0.1) if fl.get("severity") == "warn" else ACCENT)
    if res.get("observations"):
        pdf.h2("Calculated observations")
        pdf.bullets(res["observations"], size=8.3)
    if res.get("warnings"):
        pdf.h2("Input warnings")
        pdf.bullets(res["warnings"], size=8.0, color=(0.5, 0.22, 0.08))

    if res["allocation"]["sectors"]:
        pdf.h1("SECTOR ALLOCATION")
        srows = [[s["sector"], _money(s["value"]), _pct(s["weight"]), str(s["count"]), ", ".join(x.split(".")[0] for x in s["tickers"])] for s in res["allocation"]["sectors"]]
        pdf.table(["Sector", "Market value", "Weight of invested", "Holdings", "Tickers"], srows, [1.7, 1.0, 0.9, 0.6, 2.3], size=7.6, align_right={1, 2, 3})

    if res.get("dividends"):
        dv = res["dividends"]
        pdf.panel([
            ("Estimated income", f"{_money(dv.get('estimatedAnnualIncome'))} per year from reported DPS x current quantity (calculation, not a forecast)."),
            ("Payers", ", ".join(x.split(".")[0] for x in dv.get("payers") or []) or "None"),
            ("No DPS / unavailable", ", ".join(x.split(".")[0] for x in dv.get("unknownOrNoDps") or []) or "None"),
            ("", str(dv.get("note") or "")),
        ], title="DIVIDEND INCOME (CALCULATION)", fill=(0.945, 0.965, 0.95), accent=(0.1, 0.42, 0.25))

    if allocation:
        pdf.h1("HYPOTHETICAL ALLOCATION (MODEL ASSUMPTION)")
        pdf.panel([
            ("Profile", f"{allocation.get('profileLabel')} - {allocation.get('profileNote')}"),
            ("Amount", f"{_money(allocation.get('amount'))} new amount; existing value {_money(allocation.get('existingValue'))}; combined {_money(allocation.get('totalValue'))}; mode {allocation.get('mode')}"),
            ("Allocated", f"{_money(allocation.get('investedAmount'))} ({_pct(allocation.get('investedWeight'))}); unallocated cash {_money(allocation.get('unallocatedAmount'))} ({_pct(allocation.get('unallocatedWeight'))})"),
            ("Screening", f"{allocation.get('eligibleAfterFilters')} eligible of {allocation.get('candidatesConsidered')} covered candidates after profile rules and caps."),
        ], title="ALLOCATION SUMMARY", fill=(0.955, 0.95, 0.975), accent=(0.3, 0.2, 0.5))
        arows = []
        for x in allocation.get("allocations") or []:
            arows.append([
                f"{x['ticker'].split('.')[0]} - {x.get('name') or ''}"[:44], x.get("sector") or "-", _pct(x.get("weight"), 1), _money(x.get("amount")),
                _money(x.get("deltaAmount")) if x.get("deltaAmount") is not None else "-", str(x.get("action") or "-"),
                str(x.get("verdict") or "-"), (x.get("rationale") or "")[:220],
            ])
        pdf.table(["Company", "Sector", "Target weight", "Target amount", "Delta vs now", "Action", "Model verdict", "Rationale"],
                  arows, [1.35, 0.95, 0.55, 0.75, 0.75, 0.8, 0.6, 1.9], size=7.1,
                  note="Hypothetical model allocation for illustration only - not investment advice or an order. No transaction costs, taxes, liquidity or personal circumstances are modelled.",
                  align_right={2, 3, 4})
        if allocation.get("notes"):
            pdf.h2("Allocation assumptions & limits")
            pdf.bullets(allocation["notes"], size=7.9)
        if allocation.get("warnings"):
            pdf.h2("Allocation warnings")
            pdf.bullets(allocation["warnings"], size=7.9, color=(0.5, 0.22, 0.08))
        rej = allocation.get("rejectedSample") or []
        if rej:
            pdf.h2("Sample of screened-out candidates")
            pdf.table(["Ticker", "Reason"], [[r["ticker"].split(".")[0], r["reason"]] for r in rej], [0.6, 4.4], size=7.3)

    if margin:
        pdf.h1("MARGIN & LEVERAGE STRESS TEST (USER ASSUMPTIONS)")
        mt = margin.get("metrics") or {}
        inp = margin.get("inputs") or {}
        pdf.kpi_grid([
            {"label": "SECURITIES VALUE", "value": _money(mt.get("securitiesValue")), "sub": f"Cash {_money(mt.get('cash'))}"},
            {"label": "LOAN / NET EQUITY", "value": _money(mt.get("loan")), "sub": f"Net equity {_money(mt.get('netEquity'))}"},
            {"label": "LEVERAGE / LTV", "value": (f"{mt['leverage']:.2f}x" if mt.get("leverage") is not None else "-") + " / " + (_pct(mt.get("loanToValue")) if mt.get("loanToValue") is not None else "-"), "sub": f"Annual rate {_pct(inp.get('annualRate'))}; maintenance {_pct(inp.get('maintenancePct'))}"},
            {"label": "ANNUAL INTEREST (CALCULATION)", "value": _money(mt.get("annualInterest")), "sub": f"Monthly {_money(mt.get('monthlyInterest'))}; cushion {_pct(mt.get('maintenanceCushionPct')) if mt.get('maintenanceCushionPct') is not None else '-'}"},
        ], cols=4)
        pdf.para(
            ("Margin call at current inputs under the entered terms. " if mt.get("marginCall") else "No margin call at current inputs under the entered terms. ")
            + (f"Call trigger portfolio value: {_money(mt.get('callTriggerPortfolioValue'))} (uniform decline of {_pct(mt.get('declineToCallPct'))}). " if mt.get("callTriggerPortfolioValue") and mt.get("declineToCallPct") is not None else "")
            + "Educational stress test only - confirm actual broker terms (interest, maintenance requirement, eligible securities) before borrowing.",
            8.2, INK,
        )
        srows = [[s["label"], _money(s["portfolioValue"]), _money(s["netEquity"]), (f"{s['leverage']:.2f}x" if s.get("leverage") is not None else "-"), _money(s["excess"]), "YES" if s.get("marginCall") else "No"] for s in margin.get("scenarios") or []]
        pdf.table(["Price shock", "Portfolio value", "Net equity", "Leverage", "Excess over maintenance", "Margin call"], srows, [0.8, 1.1, 1.1, 0.7, 1.15, 0.8], size=7.6, align_right={1, 2, 3, 4})
        if margin.get("flags"):
            pdf.bullets(margin["flags"][:5], size=7.9)
        if margin.get("assumptions"):
            pdf.h2("Margin assumptions")
            pdf.bullets(margin["assumptions"], size=7.7)
        if margin.get("validationErrors"):
            pdf.para("Input validation notes: " + "; ".join(margin["validationErrors"]), 7.8, (0.5, 0.22, 0.08))

    pdf.h1("SOURCES, METHODOLOGY & DISCLAIMER")
    pdf.label_value("Market data", f"{res['dataStatus']['source']} - {res['dataStatus']['mode']} / {res['dataStatus']['status']}, timestamp {_short_dt(res['pricesAsOf'])}")
    cov = F.coverage_summary() if hasattr(F, "coverage_summary") else None
    if cov:
        pdf.label_value("Fundamentals", f"{cov.get('coveredStocks')} of {cov.get('totalStocks')} companies covered ({cov.get('coveragePct')}%). Annual-report facts with page citations; missing figures show data unavailable.")
    pdf.spacer(2)
    pdf.para(res.get("disclaimer") or "", 7.8, MUTED, italic=True)
    return pdf.build(title="Simply CSE - Portfolio review & analysis"), "SimplyCSE_CSEAlpha_portfolio_report.pdf"
