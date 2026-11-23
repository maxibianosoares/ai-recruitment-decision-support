"""
One tool for ALL institutions (no per-institution code).

    python -m rag.institutions build --data-root <folder with the PDF folders> [--inst igt --inst gp]
    python -m rag.institutions decisions --data-root <folder>

`build`      OCR (cached) -> vacancy-rules pack JSON (one per institution) -> corpus
             Markdown in documents_staging/<id>_2026 -> generated benchmark questions.
`decisions`  (older, coarse) OCR of the published admitted / excluded lists -> COUNTS per vacancy and
             exclusion-reason category (no names, no ID numbers are kept).
`analyze`    the shared decision-analysis engine (rag/decision_analysis.py): anonymised rows with
             page traceability, configurable reason taxonomy, statistics with Wilson intervals and
             a comparison with the written requirements. Use this one for research.

Institutions are declared in knowledge_base/institutions/registry.json. To add one,
add an entry there. Everything extracted from OCR is marked "ocr_unverified"; a field
is written only when a pattern matched, so a missing rule produces no question.
Nothing here calls a model or an external service. Needs `pdftotext`, `pdftoppm` and
`tesseract` (with the `por` language) on PATH only when a PDF has no text layer.
Standard library only.
"""

import argparse
import json
import re
import subprocess
import sys
import tempfile
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REGISTRY = ROOT / "knowledge_base" / "institutions" / "registry.json"
PACK_DIR = ROOT / "knowledge_base" / "vacancy_rules"
STAGING = ROOT / "knowledge_base" / "documents_staging"
OCR_CACHE = ROOT / "knowledge_base" / "ocr_cache"          # git-ignored
QUESTIONS_DIR = ROOT / "rag" / "evaluation"
RESULTS_DIR = ROOT / "rag" / "evaluation" / "results"

MONTHS = {
    "janeiru": 1, "janeiro": 1, "fevereiru": 2, "fevereiro": 2, "marsu": 3, "marco": 3, "março": 3,
    "abril": 4, "maiu": 5, "maio": 5, "juñu": 6, "junu": 6, "junho": 6, "junio": 6,
    "jullu": 7, "julhu": 7, "julho": 7, "agostu": 8, "agosto": 8,
    "setembru": 9, "setembro": 9, "setembru": 9, "outubru": 10, "outubro": 10,
    "novembru": 11, "novembro": 11, "dezembru": 12, "dezembro": 12,
}


def load_registry():
    return json.loads(REGISTRY.read_text(encoding="utf-8"))


# ------------------------------------------------------------------ OCR
def pdf_text(pdf, cache=OCR_CACHE):
    """Text of a PDF; uses the text layer if present, else OCR (Portuguese). Cached by file name."""
    pdf = Path(pdf)
    cache.mkdir(parents=True, exist_ok=True)
    out = cache / (pdf.stem + ".txt")
    if out.exists() and out.stat().st_size > 0:
        return out.read_text(encoding="utf-8", errors="replace")
    text = subprocess.run(["pdftotext", "-layout", str(pdf), "-"], capture_output=True, text=True).stdout
    if len(text.strip()) < 200:                      # scanned: OCR
        parts = []
        with tempfile.TemporaryDirectory() as tmp:
            subprocess.run(["pdftoppm", "-r", "250", "-gray", "-png", str(pdf), f"{tmp}/p"], check=True)
            for img in sorted(Path(tmp).glob("p-*.png")):
                r = subprocess.run(["tesseract", str(img), "-", "-l", "por", "--psm", "6"],
                                   capture_output=True, text=True)
                parts.append(f"<<<PAGE {img.name}>>>\n{r.stdout}")
        text = "\n".join(parts)
    out.write_text(text, encoding="utf-8")
    return text


# ------------------------------------------------------------------ notice facts
def _month(name):
    return MONTHS.get(name.lower().strip(".,"))


