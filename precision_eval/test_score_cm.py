"""PostgreSQL CM의 정규화, 하위 블록 대응 및 점수 집계 회귀 테스트."""
from contextlib import redirect_stderr
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from score_cm import main, normalize_query, score_row, summarize


class ConceptComparisonTest(unittest.TestCase):
    def test_where(self):
        cases = (
            ("condition_concept_id = 201826", "condition_concept_id = 999999", 1),
            ("drug_concept_id IN (1, 2)", "drug_concept_id IN (3)", 1),
            ("condition_concept_id = 201826", "condition_concept_id <> 201826", 0),
            ("condition_concept_id = 201826", "drug_concept_id = 201826", 0),
            ("condition_concept_id = 201826", "", 0),
            ("person_id = 10", "person_id = 20", 0),
            ("t.concept_id NOT IN (1, -2)", "t.concept_id NOT IN (3)", 1),
            ("t.concept_id NOT IN (1, 2)", "t.concept_id IN (1, 2)", 0),
            ("-1 < t.concept_id", "(-2) < t.concept_id", 1),
            ("t.concept_id BETWEEN 1 AND 2", "t.concept_id BETWEEN 3 AND 4", 1),
            ("concept_id IN (2, person_id, NULL)", "concept_id IN (person_id, 3, 4, NULL)", 1),
            ("concept_id IN (1, person_id)", "concept_id IN (2, year_of_birth)", 0),
            ("concept_id = '1'", "concept_id = '2'", 0),
            ("concept_id + 1 = 5", "concept_id + 1 = 6", 0),
            ("concept_id = person_id", "concept_id = year_of_birth", 0),
            ("concept_id IN (SELECT 1)", "concept_id IN (SELECT 2)", 1),
            ("concept_id IN (SELECT 1)", "concept_id IN (2)", 0),
            ("concept_id = 1 OR person_id = 3", "concept_id = 2 AND person_id = 3", 0),
            ("concept_id = 1 OR person_id = 3", "concept_id = 2 OR person_id = 3", 1),
            ("year_of_birth >= 1950", "year_of_birth >= 1980", 0),
            ("start_date = DATE '2026-01-01'", "start_date = DATE '2026-01-02'", 0),
        )
        for gold, predicted, expected in cases:
            with self.subTest(gold=gold, predicted=predicted):
                prefix = "SELECT * FROM sample t"
                gold_sql = f"{prefix} WHERE {gold}"
                predicted_sql = f"{prefix} WHERE {predicted}" if predicted else prefix
                result = score_row(("test", gold_sql, predicted_sql, None, {}), {})
                self.assertEqual(result["status"], "ok")
                self.assertEqual(result["components"]["WHERE"]["f1"], expected)

    def test_nested_select_remains_separate_from_parent_in(self):
        gold = """SELECT * FROM condition_occurrence
                  WHERE condition_concept_id IN (
                      SELECT descendant_concept_id FROM concept_ancestor
                      WHERE ancestor_concept_id IN (201826, 201827))"""
        result = score_row(("test", gold, gold.replace("201826, 201827", "999999"), None, {}), {})
        self.assertEqual(result["components"]["WHERE"]["by_block"]["1"]["f1"], 1)
        self.assertEqual(result["components"]["WHERE"]["by_block"]["1.1"]["f1"], 1)

        changed_select = gold.replace("SELECT descendant_concept_id", "SELECT 42")
        result = score_row(("test", gold, changed_select, None, {}), {})
        self.assertEqual(result["components"]["SELECT"]["by_block"]["1.1"]["f1"], 0)

    def test_join_on_and_having(self):
        gold = """SELECT a.concept_id FROM concept a
                  JOIN concept b ON a.concept_id = 123 AND a.concept_id = b.concept_id
                  GROUP BY a.concept_id HAVING a.concept_id <> 123"""
        result = score_row(("test", gold, gold.replace("123", "456"), None, {}), {})
        self.assertEqual(result["components"]["JOIN ON"]["f1"], 1)
        self.assertEqual(result["components"]["HAVING"]["f1"], 1)

    def test_shared_normalization_retains_literal(self):
        sql = "SELECT * FROM concept WHERE concept_id = 201826"
        self.assertIn("201826", normalize_query(sql, {}, None).sql(dialect="postgres"))


