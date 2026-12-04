
import argparse
import json
import re
import statistics
import sys

import pymupdf 


class ExtractError(Exception):
    """Wrong page number, exercise heading not found, etc. Message is safe to show to the user."""

# --------------------------------------------------------------------------- fonts / symbols
MATH_FONTS = ("Euclid", "SymbolMT", "Symbol", "MTExtra", "MTSymbol")
UPRIGHT_MATH_FONTS = ("Euclid", "Euclid-Bold")          # non-italic Euclid -> words become \text{}

SYMBOL_MAP = {
    "−": "-", "–": "-", "×": r"\times ", "÷": r"\div ", "±": r"\pm ", "∓": r"\mp ",
    "∈": r"\in ", "∉": r"\notin ", "≥": r"\geq ", "≤": r"\leq ", "≠": r"\neq ",
    "≈": r"\approx ", "∞": r"\infty ", "→": r"\to ", "⇒": r"\Rightarrow ",
    "∪": r"\cup ", "∩": r"\cap ", "⊂": r"\subset ", "⊆": r"\subseteq ", "∅": r"\emptyset ",
    "…": r"\ldots ", "·": r"\cdot ", "°": r"^{\circ}", "√": r"\sqrt ", "π": r"\pi ",
    "θ": r"\theta ", "α": r"\alpha ", "β": r"\beta ", "γ": r"\gamma ", "Δ": r"\Delta ",
    "∑": r"\sum ", "′": "'", "{": r"\{", "}": r"\}",
}
# glyphs whose meaning depends on the font
FONT_SYMBOL_MAP = {
    ("EuclidExtra", "\uf0a5"): r"\mathbb{N}",
    ("EuclidExtra", "\uf0a2"): r"\mathbb{Z}",
    ("EuclidExtra", "\uf0a1"): r"\mathbb{R}",
    ("EuclidExtra", "\uf0a3"): r"\mathbb{Q}",
    ("EuclidExtra", "\uf04c"): r"\cdots ",
    ("SymbolMT", "Î"): r"\in ", ("SymbolMT", "Ï"): r"\notin ", ("SymbolMT", "³"): r"\geq ",
    ("SymbolMT", "£"): r"\leq ", ("SymbolMT", "´"): r"\times ", ("SymbolMT", "-"): "-",
    ("SymbolMT", "¹"): r"\neq ", ("SymbolMT", "¥"): r"\infty ", ("SymbolMT", "p"): r"\pi ",
}
BRACE_TOP, BRACE_MID, BRACE_BOT, BRACE_EXT = "\uf8f1", "\uf8f2", "\uf8f3", "\uf8f4"
BRACE_GLYPHS = {BRACE_TOP, BRACE_MID, BRACE_BOT, BRACE_EXT}

ROMAN = r"(?:viii|vii|iii|vi|iv|ix|ii|v|x|i)"

# NOISE = re.compile(
#     r"(\.indd|Standard Mathematics|Numbers and Sequences|ஆம் வகுப்பு|எண்களும்|^\s*\d{1,3}\s*$)"
# )
# EXERCISE_HEAD = re.compile(r"^\s*(Exercise|பயிற்சி)\s+(\d+\.\d+)")
# SECTION_HEAD = re.compile(r"^\s*\d+\.\d+(\.\d+)?\s+\D")      # "2.8 Series", "2.8 தொடர்கள்"
# QUESTION_START = re.compile(r"^\s*(\d{1,2})\.\s+(.*)")       # "10. In a theatre..."

# MAX_PAGES = 6  # safety limit for one exercise


