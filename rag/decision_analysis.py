"""
Shared, configuration-driven analysis of published recruitment DECISIONS (admitted / excluded lists).

    python -m rag.decision_analysis --data-root <folder with the ZIP folders> [--out <dir>]
    python -m rag.institutions analyze --data-root <folder>        (same thing)

One engine for ALL institutions. Nothing here names an institution:
  * institutions, their notices and their decision lists come from
    knowledge_base/institutions/registry.json,
  * reason categories, their class (objective rule / document verification / professional
    judgment) and the OCR row-detection patterns come from
    knowledge_base/institutions/reason_taxonomy.json,
  * requirements come from the vacancy-rules packs (knowledge_base/vacancy_rules/*.json) and
    from the OCR text of the notice itself.
Adding an institution = a registry entry (and, if its wording differs, taxonomy patterns).

What this module measures (and what it does NOT):
  A. HUMAN DECISION ANALYSIS: counts of admitted / excluded rows and of the stated reasons.
  B. RULE-BASED CONSISTENCY: does each stated reason correspond to a requirement that is in the
     notice / pack, and (for age and experience) does the number agree? This is a check of the
     human reasons against the written requirements. It is NOT an evaluation of the rules engine
     on candidates, because the lists carry no structured candidate profile.
  C. AI/RAG evaluation is NOT possible from this data: there is no CV or profile linked to a
     decision. No accuracy, precision, recall, F1 or human-AI agreement is computed here.

Privacy: the OCR text of a list contains names, birth dates, ID and phone numbers. Rows are
processed in memory; only enumerated values (category ids, counts, page numbers, an irreversible
row id) are written. A final scan refuses to write a file that contains a long digit run, a date
or an e-mail. Uncertain rows are written as `unparsed` / `needs_review`, never guessed.
Standard library only.
"""

import argparse
import csv
import hashlib
import json
import math
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TAXONOMY_PATH = ROOT / "knowledge_base" / "institutions" / "reason_taxonomy.json"
PACK_DIR = ROOT / "knowledge_base" / "vacancy_rules"
OUT_DIR = ROOT / "rag" / "evaluation" / "results" / "decision_analysis"

CLASSES = ("objective_rule", "document_verification", "professional_judgment")
MIN_N_FOR_CI = 10          # Wilson interval is reported only for denominators of at least this size


# ------------------------------------------------------------------ taxonomy
def load_taxonomy(path=None):
    tax = json.loads(Path(path or TAXONOMY_PATH).read_text(encoding="utf-8"))
    validate_taxonomy(tax)
    return tax


def validate_taxonomy(tax):
    """Raise ValueError if the configuration is unusable (used at load time and by the tests)."""
    errs = []
    rd = tax.get("row_detection", {})
    for key in ("anchor_patterns", "footer_patterns", "non_row_line_patterns", "reason_marker_patterns"):
        if not rd.get(key):
            errs.append(f"row_detection.{key} missing")
        for p in rd.get(key, []):
            try:
                re.compile(p)
            except re.error as e:
                errs.append(f"row_detection.{key}: {p!r}: {e}")
    cats = tax.get("categories", {})
    if not cats:
        errs.append("no categories")
    for cid, c in cats.items():
        if c.get("class") not in CLASSES:
            errs.append(f"{cid}: class must be one of {CLASSES}")
        req = c.get("requirement")
        if req is not None and not re.fullmatch(r"R\d{2}", req):
            errs.append(f"{cid}: requirement must be null or R<nn>")
        if not c.get("patterns"):
            errs.append(f"{cid}: no patterns")
        if not c.get("examples"):
            errs.append(f"{cid}: no examples")
        for key in ("patterns", "notice_evidence"):
            for p in c.get(key, []):
                try:
                    re.compile(p)
                except re.error as e:
                    errs.append(f"{cid}.{key}: {p!r}: {e}")
        num = c.get("numeric")
        if num and num.get("kind") not in ("stated_age_over_max", "stated_age_under_min", "stated_years_equals_min"):
            errs.append(f"{cid}: unknown numeric kind")
    if errs:
        raise ValueError("invalid reason taxonomy: " + "; ".join(errs))


