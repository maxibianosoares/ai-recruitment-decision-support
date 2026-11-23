"""Tests for rag/decision_analysis.py. Synthetic text only: no real PDF, no real OCR, no model, no network.

Groups: configuration (taxonomy + registry), parser, requirement comparison, statistics, privacy, integration.
"""
import copy
import hashlib
import json
import re
import tempfile
import unittest
from pathlib import Path

from rag import decision_analysis as D
from rag import institutions as I

# ---- synthetic material (invented names/numbers; nothing here is real) --------------------------------
FAKE_NAME_1, FAKE_NAME_2, FAKE_NAME_3 = "Zorbalo Quentrix", "Mivasa Trelupo", "Ganduro Fexilma"
FAKE_ID, FAKE_PHONE = "998877665", "70001234"

EXCLUDED_TEXT = f"""<<<PAGE p-1.png>>>
PUBLICAÇÃO DA LISTA DOS CANDIDATOS EXCLUÍDOS
Ref. do concurso : XYZ/1/2026
Data: 05/10/2026
| No | Naran | Data moris | BI | Telemovel | Observasaun |
| 1 | {FAKE_NAME_1} | Dili, 01/02/1990 | {FAKE_ID} | {FAKE_PHONE} | La Admitidu tamba CV Rekerente la Assina no Diploma la Legaliza husi Ministeriu.
| 2 | {FAKE_NAME_2} | Dili, 03/04/1980 | {FAKE_ID} | {FAKE_PHONE} | La Admitidu tamba idade boot liu (44) anos.
{FAKE_NAME_3} 12/12/2001 {FAKE_ID} | La Admitidu tamba algo que ninguem sabe
la liu tamba esperensia la to'o tinan 2
Dili,......de Setembro de 2026
Presidente do júri {FAKE_NAME_1}
<<<PAGE p-2.png>>>
| 3 | {FAKE_NAME_2} | Dili, 05/06/1995 | {FAKE_ID} | {FAKE_PHONE} | tamba BI la iha.
"""

ADMITTED_TEXT = f"""=====PAGE p-1.png=====
Lista dos admitidos
Dia: 01/11/2026
Horas: 09:00
{FAKE_NAME_1} 01/02/1990 {FAKE_ID}
{FAKE_NAME_2} 03/04/1991 {FAKE_ID}
"""

VACANCY = {"code": "XYZ/1/2026", "requirements": {"R02": {"min_age": 18, "max_age": 35},
                                                  "R04": {"min_months": 24}, "R03": {"required_level": "licenciatura"}}}
NOTICE = "O CV deve ser assinado. Diploma legalizado. Experiência mínima 2 anos. Idade 18 a 35 anos. Karta rekerimentu. BI."


def synthetic_registry():
    return {
        "year": 2026,
        "institutions": [
            {"id": "alpha", "label": "Alpha Institution", "notices_dir": "alpha_notices",
             "notices": {"n1.pdf": "XYZ/1/2026"}},
            {"id": "beta", "label": "Beta Institution (no decisions)", "notices_dir": "beta_notices",
             "notices": {"b1.pdf": "BBB/1/2026"}},
        ],
        "decisions": {"dir": "alpha_results",
                      "files": {"x-excluded.pdf": ["XYZ/1/2026", "excluded"],
                                "x-admitted.pdf": ["XYZ/1/2026", "admitted"]}},
    }


def provider(path):
    name = Path(path).name
    return {"x-excluded.pdf": EXCLUDED_TEXT, "x-admitted.pdf": ADMITTED_TEXT, "n1.pdf": NOTICE,
            "b1.pdf": "Notice text of the second institution."}.get(name, "")


def write_pack(directory, code="XYZ/1/2026"):
    pack = {"vacancies": [dict(VACANCY, code=code)]}
    (Path(directory) / "alpha_2026_vacancy_rules.json").write_text(json.dumps(pack), encoding="utf-8")


def run_analysis(reg=None):
    d = tempfile.mkdtemp()
    write_pack(d)
    return D.analyze(reg or synthetic_registry(), "/nonexistent", D.load_taxonomy(), text_provider=provider, pack_dir=d)