def exercise_lines(pdf_path, start_page, exercise_no):
    """Collect lines from the exercise heading up to the next exercise/section,
    crossing as many pages as needed."""
    doc = pymupdf.open(pdf_path)
    lines, inside = [], False
    for pno in range(start_page - 1, min(start_page - 1 + MAX_PAGES, len(doc))):
        for line in doc[pno].get_text("text").splitlines():
            if NOISE.search(line):
                continue
            head = EXERCISE_HEAD.match(line)
            if head:
                if inside:                      # next exercise begins -> stop
                    return lines
                inside = head.group(2) == exercise_no
                continue
            if inside and SECTION_HEAD.match(line) and not QUESTION_START.match(line):
                return lines                    # "2.8 Series" -> stop
            if inside:
                lines.append(line)
    return lines


def split_questions(lines):
    """Group lines into {question_no: text}."""
    qs, current = {}, None
    for line in lines:
        m = QUESTION_START.match(line)
        if m and (current is None or int(m.group(1)) == current + 1):
            current = int(m.group(1))
            qs[current] = m.group(2).strip()
        elif current is not None:
            qs[current] += " " + line.strip()
    return qs


# def extract_exercise(en_pdf, en_page, ta_pdf, ta_page, exercise_no):
#     en = split_questions(exercise_lines(en_pdf, en_page, exercise_no))
#     ta = split_questions(exercise_lines(ta_pdf, ta_page, exercise_no))

#     all_nos = sorted(set(en) | set(ta))          # union, not intersection
#     questions, warnings = [], []
#     for n in all_nos:
#         if n not in en: warnings.append(f"Q{n}: English missing")
#         if n not in ta: warnings.append(f"Q{n}: Tamil missing")
#         questions.append({"sort_order": n, "exercise_no": exercise_no,
#                           "en": en.get(n, ""), "ta": ta.get(n, "")})

#     # numbering must run 1..N without gaps
#     expected = list(range(1, max(all_nos, default=0) + 1))
#     if all_nos != expected:
#         warnings.append(f"Gaps in numbering: found {all_nos}")
#     return {"questions": questions, "warnings": warnings}

def is_tamil(ch):
    return "\u0B80" <= ch <= "\u0BFF"


def is_math_font(font):
    base = font.split("+")[-1]
    return base.startswith(MATH_FONTS)


def base_font(font):
    return font.split("+")[-1]


# --------------------------------------------------------------------------- units
class Unit:
    """One positioned piece: a text word, a single maths glyph, or a built atom (fraction/cases)."""
    __slots__ = ("x0", "x1", "y0", "y1", "base", "size", "kind", "text", "font",
                 "join_prev", "join_next", "space_prev", "space_next")

    def __init__(self, x0, x1, y0, y1, base, size, kind, text, font=""):
        self.x0, self.x1, self.y0, self.y1 = x0, x1, y0, y1
        self.base, self.size, self.kind, self.text, self.font = base, size, kind, text, font
        self.join_prev = self.join_next = False      # Tamil word cut into two PDF spans
        self.space_prev = self.space_next = False    # PDF has a real space character there

    @property
    def xc(self):
        return (self.x0 + self.x1) / 2

    def __repr__(self):
        return f"<{self.kind} {self.text!r} x={self.x0:.1f} b={self.base:.1f} s={self.size:.1f}>"


def clean_tamil_chars(chars):
    """Remove TAU font ghost glyphs. chars = rawdict char dicts of ONE span, in logical order."""
    out = []
    for c in chars:
        ch = c["c"]
        if ch == "\ufffd":
            continue
        if out and is_tamil(ch) and out[-1]["c"] == ch:
            prev = out[-1]
            zero_now = c["bbox"][2] - c["bbox"][0] < 0.05
            zero_prev = prev["bbox"][2] - prev["bbox"][0] < 0.05
            if zero_now or zero_prev:
                if zero_prev and not zero_now:      # keep the one that has real width
                    out[-1] = dict(c)
                continue
        out.append(c)
    return out


