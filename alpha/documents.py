"""Uploaded-document analysis: PDF / spreadsheet / text extraction, candidate
figure detection, conflict-preserving comparison with verified fundamentals,
and keyword-based risk disclosure scanning.

Invariants:
  * Uploaded figures are NEVER written into the verified fundamentals store.
  * Conflicts with verified values are shown side-by-side and explained.
  * Keyword hits are labelled as inferences and link to the page/context.
  * PDF parsing uses the optional `pypdf` package; spreadsheets and decks use
    only the standard library (OOXML zip + XML).
"""
from __future__ import annotations

import csv
import io
import re
import zipfile
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path

from . import config, cse_data, fundamentals as F

MAX_PAGES = 600
MAX_CHARS = 1_600_000
MAX_SNIPPETS_PER_CATEGORY = 4

ALLOWED_EXT = {".pdf", ".csv", ".tsv", ".xlsx", ".pptx", ".txt", ".md"}


class DocumentError(ValueError):
    """User-facing document extraction error."""


# ---------------------------------------------------------------------------
# Text extraction
# ---------------------------------------------------------------------------
def _clean_text(text: str) -> str:
    text = text.replace("\x00", " ")
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def _extract_pdf(data: bytes) -> tuple[list[str], dict]:
    try:
        from pypdf import PdfReader  # optional dependency, imported lazily
    except Exception as exc:  # pragma: no cover - depends on environment
        raise DocumentError("PDF analysis requires the optional 'pypdf' package on the server (pip install pypdf).") from exc
    try:
        reader = PdfReader(io.BytesIO(data))
    except Exception as exc:
        raise DocumentError("The PDF could not be opened — it may be corrupted or password-protected.") from exc
    if getattr(reader, "is_encrypted", False):
        try:
            ok = reader.decrypt("")
        except Exception:
            ok = 0
        if not ok:
            raise DocumentError("The PDF is encrypted and cannot be read.")
    total_pages = len(reader.pages)
    pages: list[str] = []
    chars = 0
    for i, page in enumerate(reader.pages[:MAX_PAGES]):
        try:
            txt = page.extract_text() or ""
        except Exception:
            txt = ""
        txt = _clean_text(txt)
        pages.append(txt)
        chars += len(txt)
        if chars > MAX_CHARS:
            pages = pages[: i + 1]
            break
    meta = {"totalPages": total_pages, "truncated": total_pages > len(pages) or chars > MAX_CHARS}
    return pages, meta


def _decode_text(data: bytes) -> str:
    for enc in ("utf-8-sig", "utf-8", "utf-16", "cp1252", "latin-1"):
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("utf-8", errors="replace")


def _extract_delimited(text: str) -> list[str]:
    """Convert CSV/TSV into line-oriented text while preserving rows."""
    sample = text[:4000]
    delim = "\t" if ("\t" in sample and sample.count("\t") >= sample.count(",")) else ","
    try:
        rows = list(csv.reader(io.StringIO(text), delimiter=delim))
    except Exception:
        return [text[:MAX_CHARS]]
    lines = [" | ".join(cell.strip() for cell in row if cell is not None) for row in rows[:4000] if any((c or "").strip() for c in row)]
    return ["\n".join(lines)[:MAX_CHARS]]


def _extract_xlsx(data: bytes) -> tuple[list[str], dict]:
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except Exception as exc:
        raise DocumentError("The spreadsheet could not be opened as a valid .xlsx file.") from exc
    with zf:
        names = set(zf.namelist())
        shared: list[str] = []
        if "xl/sharedStrings.xml" in names:
            try:
                root = ET.fromstring(zf.read("xl/sharedStrings.xml"))
                ns = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
                for si in root.findall("m:si", ns):
                    shared.append("".join(t.text or "" for t in si.iter("{http://schemas.openxmlformats.org/spreadsheetml/2006/main}t")))
            except Exception:
                shared = []
        sheet_names = sorted(n for n in names if re.match(r"xl/worksheets/sheet\d+\.xml$", n))
        if not sheet_names:
            raise DocumentError("No worksheets were found in this .xlsx file.")
        pages: list[str] = []
        for idx, sname in enumerate(sheet_names[:30]):
            try:
                root = ET.fromstring(zf.read(sname))
            except Exception:
                continue
            ns = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
            lines = [f"Sheet {idx + 1}"]
            rows_used = 0
            for row in root.iter("{http://schemas.openxmlformats.org/spreadsheetml/2006/main}row"):
                cells = []
                for c in row.findall("m:c", ns):
                    ctype = c.get("t")
                    val = ""
                    if ctype == "inlineStr":
                        val = "".join(t.text or "" for t in c.iter("{http://schemas.openxmlformats.org/spreadsheetml/2006/main}t"))
                    else:
                        v = c.find("m:v", ns)
                        if v is not None and v.text is not None:
                            val = v.text
                            if ctype == "s":
                                try:
                                    val = shared[int(val)]
                                except (ValueError, IndexError):
                                    pass
                    if val != "":
                        cells.append(val.strip())
                if cells:
                    lines.append(" | ".join(cells))
                    rows_used += 1
                    if rows_used >= 2500:
                        lines.append("[Sheet truncated at 2500 non-empty rows]")
                        break
            pages.append(_clean_text("\n".join(lines)))
        total_chars = sum(len(p) for p in pages)
        return pages, {"totalPages": len(pages), "truncated": len(sheet_names) > 30 or total_chars > MAX_CHARS, "sheets": len(sheet_names)}