# ======================================================================================================
class Configuration(unittest.TestCase):
    def test_taxonomy_loads_and_validates(self):
        tax = D.load_taxonomy()
        self.assertGreaterEqual(len(tax["categories"]), 10)
        for cid, c in tax["categories"].items():
            self.assertIn(c["class"], D.CLASSES, cid)

    def test_every_example_is_classified_as_its_own_category(self):
        tax = D.load_taxonomy()
        comp = D.Compiled(tax)
        for cid, c in tax["categories"].items():
            for ex in c["examples"]:
                found = [x for x, _ in D.classify_row(ex, comp)]
                self.assertIn(cid, found, f"{cid}: example {ex!r} -> {found}")

    def test_invalid_taxonomy_is_rejected(self):
        tax = copy.deepcopy(D.load_taxonomy())
        tax["categories"]["cv_not_signed"]["class"] = "made_up_class"
        with self.assertRaises(ValueError):
            D.validate_taxonomy(tax)
        tax = copy.deepcopy(D.load_taxonomy())
        tax["categories"]["cv_not_signed"]["patterns"] = ["(unclosed"]
        with self.assertRaises(ValueError):
            D.validate_taxonomy(tax)
        tax = copy.deepcopy(D.load_taxonomy())
        del tax["categories"]["cv_not_signed"]["examples"]
        with self.assertRaises(ValueError):
            D.validate_taxonomy(tax)

    def test_all_three_classes_are_used(self):
        used = {c["class"] for c in D.load_taxonomy()["categories"].values()}
        self.assertEqual(used, set(D.CLASSES))

    def test_registry_is_consistent_and_contains_hngv_with_existing_pack(self):
        reg = I.load_registry()
        ids = [i["id"] for i in reg["institutions"]]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertIn("hngv", ids)
        hngv = next(i for i in reg["institutions"] if i["id"] == "hngv")
        self.assertEqual(hngv.get("pack_mode"), "existing")
        codes = [c for i in reg["institutions"] for c in i["notices"].values()]
        self.assertEqual(len(codes), len(set(codes)), "vacancy codes must be unique across institutions")
        for inst in reg["institutions"]:                           # every institution has a pack file
            self.assertTrue((D.PACK_DIR / f"{inst['id']}_{reg['year']}_vacancy_rules.json").exists(), inst["id"])
        for fname, (code, kind) in reg["decisions"]["files"].items():
            self.assertIn(code, codes)
            self.assertIn(kind, ("admitted", "excluded"))

    def test_build_does_not_regenerate_existing_hngv_pack(self):
        pack = D.PACK_DIR / "hngv_2026_vacancy_rules.json"
        before = hashlib.sha256(pack.read_bytes()).hexdigest()
        import argparse
        I.cmd_build(argparse.Namespace(data_root="/nonexistent", inst=["hngv"]))
        self.assertEqual(before, hashlib.sha256(pack.read_bytes()).hexdigest())

    def test_new_institution_needs_configuration_only(self):
        """A third institution is added purely as data (registry entry + list text): no new Python module."""
        reg = synthetic_registry()
        reg["institutions"].append({"id": "gamma", "label": "Gamma", "notices_dir": "g", "notices": {"g1.pdf": "GGG/1/2026"}})
        reg["decisions"]["files"]["g-excluded.pdf"] = ["GGG/1/2026", "excluded"]

        def prov(path):
            if Path(path).name == "g-excluded.pdf":
                return "<<<PAGE p-1.png>>>\n| 1 | Ana Exemplo | 01/01/1990 | la liu tamba esperensia laiha\n"
            return provider(path)
        d = tempfile.mkdtemp()
        write_pack(d)
        res = D.analyze(reg, "/x", D.load_taxonomy(), text_provider=prov, pack_dir=d)
        self.assertTrue(res["institution_stats"]["gamma"]["decisions_available"])
        self.assertEqual(res["institution_stats"]["gamma"]["excluded_rows"], 1)
        self.assertEqual(res["vacancy_stats"]["GGG/1/2026"]["excluded_classified_rows"], 1)