def page_units(page):
    """All units of a page (headers/footers removed)."""
    H = page.rect.height
    units = []
    for block in page.get_text("rawdict")["blocks"]:
        for line in block.get("lines", []):
            for span in line["spans"]:
                font, size = span["font"], span["size"]
                base = span["origin"][1]
                if base < 0.045 * H or base > 0.90 * H:          # running header / footer
                    continue
                raw = span["chars"]
                raw_txt = "".join(c["c"] for c in raw).rstrip()
                # InDesign cut a Tamil word here: part 1 ends with doubled pulli (்்),
                # part 2 starts with a doubled consonant whose copy has zero width (பப, டட)
                ends_cut = bool(re.search("்்[க-ஹ]?$", raw_txt))
                tail = [c for c in raw if not c["c"].isspace()][-2:]
                if (not raw[-1]["c"].isspace() and len(tail) == 2 and is_tamil(tail[1]["c"])
                        and tail[0]["c"] == tail[1]["c"] and tail[1]["bbox"][2] - tail[1]["bbox"][0] < 0.05):
                    ends_cut = True                    # "எனன|வும்" -> "எனவும்"
                starts_cut = (len(raw) > 1 and is_tamil(raw[0]["c"]) and raw[0]["c"] == raw[1]["c"]
                              and raw[1]["bbox"][2] - raw[1]["bbox"][0] < 0.05)
                n_before = len(units)
                chars = clean_tamil_chars(raw)
                if not chars:
                    continue
                if is_math_font(font):
                    # every maths glyph is its own unit (MathType writes them out of order)
                    for c in chars:
                        ch = c["c"]
                        if ch.isspace():
                            continue
                        x0, y0, x1, y1 = c["bbox"]
                        units.append(Unit(x0, x1, y0, y1, c["origin"][1], size, "math", ch, font))
                else:
                    # text: keep logical order, split into words at whitespace
                    word = []

                    def flush():
                        if word:
                            t = "".join(w["c"] for w in word)
                            x0 = min(w["bbox"][0] for w in word)
                            x1 = max(w["bbox"][2] for w in word)
                            y0 = min(w["bbox"][1] for w in word)
                            y1 = max(w["bbox"][3] for w in word)
                            units.append(Unit(x0, x1, y0, y1, base, size, "text", t, font))
                            word.clear()

                    for c in chars:
                        if c["c"].isspace():
                            flush()
                        else:
                            word.append(c)
                    flush()
                    if len(units) > n_before:
                        full = "".join(c["c"] for c in raw)
                        words = units[n_before:]
                        for w in words[1:]:
                            w.space_prev = True                  # space inside the span
                        words[0].space_prev = full[:1].isspace()
                        words[-1].space_next = full[-1:].isspace()
                        words[0].join_prev = starts_cut
                        words[-1].join_next = ends_cut
    return units


# --------------------------------------------------------------------------- latex building
def math_token(u):
    """LaTeX for one maths glyph."""
    key = (base_font(u.font).replace("-Bold", "").replace("-Italic", ""), u.text)
    if key in FONT_SYMBOL_MAP:
        return FONT_SYMBOL_MAP[key]
    if (base_font(u.font), u.text) in FONT_SYMBOL_MAP:
        return FONT_SYMBOL_MAP[(base_font(u.font), u.text)]
    return SYMBOL_MAP.get(u.text, u.text)


def split_rows(units, tol=3.5):
    """Cluster units into rows by baseline. Small glyphs (sup/sub) join the nearest big row."""
    if not units:
        return []
    big_size = max(u.size for u in units)
    big = sorted([u for u in units if u.size >= 0.72 * big_size or u.kind == "atom"], key=lambda u: u.base)
    small = [u for u in units if u not in big]
    rows = []
    for u in big:
        if rows and abs(u.base - rows[-1]["base"]) <= tol:
            rows[-1]["units"].append(u)
            rows[-1]["base"] = statistics.median(x.base for x in rows[-1]["units"])
        else:
            rows.append({"base": u.base, "units": [u]})
    for u in small:
        best = min(rows, key=lambda r: abs(r["base"] - u.base), default=None)
        if best is not None and abs(best["base"] - u.base) <= 8:
            best["units"].append(u)
        else:
            rows.append({"base": u.base, "units": [u]})
    rows.sort(key=lambda r: r["base"])
    return rows