def _extract_pptx(data: bytes) -> tuple[list[str], dict]:
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except Exception as exc:
        raise DocumentError("The presentation could not be opened as a valid .pptx file.") from exc
    with zf:
        slides = sorted((n for n in zf.namelist() if re.match(r"ppt/slides/slide\d+\.xml$", n)),
                        key=lambda n: int(re.search(r"(\d+)\.xml$", n).group(1)))
        if not slides:
            raise DocumentError("No slides were found in this .pptx file.")
        pages: list[str] = []
        for sname in slides[:MAX_PAGES]:
            try:
                root = ET.fromstring(zf.read(sname))
            except Exception:
                pages.append("")
                continue
            texts = [el.text or "" for el in root.iter() if el.tag.endswith("}t") and (el.text or "").strip()]
            pages.append(_clean_text("\n".join(texts)))
        return pages, {"totalPages": len(slides), "truncated": len(slides) > MAX_PAGES}


def extract_text(filename: str, data: bytes) -> dict:
    ext = Path(filename or "document").suffix.lower()
    if ext not in ALLOWED_EXT:
        raise DocumentError(f"Unsupported file type '{ext or 'unknown'}'. Allowed: {', '.join(sorted(ALLOWED_EXT))}.")
    if not data:
        raise DocumentError("The uploaded file is empty.")
    if ext == ".pdf":
        pages, meta = _extract_pdf(data)
        engine = "pypdf"
        fmt = "PDF"
    elif ext in (".csv", ".tsv"):
        text = _decode_text(data)
        pages = _extract_delimited(text)
        meta = {"totalPages": 1, "truncated": len(text) > MAX_CHARS}
        engine = "stdlib csv"
        fmt = "CSV/TSV"
    elif ext == ".xlsx":
        pages, meta = _extract_xlsx(data)
        engine = "stdlib zip/xml"
        fmt = "XLSX"
    elif ext == ".pptx":
        pages, meta = _extract_pptx(data)
        engine = "stdlib zip/xml"
        fmt = "PPTX"
    else:
        text = _clean_text(_decode_text(data)[:MAX_CHARS])
        pages = [text]
        meta = {"totalPages": 1, "truncated": len(_decode_text(data)) > MAX_CHARS}
        engine = "stdlib text"
        fmt = "Text"
    chars = sum(len(p) for p in pages)
    if chars == 0:
        raise DocumentError("No readable text could be extracted. Scanned or image-only PDFs are not supported — upload a text-based document.")
    return {"pages": pages, "format": fmt, "engine": engine, "totalPages": meta.get("totalPages", len(pages)), "truncated": bool(meta.get("truncated")), "chars": chars}


# ---------------------------------------------------------------------------
# Classification
# ---------------------------------------------------------------------------
KIND_PATTERNS = [
    ("interim_report", "Interim / quarterly report", [r"\binterim\b", r"\bquarter(?:ly)?\b", r"three months ended", r"nine months ended", r"period ended", r"quarter ended"]),
    ("annual_report", "Annual report", [r"annual report", r"for the year ended", r"independent auditor'?s report", r"statement of financial position", r"consolidated statement of"]),
    ("prospectus", "Prospectus / offer document", [r"\bprospectus\b", r"offer for subscription", r"issue of shares", r"initial public offer"]),
    ("circular", "Shareholder circular", [r"circular to shareholders", r"extraordinary general meeting", r"rights issue", r"scheme of arrangement"]),
    ("research_note", "Third-party research / note", [r"equity research", r"target price", r"\brating\b.{0,20}(?:buy|sell|hold|outperform)", r"investment thesis"]),
]


