"""
web_answer_extract.py - English answers from a text web page (e.g. a Samacheer Kalvi guide page)
-> the same answers JSON as answer_extract.py, so the existing preview and Save work unchanged.

  python web_answer_extract.py --url <page> --exercise 1.1 --out answers_en.json
  python web_answer_extract.py --url <English page> --ta-url <Tamil page> --exercise 1.1 --max-q 5
  python web_answer_extract.py --html saved_page.html --exercise 1.1      (a page you saved from the browser)

Needs: pip install requests beautifulsoup4. Only use it on pages whose owner allows it.
Run it on your own server/PC: the page is fetched from there. Tamil is not on these pages;
combine with the OCR Tamil from answer_extract.py if wanted.
"""
import argparse
import json
import re
import sys
import unicodedata

from app.answer_extract import split_steps, to_latex_text
from app.textbook_extract import SYMBOL_MAP

SYMBOLS = {k: v for k, v in SYMBOL_MAP.items() if k not in ("{", "}")}
SYMBOLS.update({"Φ": "ϕ", "φ": "ϕ", "∅": "ϕ"}) 
# SYMBOLS = {"∈": r" \in ", "∉": r" \notin ", "⇒": r" \Rightarrow ", "Φ": "ϕ", "φ": "ϕ",
#            "⊂": r" \subset ", "⊆": r" \subseteq ", "≠": r" \neq ", "≤": r" \leq ", "≥": r" \geq ", "∅": "ϕ"}
# question label: "Question 3." / "கேள்வி 3." / "Q3" (label word, separator optional) or a bare "3." / "3)"
QL_RE = re.compile(r"^\s*(?:Question|Q|கேள்வி)\s*\.?\s*(\d{1,2})\s*[.):：\-]?\s*(.*)$", re.I)
QB_RE = re.compile(r"^\s*(\d{1,2})\s*[.)]\s*(.*)$")
# solution label: "Solution:" / "விடை :" / "தீர்வு" alone on a line, etc.
SOL_RE = re.compile(r"^\s*(?:Answer|Ans|Solution|Sol|தீர்வு|விடை|விளக்கம்)\s*(?:[:：.\-]\s*(.*)|)$", re.I)
STOP_RE = re.compile(r"^\s*(?:Samacheer Kalvi|Related|Share|Leave a|Post navigation|You may also like)", re.I)
_HIDDEN = dict.fromkeys(map(ord, "\u200b\u200c\u200d\ufeff\u00ad"), None)


def clean(line):
    """for matching labels only: NFC, no zero-width characters, normal spaces"""
    return unicodedata.normalize("NFC", line.replace("\xa0", " ").translate(_HIDDEN)).strip()