# ======================================================================================================
class Parser(unittest.TestCase):
    def setUp(self):
        self.comp = D.Compiled(D.load_taxonomy())

    def test_page_markers_of_both_ocr_formats(self):
        self.assertEqual([p for p, _ in D.split_pages("<<<PAGE p-1.png>>>\na\n<<<PAGE p-2.png>>>\nb")], [1, 2])
        self.assertEqual([p for p, _ in D.split_pages("=====PAGE p-3.png=====\na")], [3])
        self.assertEqual(D.split_pages("no markers")[0][0], 1)

    def test_rows_anchored_by_date_continuation_and_footer(self):
        text = (f"HEADER {FAKE_NAME_1} 02/02/2000 should be ignored? no: header precedes\n"
                "| 1 | A | 01/02/1990 | la admitidu tamba CV la asina\nwrapped second line\n"
                "| 2 | B | 03/04/1980 | tamba BI la iha\n"
                "Dili,......de Setembro de 2026\n| 3 | C | 05/05/1985 | tamba never read after footer\n")
        rows = D.detect_rows(text, self.comp)
        self.assertEqual([k for _, k in rows], ["date", "date", "date"])      # first line anchors too (it has a date)
        self.assertEqual(len(rows), 3)
        self.assertIn("wrapped second line", rows[1][0])
        self.assertNotIn("never read", " ".join(r for r, _ in rows))

    def test_footer_does_not_fire_on_birth_place_dili(self):
        text = "x\nDili, 01/02/1990 | la liu tamba esperensia laiha\nDili, 02/03/1991 | tamba BI la iha\n"
        rows = D.detect_rows(text, self.comp)
        self.assertEqual(len(rows), 2)

    def test_header_label_lines_with_dates_are_not_rows(self):
        text = "Data: 05/10/2026\nDia: 06/10/2026\nHoras: 09:00\n| 1 | A | 01/02/1990 | tamba BI la iha\n"
        self.assertEqual(len(D.detect_rows(text, self.comp)), 1)

    def test_reason_phrase_rows_when_dates_are_missing(self):
        text = "la liu tamba esperensia laiha\nla liu tamba esperensia la to'o tinan 2\nla liu tamba area servisu la relevante\n"
        rows = D.detect_rows(text, self.comp)
        self.assertEqual([k for _, k in rows], ["reason_phrase"] * 3)

    def test_wrapped_reason_phrase_stays_in_the_date_row(self):
        text = "| 1 | A | 01/02/1990 | 77 |\nLa Admitidu tamba CV la asina\n"      # reason wraps to the next line
        rows = D.detect_rows(text, self.comp)
        self.assertEqual(len(rows), 1)

    def test_classify_multi_label_and_values(self):
        got = dict(D.classify_row("tamba CV la Assina no Diploma la Legaliza husi MESCC", self.comp))
        self.assertEqual(set(got), {"cv_not_signed", "diploma_not_legalised"})
        self.assertEqual(dict(D.classify_row("idade boot liu (36) anos", self.comp))["age_over_limit"], 36)
        self.assertEqual(dict(D.classify_row("esperensia la to'o tinan 2", self.comp))["experience_below_minimum"], 2)
        self.assertEqual(dict(D.classify_row("idade boot liu (7) anos", self.comp))["age_over_limit"], None)  # implausible age ignored
        self.assertEqual(D.classify_row("texto sem nada reconhecivel", self.comp), [])

    def test_unrecognised_row_is_unparsed_not_guessed(self):
        recs, reasons = D.parse_list("x\n| 1 | A | 01/02/1990 | La Admitidu tamba razão desconhecida\n", "excluded", self.comp, "f.pdf")
        self.assertEqual(recs[0]["parse_status"], "unparsed")
        self.assertEqual(recs[0]["check_status"], "needs_review")
        self.assertEqual(recs[0]["review_reasons"], ["reason_not_recognised"])
        self.assertEqual(reasons, [])

    def test_row_without_any_reason_text(self):
        recs, _ = D.parse_list("x\n| 1 | A | 01/02/1990 | F | 77 |\n", "excluded", self.comp, "f.pdf")
        self.assertEqual(recs[0]["review_reasons"], ["no_reason_text_in_ocr"])

    def test_row_id_is_stable_letters_only_and_distinct(self):
        a, b = D.row_id("f", 1, 1), D.row_id("f", 1, 2)
        self.assertEqual(a, D.row_id("f", 1, 1))
        self.assertNotEqual(a, b)
        self.assertRegex(a, r"^r[a-z]{10}$")
        self.assertNotRegex(a, r"\d")

    def test_traceability_fields(self):
        recs, _ = D.parse_list(EXCLUDED_TEXT, "excluded", self.comp, "dir/x-excluded.pdf")
        self.assertEqual({r["source_file"] for r in recs}, {"x-excluded.pdf"})
        self.assertEqual(sorted({r["page"] for r in recs}), [1, 2])

    def test_visible_row_numbers_hint(self):
        self.assertEqual(D.visible_row_numbers("| 1 | a\n| 12 | b\n3 | c\n"), 12)
        self.assertIsNone(D.visible_row_numbers("no numbering"))