def extract_facts(text):
    """Conservative regex extraction (Tetum + Portuguese). Returns only what matched."""
    t = re.sub(r"[ \t]+", " ", text)
    f = {}

    # salary: only a plain amount on a salary line, not "grade salary + supplement"
    for line in t.splitlines():
        if re.search(r"sal[aá]ri", line, re.I) and not re.search(r"suplemento|grau", line, re.I):
            m = re.search(r"\$\s?(\d{2,4})[.,](\d{2})", line)
            if m:
                f["salary_usd"] = int(m.group(1))
                break

    # age
    m = re.search(r"idade\s+m[ií]nim[ou]+\s+(\d{2})\s+no\s+m[aá]simu\s+(\d{2})", t, re.I)
    if m:
        f["age"] = (int(m.group(1)), int(m.group(2)))
        pref = re.search(r"prefere\s+ba\s+idade\s+m[ií]nimu\s+(\d{2})\s+no\s+m[aá]simu\s+(\d{2})", t, re.I)
        if pref:
            f["age_note"] = (f"The statute range is {m.group(1)} to {m.group(2)}; the institution states a preference "
                             f"for {pref.group(1)} to {pref.group(2)}.")
    else:
        m = re.search(r"atinji\s+ona\s+tinan\s+(\d{2}).{0,80}?la\s+liu\s+tinan\s+(\d{2})", t, re.I | re.S)
        if m:
            f["age"] = (int(m.group(1)), int(m.group(2)))

    # experience (years -> months)
    m = re.search(r"esperi[eê]nsia[^.\n]{0,60}?minim[ou]\s+tinan\s+(\d{1,2})", t, re.I)
    if m:
        f["experience_months"] = int(m.group(1)) * 12
    else:
        m = re.search(r"(\d{1,2})\s+anos\s+de\s+experi[eê]ncia", t, re.I)
        if m:
            f["experience_months"] = int(m.group(1)) * 12

    m = re.search(r"^\s*Cargo\s*:\s*(.+?)\s*(?:\(equiparad.*)?$", t, re.I | re.M)
    if m and len(m.group(1)) > 5:
        title = m.group(1).strip(" .:;|")
        if title.count(")") > title.count("("):
            title = title.replace(")", "").strip()
        f["job_title"] = title
    m = re.search(r"^\s*Lokal\s+Traballu\s*[:|]?\s*(.+?)\s*$", t, re.I | re.M)
    if m and len(m.group(1)) > 4:
        f["location"] = m.group(1).strip(" .:;|")

    # education
    if re.search(r"licenciatura", t, re.I):
        f["education"] = "licenciatura"
    elif re.search(r"bachar[ei]", t, re.I):
        f["education"] = "bacharelato"
    elif re.search(r"eskola\s+tinan\s+12", t, re.I):
        f["education"] = "secondary"

    # submission window
    m = re.search(r"loron\s+(\d{1,2})\s+([A-Za-zçñ]+)\s+to[,.]?o\s+(\d{1,2})\s+([A-Za-zçñ]+)\s+(20\d\d)", t, re.I)
    if m:
        d1, m1, d2, m2, y = int(m.group(1)), _month(m.group(2)), int(m.group(3)), _month(m.group(4)), int(m.group(5))
        if m1 and m2:
            f["window"] = (f"{y}-{m1:02d}-{d1:02d}", f"{y}-{m2:02d}-{d2:02d}")
    else:
        m = re.search(r"loron-?\s*(\d{1,2})\s+fulan\s+([A-Za-zçñ]+)\s+(20\d\d)\s+to[o,.'’”]*o?\s+loron-?\s*(\d{1,2})\s+fulan\s+([A-Za-zçñ]+)\s+(20\d\d)", t, re.I)
        if m:
            d1, m1, d2, m2, y = int(m.group(1)), _month(m.group(2)), int(m.group(4)), _month(m.group(5)), int(m.group(6))
            if m1 and m2:
                f["window"] = (f"{y}-{m1:02d}-{d1:02d}", f"{y}-{m2:02d}-{d2:02d}")
    if "window" not in f:
        m = re.search(r"de\s+(\d{1,2})\s+de\s+([a-zç]+)\s+a\s+(\d{1,2})\s+de\s+([a-zç]+)\s+de\s+(20\d\d)", t, re.I)
        if m:
            d1, m1, d2, m2, y = int(m.group(1)), _month(m.group(2)), int(m.group(3)), _month(m.group(4)), int(m.group(5))
            if m1 and m2:
                f["window"] = (f"{y}-{m1:02d}-{d1:02d}", f"{y}-{m2:02d}-{d2:02d}")
    return f


