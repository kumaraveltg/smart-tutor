"""
answer_extract.py - read solved answers from a SCANNED two-column solution guide (English + Tamil)
and produce the JSON that AnswerJsonImport.jsx / POST /admin/answers/import-json/ already accepts:

  {"exercises": [{"exercise_no": "1.1",
                  "answers": [{"sort_order": 1,
                               "steps": [{"step_text": "...", "translations": {"ta": "..."}}],
                               "needs_review": ["..."]}]}]}

The guide pages are pictures (no text layer), so the text comes from Tesseract OCR (free).
OCR is never perfect, so every answer is flagged in "needs_review" where it looks doubtful and
the teacher checks it in the preview before pressing Save.

Needs:  pip install pymupdf numpy        and the Tesseract program with the "eng" and "tam" data files.
Windows: install Tesseract (UB Mannheim build) and tick the Tamil language data, or copy tam.traineddata
into its tessdata folder. Set TESSERACT_CMD / TESSDATA_PREFIX if they are not on PATH.
"""
import argparse
import json
import os
import re
import subprocess
import sys
import tempfile

import numpy as np
import pymupdf

TESSERACT = os.environ.get("TESSERACT_CMD", "tesseract")
DPI = 220


class AnswerExtractError(Exception):
    """Message is safe to show to the user."""


# ------------------------------------------------------------------ OCR
def _tesseract_lines(png_path, lang):
    """Run Tesseract on one picture. Returns [{'text','x0','y0','x1','y1'}] one per printed line."""
    cmd = [TESSERACT, png_path, "stdout", "-l", lang, "--psm", "4", "-c", "tessedit_create_tsv=1"]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", timeout=180)
    except FileNotFoundError:
        raise AnswerExtractError("Tesseract is not installed on the server (set TESSERACT_CMD).")
    if out.returncode != 0:
        raise AnswerExtractError(f"OCR failed for language '{lang}': {out.stderr.strip()[:200]}")
    rows = {}
    for ln in out.stdout.splitlines()[1:]:
        p = ln.split("\t")
        if len(p) < 12 or not p[11].strip() or float(p[10]) < 0:
            continue
        key = tuple(p[1:5])                                   # block, paragraph, line
        x, y, w, h = map(int, p[6:10])
        r = rows.setdefault(key, {"words": [], "x0": x, "y0": y, "x1": x + w, "y1": y + h})
        r["words"].append((x, p[11]))
        r["x0"], r["y0"] = min(r["x0"], x), min(r["y0"], y)
        r["x1"], r["y1"] = max(r["x1"], x + w), max(r["y1"], y + h)
    lines = []
    for r in rows.values():
        r["text"] = " ".join(w for _, w in sorted(r["words"]))
        lines.append(r)
    return sorted(lines, key=lambda r: r["y0"])


def _pink_fraction(img, ln):
    """Questions and headings are printed in pink/magenta, solutions in black."""
    crop = img[max(0, ln["y0"]):ln["y1"], max(0, ln["x0"]):ln["x1"]].astype(int)
    if crop.size == 0:
        return 0.0
    r, g, b = crop[..., 0], crop[..., 1], crop[..., 2]
    pink = (r > 140) & (g < 110) & (b > 60) & (r - g > 70)
    dark = (r < 110) & (g < 110) & (b < 110)
    n = pink.sum() + dark.sum()
    return float(pink.sum()) / n if n else 0.0


def page_lines(doc, page_no, lang):
    """Reading order: left column top-down, then right column. Each line gets a 'pink' flag."""
    page = doc[page_no - 1]
    pix = page.get_pixmap(dpi=DPI, alpha=False)
    img = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width, 3)
    mid = pix.width / 2
    result = []
    with tempfile.TemporaryDirectory() as tmp:
        for col, (a, b) in enumerate(((0, int(mid)), (int(mid), pix.width))):
            part = np.ascontiguousarray(img[int(0.10 * pix.height):int(0.93 * pix.height), a:b])
            path = os.path.join(tmp, f"c{col}.png")
            pymupdf.Pixmap(pymupdf.csRGB, part.shape[1], part.shape[0], part.tobytes(), False).save(path)
            for ln in _tesseract_lines(path, lang):
                ln["pink"] = _pink_fraction(part, ln) > 0.35
                ln["col"] = col
                result.append(ln)
    return result