class Compiled:
    """Taxonomy with compiled regexes."""

    def __init__(self, tax):
        validate_taxonomy(tax)
        rd = tax["row_detection"]
        flags = re.I
        self.anchor = [re.compile(p, flags) for p in rd["anchor_patterns"]]
        self.footer = [re.compile(p, flags) for p in rd["footer_patterns"]]
        self.non_row = [re.compile(p, flags) for p in rd["non_row_line_patterns"]]
        self.marker = [re.compile(p, flags) for p in rd["reason_marker_patterns"]]
        self.cats = {}
        for cid, c in tax["categories"].items():
            self.cats[cid] = {
                "class": c["class"], "requirement": c.get("requirement"),
                "patterns": [re.compile(p, flags) for p in c["patterns"]],
                "notice_evidence": [re.compile(p, flags) for p in c.get("notice_evidence", [])],
                "numeric": c.get("numeric"),
                "value_re": re.compile(c["numeric"]["value_regex"], flags) if c.get("numeric") else None,
            }


# ------------------------------------------------------------------ OCR text -> rows (in memory only)
_PAGE_MARK = re.compile(r"^(?:<<<PAGE\s+(\S+?)>>>|={3,}PAGE\s+(\S+?)={3,})\s*$", re.M)


def split_pages(text):
    """[(page_number, text)] from OCR text that carries '<<<PAGE p-1.png>>>' or '=====PAGE p-1.png=====' markers."""
    marks = list(_PAGE_MARK.finditer(text))
    if not marks:
        return [(1, text)]
    pages = []
    for i, m in enumerate(marks):
        name = m.group(1) or m.group(2) or ""
        num = re.search(r"(\d+)", name)
        end = marks[i + 1].start() if i + 1 < len(marks) else len(text)
        pages.append((int(num.group(1)) if num else i + 1, text[m.end():end]))
    return pages


def detect_rows(page_text, comp):
    """Row texts (kept in memory only) with how each row was anchored: [(text, 'date'|'reason_phrase')]."""
    rows, cur, kind = [], None, None
    for line in page_text.splitlines():
        if any(p.search(line) for p in comp.footer):
            break                                   # signatures / place-and-date: the table is over
        if any(p.search(line) for p in comp.non_row):
            continue
        a_date = comp.anchor[0].search(line)
        a_phrase = (not a_date) and any(p.search(line) for p in comp.anchor[1:])
        # A reason phrase starts a NEW row only if the current row already has its reason; otherwise it is the
        # wrapped text of the observation column of the current (date-anchored) row.
        starts_row = a_date or (a_phrase and (cur is None or any(p.search(cur) for p in comp.marker)))
        if starts_row:
            if cur is not None:
                rows.append((cur, kind))
            cur, kind = line, ("date" if a_date else "reason_phrase")
        elif cur is not None and line.strip():
            cur += "\n" + line
    if cur is not None:
        rows.append((cur, kind))
    return rows


_ROW_NUMBER = re.compile(r"^\W{0,4}(\d{1,3})\s*[|.\]]", re.M)


def visible_row_numbers(text):
    """Highest row number (the 'No' column) the OCR managed to read, or None. A plausibility hint only: it is
    an aggregate, never a person-level value."""
    nums = [int(m.group(1)) for m in _ROW_NUMBER.finditer(text)]
    nums = [n for n in nums if 1 <= n <= 999]
    return max(nums) if nums else None


def classify_row(row_text, comp):
    """[(category_id, stated_value|None)] for the reasons recognised in one row."""
    found = []
    for cid, c in comp.cats.items():
        if any(p.search(row_text) for p in c["patterns"]):
            val = None
            if c["value_re"]:
                m = c["value_re"].search(row_text)
                if m:
                    g = next((x for x in m.groups() if x), None)
                    val = int(g) if g and g.isdigit() else None
                    if val is not None and c["numeric"]["kind"].startswith("stated_age") and not 14 <= val <= 80:
                        val = None
            found.append((cid, val))
    return found