# ======================================================================================================
class RequirementComparison(unittest.TestCase):
    def setUp(self):
        self.comp = D.Compiled(D.load_taxonomy())

    def check(self, cid, stated=None, vacancy=VACANCY, notice=NOTICE):
        return D.check_reason(cid, stated, self.comp, vacancy, notice)

    def test_age_over_max_consistent_when_stated_age_above_limit(self):
        st, ev, rev = self.check("age_over_limit", 36)
        self.assertEqual((st, rev), ("consistent", []))
        self.assertIn("pack:R02", ev)

    def test_age_within_limit_needs_review(self):
        st, _, rev = self.check("age_over_limit", 30)
        self.assertEqual(st, "needs_review")
        self.assertIn("stated_value_within_limit", rev)

    def test_unreadable_stated_age_needs_review(self):
        self.assertIn("stated_value_not_readable", self.check("age_over_limit", None)[2])

    def test_experience_threshold_must_match_pack(self):
        self.assertEqual(self.check("experience_below_minimum", 2)[0], "consistent")
        self.assertIn("stated_threshold_differs_from_pack", self.check("experience_below_minimum", 5)[2])

    def test_missing_requirement_is_flagged(self):
        v = {"code": "X", "requirements": {}}
        st, _, rev = self.check("cv_not_signed", None, vacancy=v, notice="O candidato deve apresentar documentos.")
        self.assertEqual(st, "needs_review")
        self.assertIn("requirement_not_found_in_pack_or_notice", rev)

    def test_document_reason_consistent_through_notice_text(self):
        st, ev, _ = self.check("diploma_not_legalised", None, vacancy={"code": "X", "requirements": {}})
        self.assertEqual(st, "consistent")
        self.assertIn("notice_text", ev)

    def test_vacancy_missing_from_pack_needs_review(self):
        self.assertIn("vacancy_not_in_pack", self.check("cv_not_signed", None, vacancy=None)[2])

    def test_limit_missing_from_pack_is_flagged(self):
        v = {"code": "X", "requirements": {"R04": {}}}
        self.assertIn("limit_not_in_pack", self.check("experience_below_minimum", 2, vacancy=v)[2])