def build_row(units, as_math=False):
    """
    Build mixed text/LaTeX for units that sit on ONE baseline.
    as_math=True  -> return pure LaTeX (used inside fractions, cases, scripts).
    as_math=False -> return text with $...$ around maths runs.
    """
    if not units:
        return ""
    units = sorted(units, key=lambda u: u.x0)       # Python sort is stable
    bigs = [u for u in units if u.kind == "atom" or u.size >= 0.8 * max(x.size for x in units)]
    L = statistics.median(u.base for u in bigs)
    S = max(u.size for u in bigs)

    # 1. attach scripts to their base
    items = []          # dicts: kind, unit(s), sup, sub
    for u in units:
        small = u.kind != "atom" and u.size < 0.8 * S
        role = "base"
        if small and u.base < L - 1.0:
            role = "sup"
        elif small and u.base > L + 1.0:
            role = "sub"
        if role == "base" or not items:
            items.append({"u": u, "sup": [], "sub": [], "x1": u.x1})
        else:
            items[-1][role].append(u)
            items[-1]["x1"] = max(items[-1]["x1"], u.x1)

    # 2. render each item. type: "m" = maths, "x" = text word, "w" = upright Euclid letter
    pieces = []
    for it in items:
        u = it["u"]
        if u.kind == "atom":
            t, s = "m", u.text
        elif u.kind == "math":
            if base_font(u.font) in UPRIGHT_MATH_FONTS and u.text.isalpha() and len(u.text) == 1:
                t, s = "w", u.text
            else:
                t, s = "m", math_token(u)
        else:
            t, s = "x", u.text
        if it["sup"] or it["sub"]:
            s = s if t != "x" else r"\text{" + s + "}"
            if it["sub"]:
                s += "_{" + build_row(it["sub"], as_math=True) + "}"
            if it["sup"]:
                s += "^{" + build_row(it["sup"], as_math=True) + "}"
            t = "m"
        pieces.append({"t": t, "s": s, "x0": u.x0, "x1": it["x1"], "size": u.size,
                       "jp": u.join_prev, "jn": u.join_next, "sp": u.space_prev, "sn": u.space_next})

    # 3. upright Euclid letters -> words ("is", "even", "and"). Words become text, single letters stay maths.
    merged = []
    for p in pieces:
        prev = merged[-1] if merged else None
        if p["t"] == "w" and prev and prev["t"] == "w" and p["x0"] - prev["x1"] < 0.25 * p["size"]:
            prev["s"] += p["s"]
            prev["x1"] = p["x1"]
        else:
            merged.append(dict(p))
    for p in merged:
        if p["t"] == "w":
            p["t"] = "x" if len(p["s"]) > 1 else "m"

    def gap(a, b):
        return b["x0"] - a["x1"]

    # 4. join consecutive text words (space only where the PDF shows a real gap:
    #    Tamil words are often cut into two spans with no gap between them)
    groups = []
    for p in merged:
        g = groups[-1] if groups else None
        if g and g["t"] == p["t"] == "x":
            if g["sn"] or p["sp"]:
                space = True                              # real space character in the PDF
            elif g["jn"] or p["jp"]:
                space = False                             # one Tamil word cut into two spans
            else:
                space = gap(g, p) > 0.12 * p["size"]
            g["s"] += (" " if space else "") + p["s"]
            g["x1"] = p["x1"]
            g["jn"], g["sn"] = p["jn"], p["sn"]
        elif g and g["t"] == p["t"] == "m":
            g["s"] += p["s"]
            g["x1"] = p["x1"]
        else:
            groups.append(dict(p))

    if as_math:
        out = []
        for i, g in enumerate(groups):
            s = g["s"] if g["t"] == "m" else r"\text{" + g["s"] + "}"
            if i and gap(groups[i - 1], g) > 0.15 * g["size"]:
                out.append(r"\ ")
            out.append(s)
        return tidy_latex("".join(out))

    out = []
    for i, g in enumerate(groups):
        if g["t"] == "m":
            body = tidy_latex(g["s"])
            lead = re.match(r"^[,;.]+", body)                 # punctuation belongs to the text
            lead = lead.group(0) if lead else ""
            body = body[len(lead):]
            plain = re.fullmatch(r"[\d\s,.\-]*(\\ldots)?[\d\s,.\-]*", body)
            seg = lead + (body.replace(r"\ldots", "…") if plain else (f"${body}$" if body else ""))
        else:
            seg = g["s"]
        if i and gap(groups[i - 1], g) > 0.12 * g["size"] and not seg.startswith((",", ";", ".")):
            out.append(" ")
        out.append(seg)
    return "".join(out)