# ------------------------------------------------------------------ requirement comparison
def check_reason(cid, stated, comp, vacancy, notice_text):
    """Compare one stated reason with the written requirements. Returns (status, evidence, review_reasons)."""
    c = comp.cats[cid]
    reqs = (vacancy or {}).get("requirements", {})
    evidence, review = [], []
    if c["requirement"] and c["requirement"] in reqs:
        evidence.append(f"pack:{c['requirement']}")
    if notice_text and any(p.search(notice_text) for p in c["notice_evidence"]):
        evidence.append("notice_text")
    if vacancy is None:
        review.append("vacancy_not_in_pack")
    if not evidence:
        review.append("requirement_not_found_in_pack_or_notice")
    num = c["numeric"]
    if num:
        kind = num["kind"]
        if stated is None:
            review.append("stated_value_not_readable")
        elif kind == "stated_age_over_max":
            mx = reqs.get("R02", {}).get("max_age")
            if mx is None:
                review.append("limit_not_in_pack")
            elif stated <= mx:
                review.append("stated_value_within_limit")
        elif kind == "stated_age_under_min":
            mn = reqs.get("R02", {}).get("min_age")
            if mn is None:
                review.append("limit_not_in_pack")
            elif stated >= mn:
                review.append("stated_value_within_limit")
        elif kind == "stated_years_equals_min":
            mm = reqs.get("R04", {}).get("min_months")
            if mm is None:
                review.append("limit_not_in_pack")
            elif stated * 12 != mm:
                review.append("stated_threshold_differs_from_pack")
    return ("consistent" if not review else "needs_review"), evidence, review


# ------------------------------------------------------------------ one list
_ID_ALPHABET = "ghjkmnpqrstvwxyz"


def row_id(source_stem, page, index):
    """Irreversible, letters-only row identifier: traceable to (file, page, row) only by someone who has the file."""
    n = int(hashlib.sha256(f"{source_stem}|{page}|{index}".encode()).hexdigest()[:12], 16)
    out = ""
    for _ in range(10):
        out += _ID_ALPHABET[n % 16]
        n //= 16
    return "r" + out


def parse_list(text, kind, comp, source_file, vacancy=None, notice_text=""):
    """Anonymous records for one admitted/excluded list. kind: 'admitted' | 'excluded'. No text is kept."""
    stem = Path(source_file).stem
    records, reasons = [], []
    for page, ptext in split_pages(text):
        for idx, (rtext, anchor) in enumerate(detect_rows(ptext, comp), start=1):
            rid = row_id(stem, page, idx)
            rec = {"row_id": rid, "decision": kind, "source_file": Path(source_file).name, "page": page,
                   "row_in_page": idx, "anchor": anchor, "parse_status": "listed", "n_reasons": 0,
                   "classes": [], "categories": [], "check_status": "not_applicable", "review_reasons": []}
            if kind == "excluded":
                found = classify_row(rtext, comp)
                if not found:
                    rec["parse_status"] = "unparsed"
                    rec["check_status"] = "needs_review"
                    has_marker = any(p.search(rtext) for p in comp.marker)
                    rec["review_reasons"] = ["reason_not_recognised" if has_marker else "no_reason_text_in_ocr"]
                else:
                    rec["parse_status"] = "classified"
                    status_all, rev_all = "consistent", []
                    for cid, val in found:
                        st, ev, rev = check_reason(cid, val, comp, vacancy, notice_text)
                        reasons.append({"row_id": rid, "category": cid, "class": comp.cats[cid]["class"],
                                        "requirement": comp.cats[cid]["requirement"] or "",
                                        "check_status": st, "evidence": ";".join(ev),
                                        "review_reasons": ";".join(rev)})
                        if st != "consistent":
                            status_all = "needs_review"
                            rev_all += rev
                    rec["n_reasons"] = len(found)
                    rec["categories"] = sorted({c for c, _ in found})
                    rec["classes"] = sorted({comp.cats[c]["class"] for c, _ in found})
                    rec["check_status"] = status_all
                    rec["review_reasons"] = sorted(set(rev_all))
            records.append(rec)
    return records, reasons


# ------------------------------------------------------------------ statistics
def wilson(k, n, z=1.96):
    """Wilson score interval for a proportion k/n (95% by default). Returns (low, high) as fractions."""
    if n <= 0:
        return None
    p = k / n
    d = 1 + z * z / n
    centre = (p + z * z / (2 * n)) / d
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return max(0.0, centre - half), min(1.0, centre + half)