# ======================================================================================================
class Statistics(unittest.TestCase):
    def test_wilson_reference_values(self):
        lo, hi = D.wilson(5, 10)
        self.assertAlmostEqual(lo, 0.2366, places=3)
        self.assertAlmostEqual(hi, 0.7634, places=3)
        lo, hi = D.wilson(0, 14)
        self.assertEqual(lo, 0.0)
        self.assertAlmostEqual(hi, 0.2152, places=3)
        self.assertIsNone(D.wilson(0, 0))

    def test_interval_only_for_adequate_denominators(self):
        self.assertIsNone(D.prop(3, 9)["wilson95"])
        self.assertIsNotNone(D.prop(3, 10)["wilson95"])
        self.assertIsNone(D.prop(0, 0)["pct"])

    def test_rows_and_reasons_are_counted_separately(self):
        res = run_analysis()
        s = res["vacancy_stats"]["XYZ/1/2026"]
        self.assertEqual(s["excluded_rows"], 5)
        self.assertEqual(s["excluded_classified_rows"], 4)
        self.assertEqual(s["excluded_unparsed_rows"], 1)
        self.assertGreater(s["reason_assignments"], s["excluded_classified_rows"] - 1)   # one row carries two reasons
        self.assertEqual(s["reasons_by_category"]["cv_not_signed"], 1)
        self.assertEqual(s["reasons_by_category"]["diploma_not_legalised"], 1)
        self.assertEqual(s["admitted_rows"], 2)

    def test_classes_are_reported(self):
        s = run_analysis()["vacancy_stats"]["XYZ/1/2026"]
        self.assertEqual(s["reasons_by_class"]["document_verification"], 3)     # cv, diploma, BI
        self.assertEqual(s["reasons_by_class"]["objective_rule"], 2)            # age, experience
        self.assertEqual(s["reasons_by_class"]["professional_judgment"], 0)

    def test_needs_review_counts_unparsed_rows(self):
        s = run_analysis()["vacancy_stats"]["XYZ/1/2026"]
        self.assertGreaterEqual(s["rows_needs_review"]["k"], 1)
        self.assertEqual(s["rows_needs_review"]["n"], s["excluded_rows"])

    def test_age_row_with_stated_age_above_pack_limit_is_consistent(self):
        res = run_analysis()
        age_rows = [r for r in res["reasons"] if r["category"] == "age_over_limit"]
        self.assertEqual([r["check_status"] for r in age_rows], ["consistent"])      # 44 > 35

    def test_institution_without_decisions_is_unavailable_not_zero(self):
        res = run_analysis()
        self.assertFalse(res["institution_stats"]["beta"]["decisions_available"])
        self.assertNotIn("excluded_rows", res["institution_stats"]["beta"])

    def test_missing_list_is_none_not_zero(self):
        reg = synthetic_registry()
        reg["decisions"]["files"]["x-admitted.pdf"] = ["XYZ/1/2026", "admitted"]
        res = D.analyze(reg, "/x", D.load_taxonomy(), pack_dir=tempfile.mkdtemp(),
                        text_provider=lambda p: "" if Path(p).name == "x-admitted.pdf" else provider(p))
        s = res["vacancy_stats"]["XYZ/1/2026"]
        self.assertIsNone(s["admitted_rows"])
        self.assertIn(s["admitted_status"], ("no_rows_detected_in_ocr", "no_list_provided"))


# ======================================================================================================
class Privacy(unittest.TestCase):
    def setUp(self):
        self.res = run_analysis()
        self.dir = tempfile.mkdtemp()
        self.written = D.write_outputs(self.res, self.dir)
        self.blob = "\n".join((Path(self.dir) / f).read_text(encoding="utf-8") for f in self.written)

    def test_no_personal_value_reaches_any_output(self):
        for secret in (FAKE_NAME_1, FAKE_NAME_2, FAKE_NAME_3, FAKE_ID, FAKE_PHONE, "01/02/1990", "12/12/2001"):
            self.assertNotIn(secret, self.blob)
        for part in (FAKE_NAME_1 + " " + FAKE_NAME_2 + " " + FAKE_NAME_3).split():
            self.assertNotIn(part.lower(), self.blob.lower())

    def test_outputs_contain_no_date_long_number_or_email(self):
        self.assertEqual(D.pii_findings(self.blob), [])

    def test_record_fields_are_enumerated_values_only(self):
        allowed = {"row_id", "decision", "source_file", "page", "row_in_page", "anchor", "parse_status", "n_reasons",
                   "classes", "categories", "check_status", "review_reasons", "institution", "vacancy"}
        for r in self.res["records"]:
            self.assertLessEqual(set(r), allowed)
            for v in r.values():
                if isinstance(v, str):
                    self.assertLess(len(v), 60)

    def test_output_vocabulary_is_closed(self):
        """Every alphabetic token in the outputs must come from code/config, never from OCR text."""
        tax = D.load_taxonomy()
        vocab = set(re.findall(r"[a-z]+", json.dumps(tax).lower()))
        vocab |= set(re.findall(r"[a-z]+", Path(D.__file__).read_text(encoding="utf-8").lower()))
        vocab |= set(re.findall(r"[a-z]+", json.dumps(synthetic_registry()).lower()))
        vocab |= set(re.findall(r"[a-z]+", json.dumps(self.res["lists"]).lower()))
        leftover = {t for t in re.findall(r"[a-z]+", self.blob.lower()) if len(t) > 2 and t not in vocab}
        # row ids are random-looking letter strings: allow only tokens that start with 'r' and are 11 chars long
        leftover = {t for t in leftover if not (t.startswith("r") and len(t) == 11)}
        self.assertEqual(leftover, set())

    def test_writer_refuses_when_pii_slips_in(self):
        bad = copy.deepcopy(self.res)
        bad["records"][0]["source_file"] = "list_" + FAKE_ID + ".pdf"           # long digit run
        with self.assertRaises(RuntimeError):
            D.write_outputs(bad, tempfile.mkdtemp())
        bad = copy.deepcopy(self.res)
        bad["lists"][0]["source_file"] = "list 01/02/1990.pdf"                 # a date
        with self.assertRaises(RuntimeError):
            D.write_outputs(bad, tempfile.mkdtemp())

    def test_original_text_is_never_modified_or_stored(self):
        before = EXCLUDED_TEXT
        run_analysis()
        self.assertEqual(before, EXCLUDED_TEXT)
        self.assertNotIn("text", {k for r in self.res["records"] for k in r})

    def test_row_ids_do_not_encode_the_name(self):
        for r in self.res["records"]:
            self.assertNotIn("zorbalo", r["row_id"])