def parse_pages(spec, n_pages):
    if not re.fullmatch(r"\s*\d+(\s*-\s*\d+)?(\s*,\s*\d+(\s*-\s*\d+)?)*\s*", str(spec or "")):
        raise AnswerExtractError(f"Page list '{spec}' is not valid. Use e.g. 1 or 1-3 or 1,3")
    pages = []
    for part in str(spec).split(","):
        if "-" in part:
            a, b = part.split("-")
            pages.extend(range(int(a), int(b) + 1))
        else:
            pages.append(int(part))
    bad = [p for p in pages if not 1 <= p <= n_pages]
    if bad:
        raise AnswerExtractError(f"Page(s) {bad} not in PDF (it has {n_pages} pages). Pages are 1-based.")
    return pages


# ------------------------------------------------------------------ text clean-up
SOL_RE = re.compile(r"^\s*(?:Sol|Soln|Solution|தீர்வு|தீர்வ|திர்வு)\s*[:：;.]?\s*(.*)$", re.I)
HEAD_RE = {"en": re.compile(r"Exercise\s*(\d+)\s*[.,]\s*(\d+)", re.I),
           "ta": re.compile(r"(?:பயிற்சி|பயிற்ச)\s*(\d+)\s*[.,]\s*(\d+)")}
STOP_RE = re.compile(r"Progress\s*Check|Thinking\s*Corner|முன்னேற்றச்|சிந்தனைக்|Worked\s*Example|Example\s*\d", re.I)
SECTION_RE = re.compile(r"^[^a-z\d]{0,3}[A-Z][A-Z &-]{5,}$")          # "RELATIONS": theory text starts here
ANS_RE = re.compile(r"^\s*(?:Ans|விடை)\b", re.I)
Q_RE = re.compile(r"^\s*(\d{1,2})\s*[.)]\s*(.*)$")
LABEL_RE = re.compile(r"^\s*\(?\s*(i{1,3}|iv|vi{0,3}|ix|x)\s*[)\]]\s*(.*)$")
MATHY = re.compile(r"^[A-Za-z]$|^[\d{}()\[\],;:=+\-−–×x∩∪∅φϕ|<>/.^]+$|^[A-Za-z]?[{(].*[})]?[,.;]?$|^[A-Za-z]?[\d{}()\[\],;.]+$|^\\[A-Za-z]+$")
OPS = re.compile(r"[={}()×∩∪]")


def _is_math(tok):
    bare = re.sub(r"\\[A-Za-z]+", "", tok)                 # \in, \times ...
    if re.search(r"[A-Za-z]{2,}", bare):                     # a real word
        return False
    return not re.search(r"[^\x00-\x7f×∩∪∅φϕ−–]", bare)    # Tamil or other letters -> text


def to_latex_text(line):
    """Wrap runs of maths-looking tokens in $...$ and fix the usual OCR mistakes. Words stay as text."""
    line = re.sub(r"(^|\s)[|!]+(?=\s|$)", " ", line)            # stray vertical rule read as |
    line = line.replace("–", "-").replace("−", "-").replace("—", "-")
    line = re.sub(r"\s*‐\s*", "-", line)
    lead = LABEL_RE.match(line)                                       # "(i)" stays plain text
    prefix = ""
    if lead:
        prefix, line = f"({lead.group(1)}) ", lead.group(2)
    toks, out, run = line.split(), [], []

    def flush():
        if not run:
            return
        s = " ".join(run)
        if OPS.search(s) or len(run) > 1:
            s = re.sub(r"(?<=[A-Z}\)\]])\s*x\s*(?=[A-Z{\(\[])", r" \\times ", s)       # A x B
            s = re.sub(r"(?<=[}\)])\s*[nN]\s*(?=[\(\{])", r" \\cap ", s)                # (BxB)n(CxC)
            s = re.sub(r"(?<=\))\s*[Aa]\s*(?=\()", r" \\cap ", s)                       # (B x B)A(C x C)
            s = re.sub(r"\bB\s*=\s*[6φϕ>]\b", r"B = \\emptyset", s)
            s = re.sub(r"\bA\s*=\s*[6φϕ>]\b", r"A = \\emptyset", s)
            s = re.sub(r"=\s*[6φϕ>](?=\s*[,.]|\s*$|\s*\})", r"= \\emptyset", s)
            s = re.sub(r"\{\s*", r"\\{", s)
            s = re.sub(r"\s*\}", r"\\}", s)
            s = s.replace("∩", r"\cap ").replace("∪", r"\cup ").replace("×", r"\times ")
            out.append(f"${s.strip()}$")
        else:
            out.append(s)
        run.clear()

    for t in toks:
        if _is_math(t):
            run.append(t)
        else:
            flush()
            out.append(t)
    flush()
    res = prefix + " ".join(out)
    res = re.sub(r"\\(times|cap|cup|in|emptyset)\s{2,}", r"\\\1 ", res)
    return re.sub(r"\s+([,.;:])", r"\1", res).strip()