class SiblingBlockTest(unittest.TestCase):
    condition = "EXISTS (SELECT 1 FROM condition_occurrence c WHERE c.person_id = p.person_id)"
    drug = "EXISTS (SELECT 1 FROM drug_exposure d WHERE d.person_id = p.person_id AND d.days_supply >= 28)"
    prefix = "SELECT p.person_id FROM person p WHERE "

    def score(self, gold, predicted):
        result = score_row(("test", gold, predicted, None, {}), {})
        self.assertEqual(result["status"], "ok")
        return result["components"]

    def test_and_subqueries_match_after_reordering(self):
        gold = self.prefix + self.condition + " AND " + self.drug
        predicted = self.prefix + self.drug + " AND " + self.condition
        self.assertTrue(all(row["f1"] == 1 for row in self.score(gold, predicted).values()))

    def test_changed_filter_is_still_unmatched_after_reordering(self):
        gold = self.prefix + self.condition + " AND " + self.drug
        predicted = self.prefix + self.drug.replace(">= 28", ">= 29") + " AND " + self.condition
        rows = self.score(gold, predicted)
        self.assertEqual(rows["FROM"]["f1"], 1)
        self.assertEqual(rows["WHERE"]["matched"], 4)
        self.assertEqual(rows["WHERE"]["gold"], 5)
        self.assertEqual(rows["WHERE"]["predicted"], 5)

    def test_missing_sibling_does_not_shift_the_remaining_match(self):
        gold = self.prefix + self.condition + " AND " + self.drug
        rows = self.score(gold, self.prefix + self.drug)
        self.assertEqual(rows["FROM"]["by_block"]["1.2"]["f1"], 1)
        self.assertEqual(rows["FROM"]["matched"], 2)
        self.assertEqual(rows["FROM"]["gold"], 3)

    def test_different_boolean_or_clause_roles_retain_positional_matching(self):
        gold = self.prefix + self.condition + " AND " + self.drug
        rows = self.score(gold, self.prefix + self.condition + " OR " + self.drug)
        self.assertEqual(rows["FROM"]["matched"], 3)
        self.assertEqual(rows["WHERE"]["by_block"]["1"]["matched"], 0)
        join = "SELECT p.person_id FROM person p JOIN visit_occurrence v ON "
        rows = self.score(join + self.condition, join + "TRUE WHERE " + self.condition)
        self.assertEqual(rows["FROM"]["matched"], 2)
        self.assertEqual(rows["JOIN ON"]["matched"], 0)

    def test_in_subquery_cannot_move_to_another_outer_column(self):
        gold = self.prefix + "p.a IN (SELECT x FROM t) AND p.b IN (SELECT y FROM u)"
        predicted = self.prefix + "p.a IN (SELECT y FROM u) AND p.b IN (SELECT x FROM t)"
        self.assertEqual(self.score(gold, predicted)["FROM"]["matched"], 1)

    def test_cte_role_and_ordered_select_slots_stay_distinct(self):
        cte = "WITH hits AS (SELECT id FROM source) SELECT id FROM hits"
        inline = "SELECT id FROM (SELECT id FROM source) hits"
        self.assertEqual(self.score(cte, inline)["FROM"]["matched"], 1)
        self.assertEqual(self.score(cte, inline)["WITH"]["matched"], 0)
        gold = "SELECT (SELECT id FROM t), (SELECT id FROM u)"
        predicted = "SELECT (SELECT id FROM u), (SELECT id FROM t)"
        self.assertEqual(self.score(gold, predicted)["FROM"]["matched"], 0)


