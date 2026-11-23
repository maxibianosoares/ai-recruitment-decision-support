# Shared decision-analysis engine (all institutions)

One engine, one registry, one taxonomy. No institution has its own Python module.

```
knowledge_base/institutions/registry.json        who: institutions, notice PDFs, decision lists
knowledge_base/institutions/reason_taxonomy.json what: reason categories, class, OCR row patterns
knowledge_base/vacancy_rules/<id>_2026_vacancy_rules.json   requirements (rule packs, one per institution)
rag/decision_analysis.py                         the engine (parser, checks, statistics, anonymised output)
rag/institutions.py                              `build` (packs/corpus/questions), `analyze` (this engine)
rag/evaluation/test_decision_analysis.py         46 tests, synthetic data only
rag/evaluation/results/decision_analysis/        anonymised outputs
```

## Run it (local only; nothing is deployed)

PowerShell, from the project folder, venv active. `--data-root` is the folder that contains the unzipped
folders named in the registry (`0214ce09-result_Accpeted_rejected`, `9890de80-HNGV`, ...). OCR results are read
from `knowledge_base/ocr_cache` (git-ignored); a PDF is OCR-ed only if its cache file is missing.

```powershell
python -m rag.institutions analyze --data-root "D:\path\to\unzipped_datasets"
python -m unittest rag.evaluation.test_decision_analysis rag.evaluation.test_institutions
```

Outputs (all anonymised): `records_anonymized.csv` (one row per candidate row), `reasons_anonymized.csv`
(one row per stated reason), `stats_vacancy.csv`, `stats_institution.csv`, `summary.json`, `REPORT.md`.

## Architecture

1. **Registry** lists institutions. HNGV is an entry like the others, with `pack_mode: "existing"`: its curated
   14-rule pack and its hand-written gold questions are used as they are, and `build` never regenerates them.
2. **Rule packs** give the written requirements per vacancy (R02 age, R03 education, R04 experience, ...).
   The engine only reads them; institutions whose pack has fewer rules (IGT, PDHJ, Guarda Prisional) are
   compared through the notice text as well.
3. **Taxonomy** holds the OCR row-detection patterns and the reason categories, each with a class:
   `objective_rule` (age, minimum years), `document_verification` (signature, legalisation, missing copy),
   `professional_judgment` (relevance of experience). Every category carries example phrases, and a test checks
   that each example is classified as its own category.
4. **Engine** (`rag/decision_analysis.py`): split OCR pages -> detect candidate rows -> classify reasons ->
   compare each reason with the requirement -> anonymise -> statistics.
5. **Adding an institution** = one registry entry (+ the pack from `python -m rag.institutions build`, or an
   existing pack) and, if its wording differs, extra patterns in the taxonomy. A test builds a third institution
   from data only.

## What is compared with what

For each stated reason the engine records the evidence for the requirement (`pack:R02`, `notice_text`) and,
for age and experience, whether the stated number agrees with the limit in the pack. Anything uncertain or
unmatched is `needs_review` (never "error"): unreadable stated value, requirement absent from both pack and
notice, stated age inside the limit, unrecognised reason text, vacancy absent from the pack.

## Privacy

* Rows are processed in memory. Only enumerated values (category ids, counts, page, an irreversible letters-only
  row id) are written. Names, birth dates, ID and phone numbers are never read into a field.
* The writer refuses to write a file in which it finds a date, a digit run of 7+ or an e-mail address.
* Tests use invented names and numbers and check that none of them (or their parts) appears in any output.
* The OCR cache is git-ignored. Source PDFs are never modified.

## Limits (read before using the numbers in a paper)

* **Human decision analysis (A)** is what these files give. **Rule-based consistency (B)** is a check of the human
  reasons against the written requirements; it is not an evaluation of the rules engine on candidates, because the
  lists carry no structured candidate profile. **AI/RAG evaluation (C) is not measured**: there is no CV or profile
  linked to a decision, so no accuracy, precision, recall, F1 or human-AI agreement exists, and none is reported.
* Counts come from OCR of scanned tables, are unverified and can be too low or too high. Lists with no readable
  rows are reported as unavailable, not as zero. The "plausibility" column is a weak hint only.
* Only IGT has both admitted and excluded lists; Guarda Prisional has excluded lists only; PDHJ and HNGV have no
  decision lists in the provided data.
* Wilson 95% intervals are shown only for row-level proportions with n >= 10, treat rows as independent and
  ignore OCR loss.
* One candidate can have several reasons: rows and reason assignments are counted separately.
* The older `python -m rag.institutions decisions` command and `human_decisions_counts.json` are coarse and
  superseded by this engine; they are kept so existing tests and files keep working.

## Data needed to measure AI/RAG performance (C)

Anonymised, per candidate: a structured profile or CV text (no name, no ID), the vacancy code, the human decision
(admitted/excluded), the stated reason, and ideally a second independent human label. Without it, any claim about
AI accuracy or agreement with humans would be unsupported.