def split_steps(lines):
    """One step per part label or per fresh line; '=' lines and open brackets continue the step above."""
    steps = []
    for raw in lines:
        t = raw.strip()
        if not t:
            continue
        lab = LABEL_RE.match(t)
        cont = bool(steps) and not lab and (
            t.startswith(("=", ",", ")", "(", "{")) or t[0] == "-" and len(t) > 1
            or steps[-1].count("{") > steps[-1].count("}") or steps[-1].count("(") > steps[-1].count(")")
        )
        if cont:
            steps[-1] += " " + t
        else:
            steps.append(f"({lab.group(1)}) {lab.group(2)}" if lab else t)
    return steps


# ------------------------------------------------------------------ one language
def extract_answers(pdf, pages_spec, exercise, lang, max_q=None):
    """-> {q_no: {'steps': [...], 'flags': [...]}} for one exercise in one language."""
    doc = pdf if isinstance(pdf, pymupdf.Document) else pymupdf.open(pdf)
    ocr_lang = "eng" if lang == "en" else "tam+eng"
    lines = []
    for p in parse_pages(pages_spec, doc.page_count):
        lines.extend(page_lines(doc, p, ocr_lang))

    answers, cur, expected = {}, None, 1
    inside, foreign, seen_head, prev_pink = False, False, False, False
    want = tuple(exercise.split("."))
    for ln in lines:
        t = ln["text"].strip()
        h = HEAD_RE[lang].search(t) if ln["pink"] or len(t) < 25 else None
        # the big Tamil word "பயிற்சி" is often misread; accept a short pink line whose digits are the exercise number
        fuzzy = (not h and lang == "ta" and ln["pink"] and len(t) < 20 and not Q_RE.match(t)
                 and re.sub(r"\D", "", t) == "".join(want))
        if h or fuzzy:
            inside = fuzzy or (h.group(1), h.group(2)) == want
            seen_head = seen_head or inside
            cur, foreign = None, False
            continue
        if not inside:
            continue
        if STOP_RE.search(t) or SECTION_RE.match(t):       # Progress Check, Thinking Corner, Worked Example ...
            foreign, cur = True, None
            prev_pink = ln["pink"]
            continue
        if ln["pink"]:                                     # question text or a heading
            m = Q_RE.match(t)
            starts_block = not prev_pink
            prev_pink = True
            if max_q and expected > max_q:
                foreign, cur = True, None
                continue
            if m and int(m.group(1)) == expected:          # next question of this exercise
                n_new = expected
            elif m:                                        # numbered, but not ours (Progress Check item)
                foreign, cur = True, None
                continue
            elif starts_block and cur is not None and cur["has_sol"] and not foreign:
                n_new = expected                           # number was misread by OCR: a new pink block after a solution
            else:
                continue                                   # question words are not part of the answer
            cur = {"steps_raw": [], "has_sol": False, "flags": []}
            answers[n_new] = cur
            expected = n_new + 1
            foreign = False
            continue
        prev_pink = False
        if foreign or cur is None:
            continue
        if ANS_RE.match(t):                                # "Ans :" belongs to Progress Check boxes
            foreign, cur = True, None
            continue
        m = SOL_RE.match(t)
        if m and not cur["has_sol"]:
            cur["has_sol"] = True
            if m.group(1).strip():
                cur["steps_raw"].append(m.group(1))
            continue
        if cur["has_sol"]:
            cur["steps_raw"].append(t)

    if not seen_head:
        name = "English" if lang == "en" else "Tamil"
        raise AnswerExtractError(f"{name}: heading for exercise {exercise} not found on page(s) {pages_spec}")

    out = {}
    for n, a in answers.items():
        raw = split_steps(a["steps_raw"])
        steps = [to_latex_text(s) for s in raw]
        flags = []
        if not a["has_sol"]:
            flags.append("no 'Sol' marker found")
        if not steps:
            flags.append("no solution text")
        if any(c in "".join(raw) for c in "|¢£§@`~"):
            flags.append("OCR symbols to check")
        out[n] = {"steps": steps, "flags": flags}
    return out