def tidy_latex(s):
    s = re.sub(r"\\([a-zA-Z]+) (?=[^a-zA-Z])", r"\\\1", s)    # "\times (" -> "\times("
    s = re.sub(r"([,;])\}", r"}\1", s)                         # "a_{n-2,}" -> "a_{n-2},"
    s = re.sub(r" {2,}", " ", s)
    return s.strip()


def build_block(units, as_math=False, joiner=" "):
    return joiner.join(build_row(r["units"], as_math) for r in split_rows(units))


# --------------------------------------------------------------------------- structure: fractions, cases
def fraction_bars(page):
    bars = []
    for d in page.get_drawings():
        # A path that contains curves is a decoration (e.g. the rounded banner
        # behind "பயிற்சி 2.6"). Its straight top/bottom edges are NOT fraction bars.
        if any(item[0] in ("c", "qu") for item in d["items"]):
            continue
        for item in d["items"]:
            if item[0] == "l":
                p1, p2 = item[1], item[2]
                if abs(p1.y - p2.y) < 0.6 and abs(p2.x - p1.x) >= 4:
                    bars.append((min(p1.x, p2.x), max(p1.x, p2.x), (p1.y + p2.y) / 2))
            elif item[0] == "re":
                r = item[1]
                if r.height < 1.2 and r.width >= 4:
                    bars.append((r.x0, r.x1, (r.y0 + r.y1) / 2))
    # remove duplicates
    uniq = []
    for b in sorted(bars, key=lambda b: (round(b[2], 1), round(b[0], 1))):
        if not any(abs(b[0] - u[0]) < 0.5 and abs(b[1] - u[1]) < 0.5 and abs(b[2] - u[2]) < 0.5 for u in uniq):
            uniq.append(b)
    return uniq


def apply_fractions(units, bars):
    """Replace numerator/denominator units with one \\frac atom. Shortest (innermost) bars first."""
    for x0, x1, y in sorted(bars, key=lambda b: b[1] - b[0]):
        inside = [u for u in units if x0 - 1.5 <= u.xc <= x1 + 1.5]
        num = [u for u in inside if y - 16 < u.base <= y + 0.8]
        den = [u for u in inside if u.y0 >= y - 2.5 and u.base < y + 20 and u not in num]
        # denominator must start right under the bar
        den = [u for u in den if u.y0 - y < 6 or u.kind == "atom"]
        if not num or not den:
            continue
        size = max(u.size for u in num + den)
        latex = r"\frac{" + build_block(num, True) + "}{" + build_block(den, True) + "}"
        atom = Unit(x0, x1, min(u.y0 for u in num), max(u.y1 for u in den), y + 0.27 * size, size, "atom", latex)
        units = [u for u in units if u not in num and u not in den] + [atom]
    return units