def prop(k, n):
    """{'k','n','pct','wilson95'}; the interval only when n >= MIN_N_FOR_CI."""
    if not n:
        return {"k": k, "n": n, "pct": None, "wilson95": None}
    ci = wilson(k, n) if n >= MIN_N_FOR_CI else None
    return {"k": k, "n": n, "pct": round(100 * k / n, 1),
            "wilson95": [round(100 * ci[0], 1), round(100 * ci[1], 1)] if ci else None}


def summarise(records, reasons_by_row):
    """Statistics for one group of records (a vacancy or an institution). Counts of ROWS and of REASONS are separate."""
    adm = [r for r in records if r["decision"] == "admitted"]
    exc = [r for r in records if r["decision"] == "excluded"]
    cls = [r for r in exc if r["parse_status"] == "classified"]
    unp = [r for r in exc if r["parse_status"] == "unparsed"]
    by_cat, by_class = Counter(), Counter()
    for r in cls:
        for rs in reasons_by_row.get(r["row_id"], []):
            by_cat[rs["category"]] += 1
            by_class[rs["class"]] += 1
    row_class = {c: sum(1 for r in cls if c in r["classes"]) for c in CLASSES}
    row_cat = Counter(c for r in cls for c in r["categories"])
    rev_counter = Counter(x for r in exc for x in r["review_reasons"])
    consistent = sum(1 for r in exc if r["check_status"] == "consistent")
    out = {
        "admitted_rows": len(adm), "excluded_rows": len(exc),
        "excluded_classified_rows": len(cls), "excluded_unparsed_rows": len(unp),
        "classified_fraction": prop(len(cls), len(exc)),
        "reason_assignments": sum(by_cat.values()),
        "reasons_by_category": dict(sorted(by_cat.items())),
        "reasons_by_class": {c: by_class.get(c, 0) for c in CLASSES},
        "rows_with_reason_in_class": {c: prop(row_class[c], len(cls)) for c in CLASSES},
        "rows_with_reason_category": {c: prop(n, len(cls)) for c, n in sorted(row_cat.items())},
        "rows_consistent_with_requirement": prop(consistent, len(exc)),
        "rows_needs_review": prop(len(exc) - consistent, len(exc)),
        "review_reasons": dict(sorted(rev_counter.items())),
        "anchor_basis": dict(Counter(r["anchor"] for r in records)),
    }
    if adm and exc:
        out["excluded_share_of_listed_rows"] = dict(prop(len(exc), len(exc) + len(adm)),
                                                    indicative_only=True)
    return out


# ------------------------------------------------------------------ orchestration
def _pack_vacancies(inst, pack_dir=None):
    """{code: vacancy dict} from the institution's rules pack (registry 'pack' name, else <id>_<year>)."""
    year = inst.get("_year")
    name = inst.get("pack") or f"{inst['id']}_{year}_vacancy_rules.json"
    path = Path(pack_dir or PACK_DIR) / name
    if not path.exists():
        return {}, None
    pack = json.loads(path.read_text(encoding="utf-8"))
    return {v["code"]: v for v in pack.get("vacancies", [])}, name


