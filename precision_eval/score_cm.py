"""PostgreSQL SQL 구성요소 일치(CM). 쿼리 블록별 부분 일치를 집계한다.

바깥 SELECT는 서로 비교한다. WHERE, HAVING, JOIN ON의 최상위 AND 조건과
그 안에서 같은 자리를 차지하는 동일 역할의 하위 쿼리들은 순서 없이 비교한다.
다른 하위 블록은 기존 등장 순서로 대응한다. SELECT, ORDER BY, 집합 연산 분기 순서는 유지한다.
OR 묶음, 연산자, JOIN 종류, CTE 이름, 출력 별칭은 유지한다.
개념 ID 컬럼과 직접 비교하는 숫자 리터럴만 CM에서 무시한다.
서로 다른 절은 별도로 비교하며 SQL의 실행 결과 동등성은 판정하지 않는다.
--block-matching same-depth는 같은 절과 깊이 안에서만 블록 위치를 무시한다.
--block-matching ignore-position은 같은 절 안에서 블록 위치와 깊이를 무시한다.

입력: 기존 items.csv 또는 독립 테스트셋과 모델의 responses.jsonl.
출력: cm_items.jsonl(문항별 P/R/F1과 불일치), cm_summary.json(문항 평균과 micro P/R/F1).
"""
from __future__ import annotations

import argparse
from collections import Counter
import csv
from dataclasses import dataclass
import json
from math import fsum
from pathlib import Path

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError
from sqlglot.optimizer.normalize_identifiers import normalize_identifiers
from sqlglot.optimizer.scope import traverse_scope

from common import base, case_as_of, load_testset


QUERY_BLOCKS = (exp.Select, exp.SetOperation, exp.Values)
DDL = Path(__file__).resolve().parents[1] / base.DDL_PATH
COMPONENTS = (
    "SELECT", "DISTINCT", "FROM", "JOIN", "JOIN ON", "WHERE", "GROUP BY",
    "HAVING", "ORDER BY", "LIMIT", "OFFSET", "WITH", "SET OP", "VALUES",
)
NUMERIC_COMPARISONS = (
    exp.EQ, exp.NEQ, exp.LT, exp.LTE, exp.GT, exp.GTE, exp.NullSafeEQ, exp.NullSafeNEQ,
)


def render(node: exp.Expression) -> str:
    """하위 쿼리 본문은 별도 블록으로 채점한다."""
    return node.transform(
        lambda part: exp.Var(this="<하위 쿼리>") if isinstance(part, QUERY_BLOCKS) else part
    ).sql(dialect="postgres", comments=False)


def conjuncts(node: exp.Expression):
    node = node.unnest()
    if isinstance(node, exp.And):
        yield from conjuncts(node.this)
        yield from conjuncts(node.expression)
    else:
        yield node


def predicates(node: exp.Expression):
    return (render(condition) for condition in conjuncts(node))


def normalize_table_aliases(tree: exp.Expression, schema: dict) -> None:
    """실테이블 별칭을 통일하고, 소속이 확실한 무수식 컬럼을 같은 방식으로 표시한다."""
    scopes = traverse_scope(tree)
    bindings = {}
    for scope in scopes:
        sources = scope.selected_sources
        # 별칭을 뺀 테이블 이름으로 같은 물리 테이블을 묶는다.
        names = {}
        for name, (_, source) in sources.items():
            if isinstance(source, exp.Table):
                table = source.copy()
                table.set("alias", None)
                names[name] = render(table)
        tables = Counter(names.values())
        occurrences = Counter()
        aliases = {}
        for name, table in names.items():
            occurrences[table] += 1
            suffix = f"#{occurrences[table]}" if tables[table] > 1 else ""
            aliases[name] = table + suffix
        bindings[scope] = (sources, aliases, scope.columns)

    # Scope.columns는 상관 서브쿼리 컬럼을 상위 블록에도 포함하므로 안쪽부터 한 번만 처리한다.
    visited = set()
    for scope in scopes:
        sources, aliases, columns = bindings[scope]
        select = scope.expression
        projected = {item.alias_or_name for item in select.selects}
        local_table = next(iter(aliases), None) if len(sources) == len(aliases) == 1 else None
        for column in columns:
            if id(column) in visited:
                continue
            visited.add(id(column))
            owner, name, distance = scope, column.table, 0
            if not name:
                output_reference = (column.name in projected
                                    and column.find_ancestor(exp.Order, exp.Group))
                if not local_table or output_reference:
                    continue
                if column.name not in schema.get(sources[local_table][1].name, ()):
                    continue
                name = local_table
            while owner is not None and name not in bindings[owner][0]:
                if not owner.can_be_correlated:
                    owner = None
                    break
                owner = owner.parent
                distance += 1
            if owner is not None and name in bindings[owner][1]:
                qualifier = bindings[owner][1][name]
                if distance:
                    qualifier = f"외부{distance}:{qualifier}"
                column.set("db", None)
                column.set("catalog", None)
                column.set("table", exp.to_identifier(qualifier, quoted=True))

        for name in aliases:
            _, source = sources[name]
            alias = source.args.get("alias")
            if alias and not alias.columns:
                source.set("alias", None)