def classify_document(pages: list[str], filename: str) -> dict:
    # Use the opening pages (covers, contents, early statements) and normalise filename separators.
    non_empty = [p for p in pages[:16] if p][:8]
    sample = " ".join(non_empty)[:48000].lower()
    fname = re.sub(r"[_\-]+", " ", (filename or "").lower())
    scores: dict[str, int] = {}
    signals: dict[str, list[str]] = {}
    for key, label, patterns in KIND_PATTERNS:
        hits = []
        for pat in patterns:
            if re.search(pat, sample, re.I) or re.search(pat, fname, re.I):
                hits.append(pat)
        scores[key] = len(hits)
        signals[key] = hits
    best_key, best_score = "other", 0
    for key, label, _ in KIND_PATTERNS:
        # Interim/quarterly reports often also say 'financial position'; prefer interim when clearly interim.
        if scores[key] > best_score:
            best_key, best_score = key, scores[key]
    if best_key == "annual_report" and scores.get("interim_report", 0) >= 3:
        best_key = "interim_report"
    if best_key == "annual_report" and scores.get("prospectus", 0) >= 2:
        best_key = "prospectus"
    label = next((lbl for k, lbl, _ in KIND_PATTERNS if k == best_key), "Other document")
    return {"kind": best_key, "label": label, "confidence": "high" if best_score >= 3 else ("medium" if best_score >= 2 else "low"), "signals": signals.get(best_key, [])}


def detect_ticker(pages: list[str], filename: str, ticker: str | None = None) -> tuple[str | None, str | None]:
    resolved = cse_data.resolve_ticker(ticker) if ticker else None
    if resolved:
        return resolved, "provided"
    hay = (filename + " " + " ".join(pages[:6]))[:80000]
    hay_upper = hay.upper()
    best = None
    for s in cse_data.stocks():
        code = (s.get("code") or s["ticker"].split(".")[0]).upper()
        if re.search(r"\b" + re.escape(code) + r"\b", hay_upper) or (code + ".N0000") in hay_upper:
            if best is None or len(code) > len(best[0]):
                best = (code, s)
    if best:
        return best[1]["ticker"], "auto-detected from ticker mention"
    low = hay.lower()
    names = []
    for s in cse_data.stocks():
        nm = (s.get("name") or "").lower()
        nm = re.sub(r"\bplc\b|\bltd\b|\blimited\b|\bcompany\b|\bco\.\b", "", nm).strip(" ,.")
        if len(nm) >= 6 and nm in low:
            names.append((len(nm), s["ticker"], s["name"]))
    if names:
        names.sort(reverse=True)
        return names[0][1], f"auto-detected from company name ({names[0][2]})"
    return None, None


# ---------------------------------------------------------------------------
# Candidate figures
# ---------------------------------------------------------------------------
NUMBER_RE = re.compile(r"\(?\s*-?\d[\d,]*(?:\.\d+)?\s*\)?")
PER_SHARE_KEYS = {"eps_basic", "dps", "nav_per_share"}