def analyze(reg, data_root, tax=None, text_provider=None, pack_dir=None):
    """Run the shared analysis for every institution in the registry. Returns the full result (no PII)."""
    comp = Compiled(tax or load_taxonomy())
    if text_provider is None:
        from rag import institutions as I
        text_provider = I.pdf_text
    year = reg.get("year")
    dec = reg.get("decisions", {})
    dec_base = Path(data_root) / dec.get("dir", "")
    code_to_inst = {}
    for inst in reg["institutions"]:
        inst["_year"] = year
        for code in inst["notices"].values():
            code_to_inst[code] = inst

    all_records, all_reasons, lists, institutions = [], [], [], {}
    per_vac_records = defaultdict(list)
    for inst in reg["institutions"]:
        vac_map, pack_name = _pack_vacancies(inst, pack_dir)
        notice_texts = {}
        base = Path(data_root) / inst["notices_dir"]
        for fname, code in inst["notices"].items():
            p = base / fname
            if p.exists() or _text_available(text_provider, p):
                notice_texts[code] = text_provider(p)
        institutions[inst["id"]] = {"label": inst["label"], "pack": pack_name,
                                    "notices_registered": len(inst["notices"]),
                                    "notices_readable": len(notice_texts),
                                    "vacancies_in_pack": len(vac_map),
                                    "decision_lists": 0}
        inst["_vac_map"], inst["_notice_texts"] = vac_map, notice_texts

    for fname, (code, kind) in dec.get("files", {}).items():
        inst = code_to_inst.get(code)
        if inst is None:
            lists.append({"source_file": fname, "vacancy": code, "kind": kind, "status": "vacancy_not_in_registry"})
            continue
        p = dec_base / fname
        if not (p.exists() or _text_available(text_provider, p)):
            lists.append({"source_file": fname, "vacancy": code, "institution": inst["id"], "kind": kind,
                          "status": "source_unavailable"})
            continue
        text = text_provider(p)
        recs, reas = parse_list(text, kind, comp, fname, inst["_vac_map"].get(code), inst["_notice_texts"].get(code, ""))
        for r in recs:
            r["institution"], r["vacancy"] = inst["id"], code
        all_records += recs
        all_reasons += reas
        per_vac_records[(inst["id"], code)] += recs
        institutions[inst["id"]]["decision_lists"] += 1
        vis = visible_row_numbers(text)
        entry = {"source_file": fname, "vacancy": code, "institution": inst["id"], "kind": kind,
                 "pages": len(split_pages(text)), "rows_detected": len(recs),
                 "max_row_number_visible_in_ocr": vis,
                 "status": "rows_detected" if recs else "no_rows_detected_in_ocr"}
        if vis and len(recs) > 1.2 * vis:
            entry["plausibility"] = "rows_detected_exceed_visible_numbering"
        elif vis and len(recs) < 0.8 * vis:
            entry["plausibility"] = "rows_detected_below_visible_numbering"
        lists.append(entry)

    reasons_by_row = defaultdict(list)
    for rs in all_reasons:
        reasons_by_row[rs["row_id"]].append(rs)

    vac_stats, inst_stats = {}, {}
    inst_records = defaultdict(list)
    for (iid, code), recs in sorted(per_vac_records.items()):
        s = summarise(recs, reasons_by_row)
        for kind in ("admitted", "excluded"):
            entries = [l for l in lists if l.get("vacancy") == code and l.get("kind") == kind]
            if not entries:
                st = "no_list_provided"
            elif any(l.get("rows_detected") for l in entries):
                st = "rows_detected"
            else:
                st = "no_rows_detected_in_ocr"
            s[f"{kind}_status"] = st
            if st != "rows_detected":                  # unavailable is not zero
                s[f"{kind}_rows"] = None
        vac_stats[code] = dict(s, institution=iid)
        inst_records[iid] += recs
    for inst in reg["institutions"]:
        iid = inst["id"]
        if inst_records.get(iid):
            inst_stats[iid] = dict(summarise(inst_records[iid], reasons_by_row), decisions_available=True)
            mine = [l for l in lists if l.get("institution") == iid]
            inst_stats[iid]["lists_total"] = len(mine)
            inst_stats[iid]["lists_unreadable_in_ocr"] = sum(1 for l in mine if not l.get("rows_detected"))
            inst_stats[iid]["kinds_provided"] = sorted({l["kind"] for l in mine})
        else:
            inst_stats[iid] = {"decisions_available": False,
                               "note": "no readable admitted/excluded list for this institution in the provided data"}
        inst_stats[iid].update(institutions[iid])
    return {"taxonomy_version": load_taxonomy_version(tax), "records": all_records, "reasons": all_reasons,
            "lists": lists, "vacancy_stats": vac_stats, "institution_stats": inst_stats}


def _text_available(provider, path):
    """True if the provider can serve this path (e.g. an OCR cache hit) without the PDF being present.
    The default provider (institutions.pdf_text) is not called when neither the PDF nor its OCR cache file exists,
    so a missing source never starts pdftotext/OCR or prints tool errors."""
    if getattr(provider, "__name__", "") == "pdf_text":
        from rag import institutions as I
        if not Path(path).exists() and not (I.OCR_CACHE / (Path(path).stem + ".txt")).exists():
            return False
    try:
        return bool(provider(path))
    except Exception:
        return False


def load_taxonomy_version(tax):
    try:
        return (tax or json.loads(TAXONOMY_PATH.read_text(encoding="utf-8"))).get("version")
    except Exception:
        return None