def child_blocks(node: exp.Expression, role=()):
    """부모 쿼리의 절과 연산자 경로를 하위 블록의 역할로 기록한다."""
    for child in node.iter_expressions():
        position = child.index if child.index is not None else -1
        child_role = (*role, (node.key, child.arg_key or "", position))
        if isinstance(child, QUERY_BLOCKS):
            yield child_role, child
        elif isinstance(node, (exp.Where, exp.Having)) or (
            isinstance(node, exp.Join) and child.arg_key == "on"
        ):
            for index, condition in enumerate(conjuncts(child)):
                blocks = list(child_blocks(condition))
                # 쿼리가 여럿 들어 있는 복합 조건은 내부 블록의 소속을 유지한다.
                position = index if len(blocks) > 1 else -1
                for condition_role, block in blocks:
                    # IN 서브쿼리는 같은 바깥 컬럼과 연결된 조건 안에서만 대응한다.
                    yield (*child_role, ("conjunct", render(condition), position), *condition_role), block
        else:
            yield from child_blocks(child, child_role)


def collect_components(node: exp.Expression) -> Counter:
    result = Counter()

    def add(component, value):
        result[(component, value)] += 1

    if isinstance(node, exp.Select):
        for pos, item in enumerate(node.expressions, 1):
            add("SELECT", f"{pos}: {render(item)}")
        if distinct := node.args.get("distinct"):
            add("DISTINCT", render(distinct))
        if from_clause := node.args.get("from_"):
            add("FROM", render(from_clause.this))
        for pos, join in enumerate(node.args.get("joins", []), 1):
            definition = join.copy()
            definition.set("on", None)
            # JOIN과 INNER JOIN은 같은 유형으로 비교한다.
            if definition.kind == "INNER":
                definition.set("kind", None)
            add("JOIN", f"{pos}: {render(definition)}")
            if on := join.args.get("on"):
                for condition in predicates(on):
                    add("JOIN ON", f"{pos}: {condition}")
        for key in ("where", "having"):
            if clause := node.args.get(key):
                for condition in predicates(clause.this):
                    add(key.upper(), condition)
        if group := node.args.get("group"):
            if any(value for key, value in group.args.items() if key != "expressions"):
                add("GROUP BY", render(group))
            else:
                for item in group.expressions:
                    add("GROUP BY", render(item))
    elif isinstance(node, exp.SetOperation):
        add("SET OP", f"{node.key.upper()} {'DISTINCT' if node.args.get('distinct') else 'ALL'}")
    else:
        for pos, item in enumerate(node.expressions, 1):
            add("VALUES", f"{pos}: {render(item)}")

    if order := node.args.get("order"):
        for pos, item in enumerate(order.expressions, 1):
            add("ORDER BY", f"{pos}: {render(item)}")
    for key in ("limit", "offset", "with_"):
        if clause := node.args.get(key):
            add(key.rstrip("_").upper(), render(clause))
    return result


@dataclass
class QueryBlock:
    components: Counter
    children: list[tuple[tuple, QueryBlock]]
    signature: tuple


