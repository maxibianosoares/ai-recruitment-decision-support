"""Tests for rag/institutions.py with synthetic text only (no real PDFs, no model)."""
import json
import tempfile
import unittest
from pathlib import Path

from rag import institutions as I


class ExtractFacts(unittest.TestCase):
    def test_tetum_age_statute_and_preference(self):
        t = "2. Idade mínimu 17 no másimu 50 tuir Estatutu, maibe haré ba produtividade\nInstituisaun IGT prefere ba idade mínimu 17 no másimu 40;"
        f = I.extract_facts(t)
        self.assertEqual(f["age"], (17, 50))
        self.assertIn("preference", f["age_note"])

    def test_guard_age_and_window(self):
        t = ("a. Atinji ona tinan 18 iha loron ne'ebé períodu rejistu remata no la liu tinan 35\n"
             "husi loron-03 fulan Agostu 2026 to'o loron-14 fulan Agostu 2026 no hahú")
        f = I.extract_facts(t)
        self.assertEqual(f["age"], (18, 35))
        self.assertEqual(f["window"], ("2026-08-03", "2026-08-14"))

    def test_tetum_window_and_experience(self):
        t = "Loron submete Dokumentus hahu hosi loron 21 Setembro to,o 01 outubro 2026, iha\n2. lhamos ona esperiensia professional relevansia minimo tinan 2 nudar referensia;"
        f = I.extract_facts(t)
        self.assertEqual(f["window"], ("2026-09-21", "2026-10-01"))
        self.assertEqual(f["experience_months"], 24)

    def test_salary_plain_amount_only(self):
        self.assertEqual(I.extract_facts("Saláriu Mensal $ 343.00")["salary_usd"], 343)
        self.assertNotIn("salary_usd", I.extract_facts("Salário: Salário do grau + suplemento US$100"))

    def test_nothing_matched_gives_no_fields(self):
        self.assertEqual(I.extract_facts("texto sem nada útil"), {})

    def test_title_unbalanced_paren_cleaned(self):
        f = I.extract_facts("Cargo: Diretor/a de Investigação da PDH) (equiparado/a a Diretor Nacional)")
        self.assertEqual(f["job_title"], "Diretor/a de Investigação da PDH")


class Decisions(unittest.TestCase):
    def test_reason_classes(self):
        self.assertEqual(I.classify_reason("Idade boot liu (36) Anos"), "age_limit")
        self.assertEqual(I.classify_reason("CV Rekerente la Asina"), "cv_not_signed")
        self.assertEqual(I.classify_reason("Diploma la Legaliza husi Ministriu"), "diploma_not_legalised")
        self.assertEqual(I.classify_reason("algo diferente"), "other")

    def test_excluded_counts_keep_no_names(self):
        text = "| Fulano de Tal | Dili, 01/02/2000 | La Admitidu Tamba CV Rekerente la Asina.\nla liu tamba esperensia laiha"
        c = I.decision_counts(text, "excluded")
        self.assertEqual(c["by_reason"], {"cv_not_signed": 1, "experience": 1})   # Tetum spellings esperensia/esperiensia
        self.assertNotIn("Fulano", json.dumps(c))

    def test_admitted_rows_approx(self):
        self.assertEqual(I.decision_counts("a 01/02/2000 b\nc 03/04/1999", "admitted"), {"rows_approx": 2})


class PackAndRegistry(unittest.TestCase):
    def test_registry_codes_unique_and_decisions_reference_known_codes(self):
        reg = I.load_registry()
        codes = [c for inst in reg["institutions"] for c in inst["notices"].values()]
        self.assertEqual(len(codes), len(set(codes)))
        for fname, (code, kind) in reg["decisions"]["files"].items():
            self.assertIn(kind, ("admitted", "excluded"))
            self.assertIn(code, codes)

    def test_vacancy_from_facts_writes_only_found_rules(self):
        inst = {"label": "X", "default_job_title": "T"}
        v = I.vacancy_from_facts("CPI/1/2026", inst, {"age": (18, 35)}, "a.pdf")
        self.assertEqual(sorted(v["requirements"]), ["R02"])
        self.assertEqual(v["verification"]["status"], "ocr_unverified")

    def test_build_pack_skips_missing_pdf(self):
        reg = I.load_registry()
        with tempfile.TemporaryDirectory() as d:
            pack, missing = I.build_pack(reg["institutions"][0], d, 2026)
        self.assertEqual(pack["vacancies"], [])
        self.assertEqual(len(missing), len(reg["institutions"][0]["notices"]))
        self.assertFalse(pack["contains_personal_data"])


if __name__ == "__main__":
    unittest.main()