CANDIDATE_PATTERNS = [
    ("revenue", "Revenue / total income", r"^(?:total\s+)?(?:revenue|sales|turnover|total\s+income|total\s+operating\s+income)\b"),
    ("operating_profit", "Operating profit", r"^operating\s+profit\b"),
    ("pbt", "Profit before tax", r"^(?:profit|loss)\s+before\s+(?:income\s+)?tax(?:es)?\b"),
    ("tax", "Income tax expense", r"^(?:less\s*:?\s*)?(?:income\s+)?tax\s+expense\b"),
    ("profit", "Profit for the period", r"^(?:profit|loss)\s+for\s+the\s+(?:year|period)\b"),
    ("profit_attributable", "Profit attributable to owners", r"^(?:profit|loss)\s+attributable\s+to\s+(?:owners|equity\s+holders|parent)"),
    ("eps_basic", "Basic earnings per share", r"^basic\s+(?:earnings|eps)\b.*per\s+(?:ordinary\s+)?share|^basic\s+earnings\s+per\s+share"),
    ("dps", "Dividend per share", r"^(?:final\s+|interim\s+|proposed\s+)?dividend\s+per\s+(?:ordinary\s+)?share\b"),
    ("total_assets", "Total assets", r"^total\s+assets\b"),
    ("total_equity", "Total equity", r"^total\s+equity\b(?!\s+and\s+liabilities)"),
    ("cash", "Cash and cash equivalents", r"^cash\s+and\s+cash\s+equivalents\s+at\s+(?:the\s+)?(?:end|year)|^cash\s+and\s+cash\s+equivalents\s*$"),
    ("borrowings", "Borrowings", r"^(?:total\s+)?(?:interest[- ]bearing\s+)?(?:loans?\s+and\s+borrowings?|borrowings?|debt\s+securities)\b"),
    ("cfo", "Net cash from operating activities", r"^net\s+cash\s+(?:flows?\s+)?(?:generated\s+from|inflow\s+from|provided\s+by|from|used\s+in|generated\s+from\s*/\s*\(used\s+in\))\s*(?:/\(used in\))?\s*operating\s+activities|^net\s+cash\s+.*operating\s+activities"),
    ("capex", "Capital expenditure", r"^(?:purchase(?:s)?\s+(?:and\s+construction\s+of\s+|of\s+)?|additions?\s+(?:to\s+)?|investment\s+in\s+)?(?:property,\s*plant\s*(?:&|and)\s*equipment|capital\s+expenditure)\b"),
    ("dividends_paid", "Dividends paid", r"^dividends?\s+(?:paid|paid\s+to\s+equity\s+holders|paid\s+to\s+non[- ]controlling)\b"),
]
CAPEX_REQUIRED = re.compile(r"purchase|additions?|capital\s+expenditure|investment\s+in", re.I)

UNIT_PATTERNS = [
    (r"rs\.?\s*[\u2019'`]?\s*000\b|rupees?\s+(?:thousand|'000|\u2019000)|rs\.?\s*thousands?\b|rupees\s+thousands|sri\s+lanka\s+rupees\s+thousands", 1000.0, "Rs '000"),
    (r"rs\.?\s*(?:mn|millions?|million)\b|rupees?\s+in\s+millions?", 1e6, "Rs million"),
    (r"rs\.?\s*(?:bn|billions?|billion)\b|rupees?\s+in\s+billions?", 1e9, "Rs billion"),
    (r"usd\s*[\u2019'`]?\s*000|us\$\s*[\u2019'`]?\s*000|usd\s+thousands?", 1000.0, "USD '000"),
    (r"us\$\s*(?:mn|millions?|million)|usd\s+(?:millions?|mn)", 1e6, "USD million"),
    (r"us\$\s*(?:bn|billions?|billion)|usd\s+(?:billions?|bn)", 1e9, "USD billion"),
]

STATEMENT_KEYS = {
    "revenue": "income", "operating_profit": "income", "pbt": "income", "tax": "income", "profit": "income",
    "profit_attributable": "income", "eps_basic": "income", "dps": "income",
    "total_assets": "sofp", "total_equity": "sofp", "cash": "sofp", "borrowings": "sofp",
    "cfo": "cashflow", "capex": "cashflow", "dividends_paid": "cashflow",
}
STATEMENT_PATTERNS = {
    "income": re.compile(r"statement\s+of\s+(?:comprehensive\s+)?income|income\s+statement|statement\s+of\s+profit\s+or\s+loss", re.I),
    "sofp": re.compile(r"statement\s+of\s+financial\s+position|balance\s+sheet", re.I),
    "cashflow": re.compile(r"statement\s+of\s+cash\s+flows?|cash\s+flow\s+statement", re.I),
    "summary": re.compile(r"financial\s+highlights|five[- ]year|five\s+year\s+(?:summary|review)|financial\s+summary", re.I),
}


def _parse_number(token: str):
    t = token.strip()
    neg = t.startswith("(") or t.startswith("-")
    t = t.strip("()").replace(",", "").replace(" ", "").lstrip("-")
    if not t:
        return None
    try:
        val = float(t)
    except ValueError:
        return None
    return -val if neg else val