def build_block(node: exp.Expression) -> QueryBlock:
    components = collect_components(node)
    children = [(role, build_block(child)) for role, child in child_blocks(node)]
    child_signatures = tuple(sorted((role, child.signature) for role, child in children))
    return QueryBlock(components, children, (tuple(sorted(components.items())), child_signatures))


def block_affinity(gold: QueryBlock, predicted: QueryBlock) -> tuple:
    common = gold.components & predicted.components
    sources = sum(n for (kind, _), n in common.items() if kind in ("FROM", "JOIN"))
    filters = sum(n for (kind, _), n in common.items() if kind in ("WHERE", "JOIN ON", "HAVING"))
    return gold.signature == predicted.signature, sources, filters, sum(common.values())


def match_siblings(gold: list, predicted: list, gold_slots: set, predicted_slots: set) -> dict:
    candidates = [
        (block_affinity(gold[i][1], predicted[j][1]), i, j)
        for i in gold_slots for j in predicted_slots
    ]
    # 완전 일치부터 짝짓고, 참조 소스·조건·공통 구성요소 순으로 우선한다.
    pairs = {}
    used = set()
    for _, i, j in sorted(candidates, key=lambda pair: (pair[0], -pair[1], -pair[2]), reverse=True):
        if i not in pairs and j not in used:
            pairs[i] = j
            used.add(j)
    return pairs


def pair_children(gold: list, predicted: list):
    pairs = {i: i for i in range(min(len(gold), len(predicted)))}
    groups = {}
    for side, blocks in enumerate((gold, predicted)):
        for i, (role, _) in enumerate(blocks):
            if any(kind == "conjunct" and pos == -1 for kind, _, pos in role):
                groups.setdefault(role, (set(), set()))[side].add(i)

    for gold_slots, predicted_slots in groups.values():
        slots = gold_slots | predicted_slots
        if not gold_slots or not predicted_slots or len(slots) < 2:
            continue
        # 다른 역할이 차지한 자리를 제치고 당겨 오면 기존 부분 일치까지 달라진다.
        if any((i < len(gold) and i not in gold_slots)
               or (i < len(predicted) and i not in predicted_slots) for i in slots):
            continue
        for i in slots:
            pairs.pop(i, None)
        pairs.update(match_siblings(gold, predicted, gold_slots, predicted_slots))

    for i, (_, block) in enumerate(gold):
        j = pairs.get(i)
        yield block, predicted[j][1] if j is not None else None
    used = set(pairs.values())
    for j, (_, block) in enumerate(predicted):
        if j not in used:
            yield None, block


def align_components(gold: QueryBlock, predicted: QueryBlock | None) -> tuple[dict, dict]:
    expected, actual = {}, {}

    def visit(left, right, path):
        if left:
            for (kind, value), count in left.components.items():
                expected.setdefault(kind, Counter())[(path, value)] += count
        if right:
            for (kind, value), count in right.components.items():
                actual.setdefault(kind, Counter())[(path, value)] += count
        children = pair_children(left.children if left else [], right.children if right else [])
        for i, (left_child, right_child) in enumerate(children, 1):
            visit(left_child, right_child, f"{path}.{i}")

    visit(gold, predicted, "1")
    return expected, actual


def parse_query(sql: str, as_of: str | None) -> exp.Expression:
    # 미해결 개념은 실제 코드 0과 같은 것으로 채점하지 않는다.
    sql = base.PLACEHOLDER_RE.sub(lambda m: exp.Literal.string(m[0]).sql("postgres"), sql)
    statements = [stmt for stmt in sqlglot.parse(sql, read="postgres") if stmt is not None]
    if len(statements) != 1 or not isinstance(statements[0], QUERY_BLOCKS):
        raise ValueError("단일 조회 SQL이 필요합니다.")
    tree = normalize_identifiers(statements[0], dialect="postgres")
    if as_of:
        for date in list(tree.find_all(exp.CurrentDate)):
            date.replace(exp.cast(exp.Literal.string(as_of), "DATE"))
    return tree


def normalize_query(sql: str, schema: dict, as_of: str | None) -> exp.Expression:
    tree = parse_query(sql, as_of)
    normalize_table_aliases(tree, schema)
    return tree