# ======================================================================================================
class Integration(unittest.TestCase):
    def test_end_to_end_files_and_report(self):
        res = run_analysis()
        out = Path(tempfile.mkdtemp())
        written = D.write_outputs(res, out)
        self.assertEqual(written, ["REPORT.md", "reasons_anonymized.csv", "records_anonymized.csv",
                                   "stats_institution.csv", "stats_vacancy.csv", "summary.json"])
        rows = (out / "records_anonymized.csv").read_text(encoding="utf-8").splitlines()
        self.assertEqual(rows[0].split(",")[:4], ["row_id", "institution", "vacancy", "decision"])
        self.assertEqual(len(rows) - 1, len(res["records"]))
        report = (out / "REPORT.md").read_text(encoding="utf-8")
        self.assertIn("AI/RAG evaluation: not measured", report)
        self.assertIn("UNVERIFIED", report)
        self.assertIn("no (data unavailable)", report)                          # beta has no decisions
        summary = json.loads((out / "summary.json").read_text(encoding="utf-8"))
        self.assertIn("alpha", summary["institution_stats"])

    def test_no_ai_metric_is_ever_produced(self):
        res = run_analysis()
        text = json.dumps(res["institution_stats"]) + json.dumps(res["vacancy_stats"])
        for banned in ("accuracy", "precision", "recall", "f1", "agreement"):
            self.assertNotIn(banned, text.lower())

    def test_real_registry_runs_with_unavailable_sources(self):
        """The real registry must run end to end even when no file and no OCR cache entry exists."""
        res = D.analyze(I.load_registry(), "/nonexistent_root", D.load_taxonomy(), text_provider=lambda p: "")
        self.assertEqual(res["records"], [])
        self.assertTrue(all(l["status"] == "source_unavailable" for l in res["lists"]))
        self.assertTrue(all(not s["decisions_available"] for s in res["institution_stats"].values()))

    def test_missing_source_without_cache_never_starts_external_tools(self):
        import subprocess
        from unittest import mock
        with mock.patch.object(subprocess, "run", side_effect=AssertionError("external tool must not run")):
            self.assertFalse(D._text_available(I.pdf_text, Path(tempfile.mkdtemp()) / "no_such_file_xyz.pdf"))

    def test_hngv_is_analysed_by_the_same_engine(self):
        res = D.analyze(I.load_registry(), "/nonexistent_root", D.load_taxonomy(), text_provider=lambda p: "")
        h = res["institution_stats"]["hngv"]
        self.assertEqual(h["notices_registered"], 22)
        self.assertEqual(h["vacancies_in_pack"], 10)            # the curated pack is read, not regenerated
        self.assertFalse(h["decisions_available"])


if __name__ == "__main__":
    unittest.main()