EDU_TEXT = {
    "licenciatura": "Licenciatura (bachelor's degree), legalised",
    "bacharelato": "Bacharelato (3-year diploma) in a field related to the post, from a legally recognised university",
    "secondary": "Completed secondary school (year 12), diploma legalised",
}


def vacancy_from_facts(code, inst, facts, source_file):
    v = {"code": code, "institution": inst["label"],
         "job_title": inst.get("default_job_title") or f"Post in vacancy {code}",
         "source_file": source_file,
         "verification": {"status": "ocr_unverified",
                          "note": "Fields found by regex on OCR text; check against the PDF before use."},
         "requirements": {}}
    r = v["requirements"]
    if "salary_usd" in facts:
        v["salary_usd"] = facts["salary_usd"]
    if "job_title" in facts:
        v["job_title"] = facts["job_title"]
    if "location" in facts:
        v["location"] = facts["location"]
    if "age" in facts:
        r["R02"] = {"min_age": facts["age"][0], "max_age": facts["age"][1], "inclusive": True,
                    "reference_date_stated": False}
        if "age_note" in facts:
            r["R02"]["reference_date_note"] = facts["age_note"]
    if "education" in facts:
        r["R03"] = {"required_level": facts["education"], "education_text": EDU_TEXT[facts["education"]]}
    if "experience_months" in facts:
        r["R04"] = {"min_months": facts["experience_months"], "field": "the professional area of the post"}
    if "window" in facts:
        r["R09"] = {"window_start": facts["window"][0], "window_end": facts["window"][1], "weekdays_only": True,
                    "items": []}
    return v


def build_pack(inst, data_root, year):
    base = Path(data_root) / inst["notices_dir"]
    vacancies, missing = [], []
    for fname, code in inst["notices"].items():
        pdf = base / fname
        if not pdf.exists():
            missing.append(fname)
            continue
        facts = extract_facts(pdf_text(pdf))
        vacancies.append(vacancy_from_facts(code, inst, facts, fname))
    pack = {
        "dataset": f"{inst['id']}_{year}_vacancy_rules", "version": "0.1.0",
        "status": "UNVERIFIED: values come from OCR + regex and must be checked against the PDFs",
        "contains_personal_data": False,
        "source": "Public notices from https://vagas.cfp.gov.tl/ ; OCR (Tesseract por) then regex extraction",
        "institution_label": inst["label"],
        "corpus_source_label": "from the Civil Service Commission vacancy portal (vagas.cfp.gov.tl)",
        "catalogue_title": f"{inst['label']} {year} recruitment: rule catalogue",
        "rules": [], "known_unprocessed": [],
        "vacancies": vacancies,
    }
    return pack, missing


# ------------------------------------------------------------------ decisions (counts only)
REASONS = [  # (category, regex on the OCR text of one exclusion reason), first match wins
    ("age_limit", r"idade|tinan\s+boot|age"),
    ("experience", r"esper[ei][nm]|experi"),
    ("cv_not_signed", r"\bcv\b.*asin|curr[ií]c.*assin"),
    ("application_letter", r"karta\s+rekerementu|requerimento"),
    ("diploma_not_legalised", r"diploma.*legali"),
    ("diploma_missing", r"diploma"),
    ("id_missing", r"identidade|bilete|billete|bi\b"),
    ("voter_card_missing", r"eleitoral|kartaun"),
]


def classify_reason(s):
    s = s.lower()
    for cat, rx in REASONS:
        if re.search(rx, s):
            return cat
    return "other"