def is_concept_id(node: exp.Expression) -> bool:
    column = node.unnest()
    if not isinstance(column, exp.Column):
        return False
    name = column.name.lower()
    return name == "concept_id" or name.endswith("_concept_id")


def normalize_concept_values(tree: exp.Expression) -> None:
    """CM용 AST에서 개념 ID 컬럼의 직접 비교값만 공통 표식으로 바꾼다."""
    for node in tree.find_all(*NUMERIC_COMPARISONS, exp.In, exp.Between):
        if isinstance(node, NUMERIC_COMPARISONS):
            left, right = node.this, node.expression
            if is_concept_id(left) and right.unnest().is_number:
                node.set("expression", exp.Var(this="<개념 코드>"))
            elif is_concept_id(right) and left.unnest().is_number:
                node.set("this", exp.Var(this="<개념 코드>"))
        elif isinstance(node, exp.In):
            values = node.expressions
            if is_concept_id(node.this) and any(value.unnest().is_number for value in values):
                others = [value for value in values if not value.unnest().is_number]
                node.set("expressions", [*others, exp.Var(this="<개념 코드>")])
        elif is_concept_id(node.this):
            for bound in ("low", "high"):
                if node.args[bound].unnest().is_number:
                    node.set(bound, exp.Var(this="<개념 코드>"))


def parse_components(sql: str, schema: dict, as_of: str | None) -> QueryBlock:
    tree = normalize_query(sql, schema, as_of)
    normalize_concept_values(tree)
    return build_block(tree)


def index_rows(rows, label: str) -> dict:
    indexed = {}
    for row in rows:
        key = str(row["id"])
        if key in indexed:
            raise ValueError(f"{label}: 중복 문항 ID {key}")
        indexed[key] = row
    if not indexed:
        raise ValueError(f"{label}: 문항이 없습니다.")
    return indexed


def input_rows(args):
    cases = index_rows(load_testset(args.testset), "테스트셋") if args.testset else {}
    if args.items_csv:
        with args.items_csv.open(encoding="utf-8-sig", newline="") as stream:
            reader = csv.DictReader(stream)
            if not {"id", "모델 SQL", "정답 SQL"}.issubset(reader.fieldnames or []):
                raise ValueError("CSV에 id, 모델 SQL, 정답 SQL 열이 필요합니다.")
            for key, row in index_rows(reader, "평가 CSV").items():
                as_of = case_as_of(cases[key]) if cases else None
                yield key, row["정답 SQL"], row["모델 SQL"], as_of, {
                    name: row[name] for name in ("EX 결과", "EM 결과") if name in row
                }
        return

    response_rows = base.load_jsonl(str(args.responses))
    responses = index_rows(response_rows, "모델 응답") if response_rows else {}
    extra = responses.keys() - cases.keys()
    if extra:
        raise ValueError(f"테스트셋에 없는 응답 ID: {sorted(extra)[:10]}")
    for key, case in cases.items():
        response = responses.get(key)
        sql = base.extract_sql(response["content"])[0] if response else None
        yield key, case["query"], sql, case_as_of(case), {}


def scores(matched: int, predicted: int, gold: int) -> dict:
    return {
        "matched": matched, "predicted": predicted, "gold": gold,
        "precision": matched / predicted if predicted else (0.0 if gold else None),
        "recall": matched / gold if gold else None,
        "f1": 2 * matched / (predicted + gold) if predicted + gold else None,
    }


def pooled_scores(rows) -> dict:
    totals = Counter()
    for row in rows:
        for key in ("matched", "predicted", "gold"):
            totals[key] += row[key]
    return scores(totals["matched"], totals["predicted"], totals["gold"])


def compare_component(expected: Counter, actual: Counter, *, block_matching: str = "aligned") -> dict:
    if block_matching == "ignore-position":
        expected = Counter(("*", value) for _, value in expected.elements())
        actual = Counter(("*", value) for _, value in actual.elements())
    elif block_matching == "same-depth":
        expected = Counter((f"depth:{path.count('.')}", value) for path, value in expected.elements())
        actual = Counter((f"depth:{path.count('.')}", value) for path, value in actual.elements())
    matched = expected & actual
    by_block = {}
    for index, bag in enumerate((matched, actual, expected)):
        for (path, _), count in bag.items():
            by_block.setdefault(path, [0, 0, 0])[index] += count
    return {
        **scores(sum(matched.values()), sum(actual.values()), sum(expected.values())),
        "by_block": {path: scores(*counts) for path, counts in by_block.items()},
        "gold_only": list((expected - actual).elements()),
        "prediction_only": list((actual - expected).elements()),
    }