def _detect_unit(context: str, key: str) -> dict:
    if key in PER_SHARE_KEYS:
        if re.search(r"\b(?:usd|us\$)\b.{0,20}per\s+share|per\s+share.{0,20}(?:usd|us\$)", context, re.I):
            return {"multiplier": 1.0, "evidence": "per share, USD", "currency": "USD", "label": "USD per share"}
        return {"multiplier": 1.0, "evidence": "per-share amount (Rs)", "currency": "LKR", "label": "Rs per share"}
    low = context.lower()
    for pat, mult, label in UNIT_PATTERNS:
        if re.search(pat, low, re.I):
            cur = "USD" if label.startswith("USD") else "LKR"
            return {"multiplier": mult, "evidence": label, "currency": cur, "label": label}
    if re.search(r"\busd\b|us\$|u\.s\.\s*dollars?", low):
        return {"multiplier": None, "evidence": "USD mentioned near line, scale unclear", "currency": "USD", "label": "USD (scale unclear)"}
    return {"multiplier": None, "evidence": "No unit/scale detected on the page or near the matched line", "currency": "LKR", "label": "units not detected"}


def _sig_digits(v: float) -> int:
    try:
        s = f"{abs(v):.6f}".rstrip("0").rstrip(".")
        digits = s.replace(".", "").lstrip("0").rstrip("0")
        return len(digits)
    except Exception:
        return 0


def extract_candidates(pages: list[str], preferred_multiplier: float | None = None) -> list[dict]:
    """Detect candidate line items, preferring financial-statement pages that match
    the verified reporting unit over highlights/summary tables."""
    compiled = [(key, label, re.compile(pat, re.I)) for key, label, pat in CANDIDATE_PATTERNS]
    page_flags = []
    for page in pages:
        head = page[:2200]
        flags = {k: bool(rx.search(head)) for k, rx in STATEMENT_PATTERNS.items()}
        page_flags.append(flags)
    occ: dict[str, list[dict]] = {key: [] for key, _, _ in compiled}
    for pidx, page in enumerate(pages):
        if not page:
            continue
        flags = page_flags[pidx]
        # Page-level unit evidence from header and footer
        page_ctx = page[:2600] + "\n" + page[-1200:]
        page_offset = 0
        lines = page.splitlines()
        for raw_line in lines:
            line = raw_line.strip()
            clean = re.sub(r"^[\s\u2022\u2013\u2014\-•\d.)]+", "", line).strip()
            if len(clean) < 4 or len(clean) > 220:
                page_offset += len(raw_line) + 1
                continue
            for key, label, rx in compiled:
                if len(occ[key]) >= 5:
                    continue
                m = rx.search(clean)
                if not m:
                    continue
                if key == "capex" and not CAPEX_REQUIRED.search(clean):
                    continue
                rest = clean[m.end():]
                nums = NUMBER_RE.findall(rest[:170])
                parsed = []
                for tok in nums:
                    val = _parse_number(tok)
                    if val is not None:
                        parsed.append((val, tok))
                if not parsed:
                    continue
                chosen_idx = 0
                # Skip a small note-reference token when followed by a materially larger figure.
                if key not in PER_SHARE_KEYS and len(parsed) > 1 and abs(parsed[0][0]) < 100 and "." not in parsed[0][1] and re.match(r"^[\s:.)]*\d{1,2}\b", rest):
                    if abs(parsed[1][0]) > abs(parsed[0][0]) * 5:
                        chosen_idx = 1
                raw_val = parsed[chosen_idx][0]
                prior = None
                if len(parsed) > chosen_idx + 1:
                    cand_prior = parsed[chosen_idx + 1][0]
                    if raw_val == 0 or cand_prior == 0 or (0.05 <= abs(cand_prior) / max(abs(raw_val), 1e-9) <= 20) or abs(raw_val) < 100:
                        prior = cand_prior
                window = page[max(0, page_offset - 320): min(len(page), page_offset + 520)]
                unit = _detect_unit(page_ctx, key)
                if unit["multiplier"] is None or unit["evidence"].startswith("No unit"):
                    unit = _detect_unit(window, key)
                # For per-share keys keep the per-share unit even if page mention is '000.
                normalized = (raw_val * unit["multiplier"]) if unit["multiplier"] is not None else None
                stmt = STATEMENT_KEYS.get(key)
                score = 0.0
                if preferred_multiplier is not None and key not in PER_SHARE_KEYS and unit["multiplier"] is not None and unit["currency"] == "LKR":
                    try:
                        score += 12.0 if abs(float(unit["multiplier"]) - float(preferred_multiplier)) < 1e-6 else -4.0
                    except (TypeError, ValueError):
                        pass
                if stmt and flags.get(stmt):
                    score += 4.0
                if flags.get("summary"):
                    score -= 3.0
                score += min(3.0, _sig_digits(raw_val) * 0.35)
                if re.match(r"^[\s:]*(?:Rs\.?|US\$|\$)?\s*[\(\-]?\d", rest):
                    score += 0.5
                occ[key].append({
                    "key": key, "label": label, "raw": raw_val, "priorRaw": prior,
                    "multiplier": unit["multiplier"], "unit": unit["label"], "unitEvidence": unit["evidence"],
                    "currency": unit["currency"], "normalized": normalized,
                    "page": pidx + 1, "line": line[:220], "score": score, "order": len(occ[key]),
                    "verified": False, "labelType": "reported (uploaded document, unvalidated)",
                })
            page_offset += len(raw_line) + 1
    out = []
    for key, label, _ in compiled:
        items = occ.get(key) or []
        if not items:
            continue
        items.sort(key=lambda c: (-c["score"], c["page"], c["order"]))
        best = dict(items[0])
        best.pop("score", None)
        best.pop("order", None)
        normalized = best["normalized"]
        best["displayValue"] = normalized if normalized is not None else best["raw"]
        best["display"] = (f"{normalized:,.2f}" if normalized is not None else f"{best['raw']:,.2f} (units unverified)")
        if len(items) > 1:
            best["otherOccurrences"] = [{"raw": x["raw"], "unit": x["unit"], "page": x["page"]} for x in items[1:4]]
        out.append(best)
    out.sort(key=lambda c: c["page"])
    return out