def apply_cases(units):
    """Big left brace built from \\uf8f1..\\uf8f4 glyphs -> \\begin{cases} ... \\end{cases} atom."""
    while True:
        tops = [u for u in units if u.kind == "math" and u.text == BRACE_TOP]
        if not tops:
            return units
        top = tops[0]
        bx = top.x0
        brace = [u for u in units if u.kind == "math" and u.text in BRACE_GLYPHS and abs(u.x0 - bx) < 3]
        y_top = min(u.y0 for u in brace)
        y_bot = max(u.y1 for u in brace)
        mids = [u for u in brace if u.text == BRACE_MID]
        main_base = mids[0].base if mids else (y_top + y_bot) / 2
        bx1 = max(u.x1 for u in brace)
        cand = [u for u in units if u not in brace and u.x0 >= bx1 - 0.5 and y_top - 2 <= (u.y0 + u.y1) / 2 <= y_bot + 2]
        off = [u for u in cand if abs(u.base - main_base) > 4]
        if not off:
            units = [u for u in units if u not in brace]
            continue
        right = max(u.x1 for u in off)
        inner = [u for u in cand if u.x0 <= right + 2]
        rows = [build_row(r["units"], True) for r in split_rows(inner, tol=5)]
        latex = r"\begin{cases}" + r" \\ ".join(rows) + r"\end{cases}"
        size = statistics.median(u.size for u in inner)
        atom = Unit(bx, right, y_top, y_bot, main_base, size, "atom", latex)
        units = [u for u in units if u not in brace and u not in inner] + [atom]


# --------------------------------------------------------------------------- page -> lines -> questions
def page_lines(page):
    units = page_units(page)
    units = apply_fractions(units, fraction_bars(page))
    units = apply_cases(units)
    return [build_row(r["units"]) for r in split_rows(units)]


def parse_pages(spec, n_pages):
    if not re.fullmatch(r"\s*\d+(\s*-\s*\d+)?(\s*,\s*\d+(\s*-\s*\d+)?)*\s*", str(spec or "")):
        raise ExtractError(f"Page list '{spec}' is not valid. Use e.g. 61 or 61-62 or 61,63")
    pages = []
    for part in str(spec).split(","):
        part = part.strip()
        if "-" in part:
            a, b = part.split("-")
            pages.extend(range(int(a), int(b) + 1))
        elif part:
            pages.append(int(part))
    bad = [p for p in pages if not 1 <= p <= n_pages]
    if bad:
        raise ExtractError(f"Page(s) {bad} not in PDF (it has {n_pages} pages). Pages are 1-based.")
    return pages


HEADING = {"en": r"Exercise", "ta": r"பயிற்சி"}


def extract_exercise(pdf, pages_spec, exercise, lang):
    """pdf = file path or an already opened pymupdf.Document."""
    doc = pdf if isinstance(pdf, pymupdf.Document) else pymupdf.open(pdf)
    lines = []
    for p in parse_pages(pages_spec, doc.page_count):
        lines.extend(page_lines(doc[p - 1]))

    ex_pat = r"\s*\.\s*".join(re.escape(x) for x in exercise.split("."))   # "2 . 4" also matches
    start_re = re.compile(rf"^\s*{HEADING[lang]}\s*{ex_pat}(?!\d)")
    stop_re = re.compile(rf"^\s*(?:{HEADING['en']}|{HEADING['ta']})\s*\d+\s*\.\s*\d+|^\s*\d+\.\d+\s+\S")
    q_re = re.compile(r"^\s*(\d{1,2})\.\s*(.*)$")

    try:
        start = next(i for i, l in enumerate(lines) if start_re.search(l))
    except StopIteration:
        raise ExtractError(f"{'English' if lang == 'en' else 'Tamil'}: heading "
                           f"'{HEADING[lang]} {exercise}' not found on page(s) {pages_spec}")

    questions = []
    for line in lines[start + 1:]:
        if stop_re.search(line):
            break
        m = q_re.match(line)
        # a new question only if it is the next number (1, 2, 3 ...),
        # so a wrapped line that starts with "27. " is not taken as a question
        expected = questions[-1]["q_no"] + 1 if questions else 1
        if m and int(m.group(1)) == expected:
            questions.append({"q_no": expected, "stem": "", "parts": []})
            line = m.group(2)
        if not questions:
            continue
        add_to_question(questions[-1], line)

    for q in questions:
        q["stem"] = squash(q["stem"])
        for p in q["parts"]:
            p["text"] = squash(p["text"])
    return questions