# ------------------------------------------------------------------ privacy scan + writing
_PII_PATTERNS = [
    (re.compile(r"\d{7,}"), "long digit run (ID or phone number)"),
    (re.compile(r"\b\d{1,2}\s*[/\-.]\s*\d{1,2}\s*[/\-.]\s*(?:19|20)\d{2}\b"), "date"),
    (re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+"), "e-mail address"),
]


def pii_findings(text):
    return [label for rx, label in _PII_PATTERNS if rx.search(text)]


def _csv_text(rows, fields):
    import io
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=fields, lineterminator="\n", extrasaction="ignore")
    w.writeheader()
    for r in rows:
        w.writerow({k: (";".join(v) if isinstance(v, list) else v) for k, v in r.items() if k in fields})
    return buf.getvalue()


def _flat_stats(stats_by_key, key_name):
    rows = []
    for key, s in stats_by_key.items():
        r = {key_name: key}
        for k, v in s.items():
            if isinstance(v, dict) and "k" in v:
                r[k + "_k"], r[k + "_n"], r[k + "_pct"] = v["k"], v["n"], v["pct"]
                r[k + "_wilson_low"] = v["wilson95"][0] if v.get("wilson95") else ""
                r[k + "_wilson_high"] = v["wilson95"][1] if v.get("wilson95") else ""
            elif not isinstance(v, (dict, list)):
                r[k] = v
        for c in CLASSES:
            if "reasons_by_class" in s:
                r[f"reasons_{c}"] = s["reasons_by_class"].get(c, 0)
        rows.append(r)
    return rows


REPORT_LIMITS = """## What these numbers are, and are not
- **A. Human decision analysis** (this report): counts of admitted/excluded rows and of the stated reasons,
  read from OCR of scanned lists.
- **B. Rule-based consistency**: whether each stated reason matches a requirement written in the notice or the rules
  pack, and whether stated ages/years agree with the limits. This is NOT an evaluation of the rules engine on
  candidates: the lists contain no structured candidate profile.
- **C. AI/RAG evaluation: not measured.** There is no CV or profile linked to a decision, so no accuracy,
  precision, recall, F1 or human-AI agreement exists for this data.
- Row counts are OCR-derived and UNVERIFIED: rows can be missed (OCR lost them) or split/merged. The plausibility
  column compares the count with the highest row number the OCR could read; it is only a weak hint because the "No"
  column is rarely read. A row without a recognisable reason is `unparsed`, never guessed. `needs_review` means
  uncertain or unmatched, not "wrong".
- "Rows" (candidates) and "reason assignments" differ: one candidate can have several reasons.
- Wilson 95% intervals are given only for row-level proportions with n >= 10. They treat rows as independent and
  ignore OCR loss, so they are optimistic.
- Institutions or vacancies without a readable list are reported as unavailable, not as zero.
"""