# ------------------------------------------------------------------ merge English + Tamil
def merge(exercise, en, ta):
    answers = []
    for n in sorted(set(en) | set(ta)):
        e, t = en.get(n), ta.get(n)
        flags = list((e or {}).get("flags", []))
        if e is None:
            flags.append("English answer missing")
        if t is None and ta:
            flags.append("Tamil answer missing")
        es, ts = (e or {}).get("steps", []), (t or {}).get("steps", [])
        if t:
            flags += ["Tamil: " + f for f in t["flags"]]
        if ts and len(es) != len(ts):
            flags.append(f"English has {len(es)} steps, Tamil has {len(ts)} - check the pairing")
        steps = []
        for i in range(max(len(es), len(ts))):
            step = {"step_text": es[i] if i < len(es) else "", "translations": {}}
            if i < len(ts) and ts[i]:
                step["translations"]["ta"] = ts[i]
            steps.append(step)
        flags.append("OCR text - read every step before saving")
        answers.append({"sort_order": n, "steps": steps, "needs_review": flags})
    return {"exercise_no": exercise, "answers": answers}


def run_one(exercise, en_pdf, en_pages, ta_pdf=None, ta_pages=None, max_q=None):
    exercise = str(exercise).strip()
    if not exercise or not str(en_pages or "").strip():
        raise AnswerExtractError("Exercise number and English page(s) are required")
    en = extract_answers(en_pdf, en_pages, exercise, "en", max_q)
    if not en:
        raise AnswerExtractError(f"Exercise {exercise}: heading found but no solved questions under it")
    ta = {}
    if ta_pdf is not None and str(ta_pages or "").strip():
        ta = extract_answers(ta_pdf, ta_pages, exercise, "ta", max_q)
    return merge(exercise, en, ta)


def to_import_format(exercises):
    """Same shape AnswerJsonImport.jsx reads: {"exercises": [{"exercise_no", "answers": [...]}]}"""
    return {"exercises": exercises}


def main():
    ap = argparse.ArgumentParser(description="OCR a scanned solution guide (English + Tamil) to answers JSON")
    ap.add_argument("--exercise", required=True, help="e.g. 1.1")
    ap.add_argument("--en", required=True)
    ap.add_argument("--en-pages", required=True, help="1-based, e.g. 1-3")
    ap.add_argument("--ta")
    ap.add_argument("--ta-pages")
    ap.add_argument("--max-q", type=int, help="number of questions in the exercise (ignore anything after it)")
    ap.add_argument("--out", default="answers.json")
    a = ap.parse_args()
    try:
        ex = run_one(a.exercise, a.en, a.en_pages, a.ta, a.ta_pages, a.max_q)
    except AnswerExtractError as exc:
        sys.exit(str(exc))
    with open(a.out, "w", encoding="utf-8") as f:
        json.dump(to_import_format([ex]), f, ensure_ascii=False, indent=2)
    print(f"Wrote {a.out}: {len(ex['answers'])} answers")


if __name__ == "__main__":
    main()