def page_text(url=None, html_path=None):
    from bs4 import BeautifulSoup
    if html_path:
        html = open(html_path, encoding="utf-8").read()
    else:
        import requests
        r = requests.get(url, timeout=30, headers={"User-Agent": "SmartTutor-importer"})
        r.raise_for_status()
        html = r.text
    soup = BeautifulSoup(html, "html.parser")
    for t in soup(["script", "style", "nav", "footer", "aside", "form", "img"]):
        t.decompose()
    # keep maths inline: x<sup>2</sup> -> x^{2}, a<sub>1</sub> -> a_{1}
    for t in soup.find_all("sup"):
        s = t.get_text().strip()
        t.replace_with("^" + (s if len(s) == 1 else "{" + s + "}"))
    for t in soup.find_all("sub"):
        t.replace_with("_{" + t.get_text() + "}")
    # line breaks only where the page really breaks a line
    for br in soup.find_all("br"):
        br.replace_with("\n")
    for blk in soup.find_all(["p", "div", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6"]):
        blk.append("\n")
    main = soup.find("article") or soup.find("div", class_=re.compile("entry-content|post-content")) or soup
    return main.get_text("")


def parse(text, max_q=None):
    lines = [(raw.strip(), clean(raw)) for raw in text.splitlines()]
    lines = [(r, c) for r, c in lines if c]
    # if the page labels its questions ("Question 3." / "கேள்வி 3."), a bare "2." inside a
    # solution is a step, not the next question
    labelled = any(QL_RE.match(c) for _, c in lines)
    out, cur, expected, stopped = {}, None, 1, False
    for raw, line in lines:
        m = (QL_RE if labelled else QB_RE).match(line)
        if m and int(m.group(1)) == expected:
            if max_q and expected > max_q:
                break
            cur = {"q": m.group(2), "has_sol": False, "raw": []}
            out[expected] = cur
            expected += 1
            stopped = False
            continue
        if cur is None or stopped:
            continue
        if STOP_RE.match(line) and cur["has_sol"]:
            stopped = True        # footer/ad block: ignore it until the next real question appears
            continue
        s = SOL_RE.match(line)
        if s and not cur["has_sol"]:
            cur["has_sol"] = True
            if (s.group(1) or "").strip():
                cur["raw"].append(s.group(1))
        elif cur["has_sol"]:
            cur["raw"].append(raw)
        else:
            cur["q"] += " " + raw        # question continues on the next line
    return out


def steps_of(a):
    raw = [re.sub("|".join(map(re.escape, SYMBOLS)), lambda m: SYMBOLS[m.group(0)], l) for l in a["raw"]]
    return [to_latex_text(s) for s in split_steps(raw)]


def build(exercise, parsed, parsed_ta=None):
    answers = []
    for n in sorted(set(parsed) | set(parsed_ta or {})):
        en = steps_of(parsed[n]) if n in parsed else []
        ta = steps_of(parsed_ta[n]) if parsed_ta and n in parsed_ta else []
        flags = ["copied from a web page - read every step before saving"]
        if not en:
            flags.append("no English solution text found")
        if parsed_ta is not None and not ta:
            flags.append("no Tamil solution found")
        if ta and len(en) != len(ta):
            flags.append(f"English has {len(en)} steps, Tamil has {len(ta)} - check the pairing")
        steps = []
        for i in range(max(len(en), len(ta))):
            st = {"step_text": en[i] if i < len(en) else "", "translations": {}}
            if i < len(ta):
                st["translations"]["ta"] = ta[i]
            steps.append(st)
        answers.append({"sort_order": n, "steps": steps, "needs_review": flags})
    return {"exercises": [{"exercise_no": exercise, "answers": answers}]}

ALLOWED_HOSTS = ("tnboardsolutions.com", "samacheerkalviguru.com")      # add sites you have permission to use


class WebExtractError(Exception):
    """Message is safe to show to the user."""


def _check_url(url):
    from urllib.parse import urlparse
    u = urlparse((url or "").strip())
    host = (u.hostname or "").lower()
    if u.scheme != "https" or not any(host == h or host.endswith("." + h) for h in ALLOWED_HOSTS):
        raise WebExtractError("Only https pages of these sites are allowed: " + ", ".join(ALLOWED_HOSTS))
    return url.strip()


def run(url, exercise, ta_url=None, max_q=None):
    """For the backend: returns the import JSON as a dict (nothing is written to disk)."""
    exercise = str(exercise or "").strip()
    if not exercise or not url:
        raise WebExtractError("Exercise number and the English page address are required")
    try:
        en = parse(page_text(_check_url(url)), max_q)
        ta = parse(page_text(_check_url(ta_url)), max_q) if ta_url and ta_url.strip() else None
    except WebExtractError:
        raise
    except Exception as exc:
        raise WebExtractError(f"Could not read the page: {exc}")
    if not en:
        raise WebExtractError("No questions found on the English page (the page layout may be different)")
    return {"exercises": build(exercise, en, ta)["exercises"]}

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--url")
    ap.add_argument("--html")
    ap.add_argument("--ta-url", help="Tamil page of the same exercise (optional)")
    ap.add_argument("--ta-html", help="saved Tamil page (optional)")
    ap.add_argument("--exercise", required=True)
    ap.add_argument("--max-q", type=int)
    ap.add_argument("--out", default="answers_en.json")
    a = ap.parse_args()
    if not (a.url or a.html):
        sys.exit("give --url or --html")
    ta = None
    if a.ta_url or a.ta_html:
        ta = parse(page_text(a.ta_url, a.ta_html), a.max_q)
    en = parse(page_text(a.url, a.html), a.max_q)
    for name, d in (("English", en), ("Tamil", ta)):
        if d is not None:
            miss = [n for n, v in d.items() if not v["raw"]]
            print(f"{name}: {len(d)} questions found, no solution text for: {miss or 'none'}")
    data = build(a.exercise, en, ta)
    json.dump(data, open(a.out, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
    print(f"Wrote {a.out}: {len(data['exercises'][0]['answers'])} answers")


if __name__ == "__main__":
    main()