def render_report(result):
    L = ["# Human decision analysis (anonymised, OCR-derived)", "",
         f"Taxonomy version: {result['taxonomy_version']}. Generated by `python -m rag.decision_analysis`.", ""]
    L.append("## Lists read")
    L.append("| list file | vacancy | kind | pages | rows detected | highest row no. read by OCR | status | plausibility |")
    L.append("|---|---|---|---|---|---|---|---|")
    for l in result["lists"]:
        L.append(f"| {l['source_file']} | {l['vacancy']} | {l['kind']} | {l.get('pages', '')} | {l.get('rows_detected', '')} | "
                 f"{l.get('max_row_number_visible_in_ocr') or ''} | {l['status']} | {l.get('plausibility', '')} |")
    L += ["", "## Institutions"]
    L.append("| institution | decisions available | admitted rows | excluded rows | classified | unparsed | consistent with requirement | needs review |")
    L.append("|---|---|---|---|---|---|---|---|")

    def cell(p):
        if not p or p.get("pct") is None:
            return "n/a"
        ci = f" [{p['wilson95'][0]}-{p['wilson95'][1]}]" if p.get("wilson95") else ""
        return f"{p['k']}/{p['n']} = {p['pct']}%{ci}"

    for iid, s in result["institution_stats"].items():
        if s.get("decisions_available"):
            adm = s["admitted_rows"] if "admitted" in s.get("kinds_provided", []) else "no list provided"
            L.append(f"| {iid} | yes | {adm} | {s['excluded_rows'] if 'excluded' in s.get('kinds_provided', []) else 'no list provided'} | {s['excluded_classified_rows']} | "
                     f"{s['excluded_unparsed_rows']} | {cell(s['rows_consistent_with_requirement'])} | {cell(s['rows_needs_review'])} |")
        else:
            L.append(f"| {iid} | no (data unavailable) | - | - | - | - | - | - |")
    L += ["", "## Reason classes (rows with at least one reason in the class, among classified excluded rows)"]
    for iid, s in result["institution_stats"].items():
        if s.get("decisions_available"):
            L.append(f"- **{iid}**: " + "; ".join(f"{c}: {cell(s['rows_with_reason_in_class'][c])}" for c in CLASSES)
                     + f". Reason assignments: {s['reason_assignments']} (rows: {s['excluded_classified_rows']}).")
    L += ["", "## Vacancies"]
    L.append("| vacancy | institution | admitted | excluded | classified | unparsed | needs review |")
    L.append("|---|---|---|---|---|---|---|")
    for code, s in result["vacancy_stats"].items():
        adm = s["admitted_rows"] if s["admitted_rows"] is not None else s["admitted_status"]
        exc = s["excluded_rows"] if s["excluded_rows"] is not None else s["excluded_status"]
        L.append(f"| {code} | {s['institution']} | {adm} | {exc} | "
                 f"{s['excluded_classified_rows']} | {s['excluded_unparsed_rows']} | {cell(s['rows_needs_review'])} |")
    L += ["", REPORT_LIMITS]
    return "\n".join(L) + "\n"


def write_outputs(result, out_dir=None):
    """Write anonymised outputs; refuse to write anything in which the PII scan finds a hit."""
    out = Path(out_dir or OUT_DIR)
    rec_fields = ["row_id", "institution", "vacancy", "decision", "source_file", "page", "row_in_page", "anchor",
                  "parse_status", "n_reasons", "classes", "categories", "check_status", "review_reasons"]
    reason_fields = ["row_id", "category", "class", "requirement", "check_status", "evidence", "review_reasons"]
    vs = _flat_stats(result["vacancy_stats"], "vacancy")
    ins = _flat_stats(result["institution_stats"], "institution")
    files = {
        "records_anonymized.csv": _csv_text(result["records"], rec_fields),
        "reasons_anonymized.csv": _csv_text(result["reasons"], reason_fields),
        "stats_vacancy.csv": _csv_text(vs, sorted({k for r in vs for k in r}, key=lambda k: (k != "vacancy", k))),
        "stats_institution.csv": _csv_text(ins, sorted({k for r in ins for k in r}, key=lambda k: (k != "institution", k))),
        "summary.json": json.dumps({"taxonomy_version": result["taxonomy_version"], "lists": result["lists"],
                                    "institution_stats": result["institution_stats"],
                                    "vacancy_stats": result["vacancy_stats"]}, ensure_ascii=False, indent=2),
        "REPORT.md": render_report(result),
    }
    for name, text in files.items():
        hits = pii_findings(text)
        if hits:
            raise RuntimeError(f"refusing to write {name}: possible personal data ({', '.join(hits)})")
    out.mkdir(parents=True, exist_ok=True)
    for name, text in files.items():
        (out / name).write_text(text, encoding="utf-8")
    return sorted(files)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--data-root", required=True, help="folder that contains the ZIP folders named in the registry")
    ap.add_argument("--out", default=None, help="output folder (default rag/evaluation/results/decision_analysis)")
    ap.add_argument("--taxonomy", default=None)
    a = ap.parse_args(argv)
    from rag import institutions as I
    result = analyze(I.load_registry(), a.data_root, load_taxonomy(a.taxonomy))
    written = write_outputs(result, a.out)
    print("written:", ", ".join(written), "->", a.out or OUT_DIR)
    for iid, s in result["institution_stats"].items():
        if s.get("decisions_available"):
            print(f"[{iid}] admitted rows {s['admitted_rows']}, excluded rows {s['excluded_rows']} "
                  f"(classified {s['excluded_classified_rows']}, unparsed {s['excluded_unparsed_rows']})")
        else:
            print(f"[{iid}] decisions unavailable")


if __name__ == "__main__":
    main()