def split_outside_math(line):
    """Split a line at part labels (i) (ii) ... that are NOT inside $...$."""
    segs = re.split(r"(\$[^$]*\$)", line)
    result, current = [], {"label": None, "text": ""}
    for seg in segs:
        if seg.startswith("$"):
            current["text"] += seg
            continue
        pieces = re.split(rf"(?:^|(?<=\s))\(({ROMAN})\)\s*", seg)
        current["text"] += pieces[0]
        for k in range(1, len(pieces), 2):
            result.append(current)
            current = {"label": pieces[k], "text": pieces[k + 1]}
    result.append(current)
    return result


def add_to_question(q, line):
    chunks = split_outside_math(line)
    first = chunks[0]["text"]
    if first.strip():
        if q["parts"]:
            q["parts"][-1]["text"] += " " + first
        else:
            q["stem"] += " " + first
    for c in chunks[1:]:
        q["parts"].append({"label": c["label"], "text": c["text"]})


def squash(s):
    s = re.sub(r"\s+", " ", s).strip()
    s = re.sub(r"`\s*(?=\d)", "₹", s)              # rupee symbol in old fonts
    s = re.sub(r"\s+([,.;:?])", r"\1", s)
    return s


# --------------------------------------------------------------------------- merge English + Tamil
def merge(exercise, en_q, ta_q):
    ta_by_no = {q["q_no"]: q for q in ta_q}
    out = []
    for q in en_q:
        t = ta_by_no.get(q["q_no"], {"stem": "", "parts": []})
        ta_parts = {p["label"]: p["text"] for p in t["parts"]}
        parts = [{"label": p["label"], "en": p["text"], "ta": ta_parts.get(p["label"], "")} for p in q["parts"]]
        all_text = q["stem"] + t["stem"] + "".join(p["en"] + p["ta"] for p in parts)
        review = []
        if r"\begin{cases}" in all_text:
            review.append("piecewise/cases - check rows")
        if re.search(r"[\uf000-\uf8ff\ufffd]", all_text):
            review.append("unknown symbol glyph")
        if q["q_no"] not in ta_by_no:
            review.append("no Tamil question found")
        if len(parts) != len(t["parts"]):
            review.append("English/Tamil part count differs")
        if any(not p["ta"] for p in parts):
            review.append("missing Tamil part")
        out.append({
            "exercise_no": exercise,
            "q_no": q["q_no"],
            "stem_en": q["stem"],
            "stem_ta": t["stem"],
            "parts": parts,
            "needs_review": review,
        })
    return out


def run_one(exercise, en_pdf, en_pages, ta_pdf=None, ta_pages=None):
    """en_pdf / ta_pdf = file path or opened pymupdf.Document. Returns merged question list."""
    exercise = str(exercise).strip()
    if not exercise or not str(en_pages or "").strip():
        raise ExtractError("Exercise number and English page(s) are required")
    en_q = extract_exercise(en_pdf, en_pages, exercise, "en")
    if not en_q:
        raise ExtractError(f"Exercise {exercise}: heading found but no numbered questions under it")
    ta_q = []
    if ta_pdf is not None and str(ta_pages or "").strip():
        ta_q = extract_exercise(ta_pdf, ta_pages, exercise, "ta")
    return merge(exercise, en_q, ta_q)


def _with_label(stem, label, text):
    text = (text or "").strip()
    if not text:
        return ""
    part = f"({label}) {text}" if label else text
    return f"{stem}\n{part}" if stem else part