def compare_with_verified(candidates: list[dict], ticker: str | None) -> tuple[list[dict], dict]:
    comparisons = []
    company = F.get_company(ticker) if ticker else None
    if not company:
        return comparisons, {"available": False, "note": "No verified fundamentals are available for comparison." if not ticker else f"No verified fundamentals extracted yet for {ticker}."}
    facts = company.get("facts") or {}
    verified_unit = (company.get("unit") or {}).get("multiplier")
    for c in candidates:
        fact = facts.get(c["key"])
        if not fact:
            comparisons.append({
                "key": c["key"], "label": c["label"], "status": "no_verified_reference",
                "uploaded": c["displayValue"], "uploadedUnit": c["unit"], "verified": None,
                "note": "No verified value for this line item in the CSE annual-report extraction — nothing to compare.",
            })
            continue
        verified_val = fact.get("value")
        if verified_val is None:
            comparisons.append({"key": c["key"], "label": c["label"], "status": "no_verified_reference", "uploaded": c["displayValue"], "verified": None, "note": "Verified value unavailable."})
            continue
        if c["key"] not in PER_SHARE_KEYS:
            expected = verified_unit
            if c["currency"] != "LKR":
                comparisons.append({
                    "key": c["key"], "label": c["label"], "status": "not_comparable",
                    "uploaded": c["raw"], "uploadedUnit": c["unit"], "verified": verified_val,
                    "verifiedUnit": (company.get("unit") or {}).get("evidence") or "reporting unit",
                    "note": "Currency mismatch (uploaded figure appears to be in USD) — not compared numerically. Both values are preserved.",
                })
                continue
            if c["multiplier"] is None or expected is None:
                comparisons.append({
                    "key": c["key"], "label": c["label"], "status": "not_comparable",
                    "uploaded": c["raw"], "uploadedUnit": c["unit"], "verified": verified_val,
                    "verifiedUnit": (company.get("unit") or {}).get("evidence") or "unknown",
                    "note": "Scale/units could not be established for the uploaded figure — not compared numerically. Both values are preserved.",
                })
                continue
            if abs(c["multiplier"] - float(expected)) > max(1.0, abs(float(expected)) * 1e-6):
                comparisons.append({
                    "key": c["key"], "label": c["label"], "status": "not_comparable",
                    "uploaded": c["raw"], "uploadedUnit": c["unit"], "verified": verified_val,
                    "verifiedUnit": (company.get("unit") or {}).get("evidence") or "reporting unit",
                    "note": f"Unit mismatch: uploaded {c['unit']} vs verified {(company.get('unit') or {}).get('evidence') or 'reporting unit'}. Convert the scale or compare manually.",
                })
                continue
        up_val = c["normalized"] if c["normalized"] is not None else c["raw"]
        denom = abs(verified_val) if abs(verified_val) > 1e-9 else 1.0
        diff_pct = (up_val - verified_val) / denom
        tolerance = 0.02 if c["key"] not in PER_SHARE_KEYS else max(0.02, 0.005 / max(abs(verified_val), 1e-9))
        sign_note = ""
        # Cash-flow outflows are often printed in brackets; compare magnitude when only the sign differs.
        if c["key"] in ("capex", "dividends_paid", "tax") and abs(diff_pct) > tolerance and up_val != 0 and verified_val != 0 and (up_val < 0) != (verified_val < 0):
            mag_diff = (abs(up_val) - abs(verified_val)) / abs(verified_val)
            if abs(mag_diff) <= tolerance:
                diff_pct = mag_diff
                sign_note = " Matches in magnitude; the uploaded statement shows the outflow in brackets (sign convention only)."
        if abs(diff_pct) <= tolerance:
            status = "match"
            note = f"Within +/-{tolerance * 100:.0f}% of the verified value." + sign_note
        else:
            status = "conflict"
            note = "Different period, restated figure, definition or extraction difference. Both values are preserved and the verified fundamental is NOT overwritten. Check the cited page and period."
        comparisons.append({
            "key": c["key"], "label": c["label"], "status": status,
            "uploaded": up_val, "uploadedRaw": c["raw"], "uploadedUnit": c["unit"], "uploadedPage": c["page"],
            "verified": verified_val, "verifiedPage": fact.get("page"), "verifiedPeriod": "current year in verified annual report",
            "differencePct": diff_pct, "note": note,
        })
    return comparisons, {
        "available": True, "ticker": ticker, "companyName": company.get("name"),
        "reportTitle": (company.get("report") or {}).get("title"), "reportUrl": (company.get("report") or {}).get("url"),
        "validationStatus": (company.get("validation") or {}).get("status"),
        "matches": sum(1 for x in comparisons if x["status"] == "match"),
        "conflicts": sum(1 for x in comparisons if x["status"] == "conflict"),
        "notComparable": sum(1 for x in comparisons if x["status"] in ("not_comparable", "no_verified_reference")),
        "note": "Uploaded figures never modify verified fundamentals. Conflicts are preserved with both values and page references.",
    }


