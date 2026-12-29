"""PostgreSQL CM의 정규화와 하위 블록 대응 회귀 테스트."""
import unittest

from score_cm import normalize_query, score_row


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


if __name__ == "__main__":
    unittest.main()