def to_import_format(questions, split_parts=False):
    """
    Convert merged questions to the format of POST /admin/questions/import-json/ :
      {"exercises": [{"exercise_no": "2.4",
                      "questions": [{"sort_order": 1, "translations": {"en": "...", "ta": "..."},
                                     "q_label": "1(i)", "needs_review": []}]}]}
    split_parts=True : each (i), (ii) ... becomes its own question (stem repeated on top).
    split_parts=False: one question per textbook number, all parts on separate lines.
    q_label / needs_review are only for the preview; import-json ignores them.
    """
    exercises = {}
    for q in questions:
        rows = exercises.setdefault(q["exercise_no"], [])
        stem_en, stem_ta = q["stem_en"], q["stem_ta"]
        if q["parts"] and split_parts:
            items = [(f"{q['q_no']}({p['label']})",
                      _with_label(stem_en, p["label"], p["en"]),
                      _with_label(stem_ta, p["label"], p["ta"]) if p["ta"] else "")
                     for p in q["parts"]]
        elif q["parts"]:
            en = "\n".join([stem_en] + [f"({p['label']}) {p['en']}" for p in q["parts"]]).strip()
            ta = ""
            if stem_ta or any(p["ta"] for p in q["parts"]):
                ta = "\n".join([stem_ta] + [f"({p['label']}) {p['ta']}" for p in q["parts"]]).strip()
            items = [(str(q["q_no"]), en, ta)]
        else:
            items = [(str(q["q_no"]), stem_en, stem_ta)]
        for k, (label, en, ta) in enumerate(items, start=1):
            tr = {"en": en}
            if ta:
                tr["ta"] = ta
            order = q["q_no"] if len(items) == 1 else q["q_no"] * 100 + k
            rows.append({"sort_order": order, "q_label": label,
                         "needs_review": q["needs_review"], "translations": tr})
    return {"exercises": [{"exercise_no": ex, "questions": rows} for ex, rows in exercises.items()]}


def main():
    try:
        _main()
    except ExtractError as exc:
        sys.exit(str(exc))


def _main():
    ap = argparse.ArgumentParser(description="Extract textbook exercise questions (English + Tamil) to JSON")
    ap.add_argument("--exercise", help="e.g. 2.4")
    ap.add_argument("--en", help="English textbook PDF")
    ap.add_argument("--en-pages", help="1-based page(s) in the English PDF, e.g. 61 or 61-62")
    ap.add_argument("--ta", help="Tamil textbook PDF")
    ap.add_argument("--ta-pages", help="1-based page(s) in the Tamil PDF")
    ap.add_argument("--jobs", help="JSON file with several exercises (see top of file)")
    ap.add_argument("--out", default="questions.json")
    ap.add_argument("--split", action="store_true", help="make each (i),(ii).. its own question")
    a = ap.parse_args()

    if a.jobs:
        with open(a.jobs, encoding="utf-8") as f:
            job = json.load(f)
        result = []
        for ex in job["exercises"]:
            print(f"Exercise {ex['exercise']} ...")
            result.extend(run_one(ex["exercise"], job["en"], ex["en_pages"], job.get("ta"), ex.get("ta_pages")))
    else:
        if not (a.exercise and a.en and a.en_pages):
            ap.error("give --exercise, --en, --en-pages (and --ta, --ta-pages)  or  --jobs")
        result = run_one(a.exercise, a.en, a.en_pages, a.ta, a.ta_pages)

    with open(a.out, "w", encoding="utf-8") as f:
        # json.dump(to_import_format(result, not a.no_split), f, ensure_ascii=False, indent=2)
        json.dump(to_import_format(result, a.split), f, ensure_ascii=False, indent=2)
    n_parts = sum(max(1, len(q["parts"])) for q in result)
    n_rev = sum(1 for q in result if q["needs_review"])
    print(f"Wrote {a.out}: {len(result)} questions, {n_parts} items, {n_rev} flagged for review")


if __name__ == "__main__":
    main()