# ---------------------------------------------------------------------------
# Risk / disclosure scanner
# ---------------------------------------------------------------------------
RISK_CATEGORIES = [
    ("going_concern", "Going concern", "high", r"going\s+concern"),
    ("audit_qualification", "Audit qualification / modified opinion", "high", r"\b(?:qualified|adverse)\s+opinion\b|disclaimer\s+of\s+opinion|basis\s+for\s+qualified"),
    ("fraud_irregularity", "Fraud / irregularity", "high", r"\bfraud\b|irregularit(?:y|ies)|misappropriat"),
    ("default_covenant", "Default / covenant breach", "high", r"default\s+on|payment\s+default|covenant\s+breach|event\s+of\s+default"),
    ("material_uncertainty", "Material uncertainty", "medium", r"material\s+uncertaint"),
    ("emphasis_of_matter", "Emphasis of matter", "medium", r"emphasis\s+of\s+matter"),
    ("litigation", "Litigation / legal claims", "medium", r"litigation|legal\s+proceedings|pending\s+litigation|court\s+case"),
    ("related_party", "Related-party transactions", "medium", r"related\s+part(?:y|ies)"),
    ("restatement", "Restatement / prior-period adjustment", "medium", r"restat(?:ed|ement)|prior[- ]year\s+adjustment|reclassif"),
    ("impairment", "Impairment", "medium", r"\bimpairment\b"),
    ("contingent_liability", "Contingent liabilities / guarantees", "medium", r"contingent\s+liabilit|corporate\s+guarantee"),
    ("tax_dispute", "Tax assessment / penalty", "medium", r"tax\s+assessment|penalt(?:y|ies)|surcharge"),
    ("subsequent_events", "Subsequent events", "info", r"subsequent\s+events?"),
]