def decision_counts(text, kind):
    """Counts only. admitted: rows carrying a birth date. excluded: lines saying why (la admitidu / la liu tamba ...)."""
    if kind == "admitted":
        return {"rows_approx": len(re.findall(r"\b\d{1,2}/\d{1,2}/(?:19|20)\d{2}\b", text))}
    reasons = Counter()
    for line in text.splitlines():
        m = re.search(r"(?:la\s+admitidu|la\s+liu)\s+tamba\s+(.*)", line, re.I)
        if m:
            reasons[classify_reason(m.group(1))] += 1
    return {"excluded_reason_lines": sum(reasons.values()), "by_reason": dict(reasons)}


def build_decisions(reg, data_root):
    d = reg["decisions"]
    base = Path(data_root) / d["dir"]
    per = {}
    for fname, (code, kind) in d["files"].items():
        pdf = base / fname
        if not pdf.exists():
            continue
        text = pdf_text(pdf)
        c = decision_counts(text, kind)
        per.setdefault(code, {})[kind] = c
    return {
        "dataset": "human_decisions_counts",
        "status": "COUNTS FROM OCR OF PUBLISHED LISTS; approximate, no names or ID numbers are stored; verify against the PDFs",
        "contains_personal_data": False,
        "per_vacancy": per,
    }


# ------------------------------------------------------------------ CLI
def cmd_build(a):
    reg = load_registry()
    year = reg["year"]
    chosen = [i for i in reg["institutions"] if not a.inst or i["id"] in a.inst]
    sys.path.insert(0, str(ROOT))
    from rag import build_vacancy_corpus
    from rag.evaluation import generate_vacancy_questions
    for inst in chosen:
        if inst.get("pack_mode") == "existing":
            print(f"[{inst['id']}] curated pack in use (pack_mode=existing): not regenerated, no questions generated")
            continue
        pack, missing = build_pack(inst, a.data_root, year)
        if missing:
            print(f"[{inst['id']}] missing PDFs: {missing}")
        pack_path = PACK_DIR / f"{inst['id']}_{year}_vacancy_rules.json"
        pack_path.write_text(json.dumps(pack, ensure_ascii=False, indent=2), encoding="utf-8")
        n_rules = {v["code"]: sorted(v["requirements"]) for v in pack["vacancies"]}
        print(f"[{inst['id']}] pack: {pack_path}  rules found per vacancy: {n_rules}")
        build_vacancy_corpus.main(["--src", str(pack_path), "--out", str(STAGING / f"{inst['id']}_{year}"),
                                   "--prefix", f"{inst['id']}_{year}", "--all"])
        qfile = QUESTIONS_DIR / f"benchmark_{inst['id']}_{year}_questions.json"
        generate_vacancy_questions.main(["--src", str(pack_path), "--out", str(qfile), "--all"])


def cmd_decisions(a):
    out = build_decisions(load_registry(), a.data_root)
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    path = RESULTS_DIR / "human_decisions_counts.json"
    path.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(out["per_vacancy"], ensure_ascii=False, indent=1))
    print("written:", path)


def cmd_analyze(a):
    """Shared decision analysis for ALL institutions (see rag/decision_analysis.py)."""
    sys.path.insert(0, str(ROOT))
    from rag import decision_analysis
    decision_analysis.main(["--data-root", a.data_root] + (["--out", a.out] if a.out else []))


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build")
    b.add_argument("--data-root", required=True)
    b.add_argument("--inst", action="append")
    b.set_defaults(fn=cmd_build)
    d = sub.add_parser("decisions")
    d.add_argument("--data-root", required=True)
    d.set_defaults(fn=cmd_decisions)
    n = sub.add_parser("analyze", help="anonymised decision analysis + statistics for every institution")
    n.add_argument("--data-root", required=True)
    n.add_argument("--out")
    n.set_defaults(fn=cmd_analyze)
    a = ap.parse_args(argv)
    a.fn(a)


if __name__ == "__main__":
    main()