class QuestionAggregationTest(unittest.TestCase):
    def test_macro_and_micro_differ_for_unequal_queries(self):
        short = score_row(("short", "SELECT 1", "SELECT 1", None, {}), {})
        long = score_row(("long", "SELECT a, b, c, d FROM t WHERE k = 1",
                          "SELECT e, f, g FROM t WHERE k = 2", None, {}), {})
        self.assertEqual(long["overall"], {
            "matched": 1, "predicted": 5, "gold": 6,
            "precision": 1 / 5, "recall": 1 / 6, "f1": 2 / 11,
        })
        result = summarize([short, long])
        self.assertAlmostEqual(result["overall"]["precision"], 3 / 5)
        self.assertAlmostEqual(result["overall"]["recall"], 7 / 12)
        self.assertAlmostEqual(result["overall"]["f1"], 13 / 22)
        self.assertAlmostEqual(result["micro"]["f1"], 4 / 13)
        self.assertAlmostEqual(result["components"]["FROM"]["f1"], 1)

    def test_missing_and_invalid_predictions_count_as_zero(self):
        rows = [score_row((str(i), "SELECT 1", sql, None, {}), {})
                for i, sql in enumerate(("SELECT 1", None, "SELECT ("))]
        self.assertEqual([row["status"] for row in rows],
                         ["ok", "missing_response", "prediction_parse_error"])
        self.assertEqual([row["overall"]["f1"] for row in rows], [1, 0, 0])
        self.assertEqual(summarize(rows)["overall"], dict.fromkeys(("precision", "recall", "f1"), 1 / 3))
        self.assertIsNone(summarize([])["overall"]["f1"])

    def test_invalid_gold_stops_cli_before_writing_scores(self):
        with TemporaryDirectory() as directory:
            path = Path(directory)
            csv_path = path / "items.csv"
            csv_path.write_text("id,모델 SQL,정답 SQL\n1,SELECT 1,SELECT 1\nbad,SELECT 1,SELECT (\n",
                                encoding="utf-8")
            output = path / "output"
            stderr = StringIO()
            with patch("sys.argv", ["score_cm.py", "--items-csv", str(csv_path),
                                    "--output-dir", str(output)]), redirect_stderr(stderr):
                with self.assertRaises(SystemExit) as error:
                    main()
            self.assertEqual(error.exception.code, 2)
            self.assertIn("정답 SQL 파싱 실패 (문항 ID bad)", stderr.getvalue())
            self.assertFalse(output.exists())


class BlockMatchingModeTest(unittest.TestCase):
    def test_same_where_can_match_at_different_depths(self):
        gold = "SELECT id FROM (SELECT id FROM t WHERE person_id = 10) s"
        generated = "SELECT id FROM t WHERE person_id = 10"
        row = ("test", gold, generated, None, {})
        aligned = score_row(row, {})
        same_depth = score_row(row, {}, block_matching="same-depth")
        relaxed = score_row(row, {}, block_matching="ignore-position")
        self.assertEqual(aligned["components"]["WHERE"]["matched"], 0)
        self.assertEqual(same_depth["components"]["WHERE"]["matched"], 0)
        self.assertEqual(relaxed["components"]["WHERE"]["matched"], 1)
        self.assertEqual(relaxed["components"]["WHERE"]["by_block"]["*"]["f1"], 1)
        self.assertEqual(relaxed["overall"]["f1"], 0.75)

    def test_same_depth_matches_where_in_different_block_slots(self):
        gold = "SELECT (SELECT id FROM t WHERE person_id = 10), (SELECT id FROM u)"
        generated = "SELECT (SELECT id FROM u), (SELECT id FROM t WHERE person_id = 10)"
        row = ("test", gold, generated, None, {})
        self.assertEqual(score_row(row, {})["components"]["WHERE"]["matched"], 0)
        result = score_row(row, {}, block_matching="same-depth")
        self.assertEqual(result["components"]["WHERE"]["by_block"]["depth:1"]["f1"], 1)
        # SELECT 목록의 위치는 모드와 관계없이 비교한다.
        swapped = score_row(("ordered", "SELECT 1, 2", "SELECT 2, 1", None, {}),
                            {}, block_matching="same-depth")
        self.assertEqual(swapped["components"]["SELECT"]["matched"], 0)

    def test_clause_boundaries_and_duplicate_counts(self):
        gold = "SELECT 1 FROM t WHERE person_id = 10 AND person_id = 10"
        only_one = "SELECT 1 FROM t WHERE person_id = 10"
        moved = "SELECT 1 FROM t JOIN u ON person_id = 10"
        duplicates = score_row(("test", gold, only_one, None, {}), {}, block_matching="ignore-position")
        self.assertEqual(duplicates["components"]["WHERE"]["gold"], 2)
        self.assertEqual(duplicates["components"]["WHERE"]["matched"], 1)
        roles = score_row(("test", gold, moved, None, {}), {}, block_matching="ignore-position")
        self.assertEqual(roles["components"]["WHERE"]["matched"], 0)
        self.assertEqual(roles["components"]["JOIN ON"]["matched"], 0)


if __name__ == "__main__":
    unittest.main()