def scan_risks(pages: list[str]) -> list[dict]:
    out = []
    for key, label, severity, pat in RISK_CATEGORIES:
        rx = re.compile(pat, re.I)
        hits = []
        total = 0
        for pidx, page in enumerate(pages):
            if not page:
                continue
            for m in rx.finditer(page):
                total += 1
                if len(hits) < MAX_SNIPPETS_PER_CATEGORY:
                    start = max(0, m.start() - 70)
                    end = min(len(page), m.end() + 110)
                    snippet = re.sub(r"\s+", " ", page[start:end]).strip()
                    hits.append({"term": m.group(0), "page": pidx + 1, "snippet": snippet})
        if total:
            out.append({"category": key, "label": label, "severity": severity, "hits": total, "snippets": hits,
                        "labelType": "inference (keyword match — review context)"})
    out.sort(key=lambda x: ({"high": 0, "medium": 1, "info": 2}.get(x["severity"], 3), -x["hits"]))
    return out


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------
def analyse_document(filename: str, data: bytes, ticker: str | None = None) -> dict:
    extracted = extract_text(filename, data)
    pages = extracted["pages"]
    classification = classify_document(pages, filename)
    resolved, detection = detect_ticker(pages, filename, ticker)
    company = F.get_company(resolved) if resolved else None
    preferred_multiplier = None
    if company:
        preferred_multiplier = (company.get("unit") or {}).get("multiplier")
    candidates = extract_candidates(pages, preferred_multiplier=preferred_multiplier)
    comparisons, comparison_summary = compare_with_verified(candidates, resolved)
    risks = scan_risks(pages)
    linked = cse_data.get_stock(resolved) if resolved else None
    linked_info = None
    if linked:
        linked_info = {
            "ticker": linked["ticker"], "code": linked.get("code"), "name": linked.get("name"),
            "sector": linked.get("sector"), "price": linked.get("price"),
            "hasVerifiedFundamentals": bool(company),
            "verifiedReportTitle": (company.get("report") or {}).get("title") if company else None,
            "tickerSource": detection,
        }
    total_text = "\n".join(pages)
    words = len(re.findall(r"[A-Za-z]{2,}", total_text))
    numbers = len(NUMBER_RE.findall(total_text))
    high_risks = [r for r in risks if r["severity"] == "high"]
    summary = [
        f"Classified as {classification['label']} ({classification['confidence']} confidence) with {extracted['totalPages']} page(s); {extracted['chars']:,} characters of text extracted using {extracted['engine']}.",
        f"{len(candidates)} common financial line item(s) were detected as candidate figures. These are unvalidated extractions from the uploaded document and never overwrite verified fundamentals.",
    ]
    if comparison_summary.get("available"):
        summary.append(
            f"Compared with verified fundamentals for {resolved}: {comparison_summary['matches']} match(es), {comparison_summary['conflicts']} conflict(s), {comparison_summary['notComparable']} not comparable. Both values are preserved for any conflict."
        )
    else:
        summary.append(comparison_summary.get("note"))
    if risks:
        summary.append(f"Keyword scan matched {len(risks)} disclosure categories, including {len(high_risks)} high-severity category(ies). Keyword matches can be audit boilerplate and are inferences - read the cited context.")
    else:
        summary.append("No risk keywords from the scanner's list were found. This is not a clean bill of health - it only means the listed terms did not match.")
    if classification["kind"] == "research_note":
        summary.append("This appears to be a third-party research note: estimates, ratings and target prices inside it are the author's opinions, not reported facts.")
    if classification["kind"] in ("annual_report", "interim_report") and resolved:
        summary.append(f"Document period/figures may differ from the latest annual report in the verified store ({comparison_summary.get('reportTitle') if comparison_summary.get('reportTitle') else 'see linked report'}). Conflicts are preserved, never overwritten.")
    return {
        "generatedAt": datetime.now(timezone.utc).isoformat(),
        "filename": Path(filename or "document").name[:180],
        "format": extracted["format"], "engine": extracted["engine"],
        "totalPages": extracted["totalPages"], "extractedPages": len(pages), "truncated": extracted["truncated"],
        "chars": extracted["chars"], "words": words, "numbers": numbers,
        "classification": classification,
        "ticker": resolved, "linked": linked_info,
        "candidates": candidates,
        "comparisons": comparisons, "comparisonSummary": comparison_summary,
        "risks": risks,
        "summary": summary,
        "stats": {"candidateCount": len(candidates), "comparisonCount": len(comparisons), "riskCategoryCount": len(risks), "highRiskCount": len(high_risks)},
        "limitations": [
            "Scanned/image-only PDFs and complex tables may lose figures in text extraction.",
            "Candidate line items are automated pattern detections - read the quoted line and cited page before relying on a number.",
            "Keyword hits can be boilerplate audit or accounting-policy language; review context. This is not a substitute for reading the filing.",
        ],
        "note": "Document analysis is an automated reading aid. Verified fundamentals in CSE Alpha are not modified by uploads.",
    }