def score_row(row, schema: dict, *, block_matching: str = "aligned") -> dict:
    key, gold_sql, predicted_sql, as_of, metadata = row
    item = {"id": key, **metadata}
    try:
        gold = parse_components(gold_sql or "", schema, as_of)
    except (SqlglotError, ValueError) as error:
        raise ValueError(f"정답 SQL 파싱 실패 (문항 ID {key}): {error}") from error

    predicted = None
    status = "missing_response" if predicted_sql is None else "ok"
    if predicted_sql is not None:
        try:
            predicted = parse_components(predicted_sql, schema, as_of)
        except (SqlglotError, ValueError) as error:
            status = "prediction_parse_error"
            item["error"] = str(error)

    gold, predicted = align_components(gold, predicted)
    components = {}
    for name in COMPONENTS:
        expected, actual = gold.get(name, Counter()), predicted.get(name, Counter())
        if expected or actual:
            components[name] = compare_component(expected, actual, block_matching=block_matching)
    overall = pooled_scores(components.values())
    # 분모가 없는 문항도 0점으로 전체 문항 평균에 포함한다.
    for name in ("precision", "recall", "f1"):
        if overall[name] is None:
            overall[name] = 0.0
    return {**item, "status": status, "overall": overall, "components": components}


def summarize(items: list[dict]) -> dict:
    n = len(items)
    overall = {
        metric: fsum(item["overall"][metric] for item in items) / n if n else None
        for metric in ("precision", "recall", "f1")
    }
    aggregate = {
        name: pooled_scores(item["components"][name] for item in items if name in item["components"])
        for name in COMPONENTS
    }
    return {
        "n": n,
        "status_counts": Counter(item["status"] for item in items),
        "overall": overall,
        "micro": pooled_scores(item["overall"] for item in items),
        "components": aggregate,
    }


def add_input_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--items-csv", type=Path, help="기존 EX/EM 문항별 결과 CSV")
    parser.add_argument("--testset", type=Path, help="테스트셋 JSONL (CSV 모드에서는 기준일 적용용)")
    parser.add_argument("--responses", type=Path, help="모델 생성 결과 responses.jsonl")
    parser.add_argument("--output-dir", type=Path, required=True)


def validate_input_arguments(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    if (args.items_csv and args.responses) or (not args.items_csv and not (args.testset and args.responses)):
        parser.error("--items-csv 또는 --testset과 --responses를 지정하세요.")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    add_input_arguments(parser)
    parser.add_argument(
        "--block-matching", choices=["aligned", "same-depth", "ignore-position"], default="aligned",
        help="aligned: 기존 블록 대응, same-depth: 같은 절·깊이에서 위치 무시, "
             "ignore-position: 같은 절에서 위치와 깊이 무시",
    )
    args = parser.parse_args()
    validate_input_arguments(parser, args)

    try:
        schema = base.load_schema(str(DDL))
        items = [score_row(row, schema, block_matching=args.block_matching) for row in input_rows(args)]
    except (OSError, ValueError, KeyError) as error:
        parser.exit(2, f"[오류] {error}\n")
    summary = summarize(items)
    summary["block_matching"] = args.block_matching

    args.output_dir.mkdir(parents=True, exist_ok=True)
    with (args.output_dir / "cm_items.jsonl").open("w", encoding="utf-8") as stream:
        for item in items:
            stream.write(json.dumps(item, ensure_ascii=False) + "\n")
    summary_path = args.output_dir / "cm_summary.json"
    summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"문항 {len(items)}건, CM F1({args.block_matching}, 문항 평균) "
          f"{summary['overall']['f1']:.2%} → {summary_path}")


if __name__ == "__main__":
    main()
