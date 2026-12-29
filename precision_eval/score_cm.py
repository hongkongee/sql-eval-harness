"""PostgreSQL SQL 구성요소 일치(CM). 쿼리 블록별 부분 일치를 집계한다.

바깥 SELECT는 서로 비교하고, 같은 부모 아래의 CTE·서브쿼리·집합 연산
분기는 AST 등장 순서대로 비교한다. SELECT와 ORDER BY의 순서를 유지하고
WHERE, HAVING, JOIN ON의 최상위 AND 조건은 절 안에서 순서 없이 비교한다.
OR 묶음, 값, 연산자, JOIN 종류는 유지한다. CTE 이름과 출력 별칭도 유지한다.
조건 이동이나 SQL의 실행 결과 동등성은 판정하지 않는다.

입력: 기존 items.csv 또는 독립 테스트셋과 모델의 responses.jsonl.
출력: cm_items.jsonl(문항별 불일치), cm_summary.json(전체 및 구성요소별 micro P/R/F1).
"""
from __future__ import annotations

import argparse
from collections import Counter
import csv
import json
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


def render(node: exp.Expression) -> str:
    """하위 쿼리 본문은 별도 블록으로 채점한다."""
    return node.transform(
        lambda part: exp.Var(this="<하위 쿼리>") if isinstance(part, QUERY_BLOCKS) else part
    ).sql(dialect="postgres", comments=False)


def predicates(node: exp.Expression):
    node = node.unnest()
    if isinstance(node, exp.And):
        yield from predicates(node.this)
        yield from predicates(node.expression)
    else:
        yield render(node)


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


def child_blocks(node: exp.Expression):
    for child in node.iter_expressions():
        if isinstance(child, QUERY_BLOCKS):
            yield child
        else:
            yield from child_blocks(child)


def collect_components(node: exp.Expression, path: str, result: dict) -> None:
    def add(component, value):
        result.setdefault(component, Counter())[(path, value)] += 1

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
    for pos, child in enumerate(child_blocks(node), 1):
        collect_components(child, f"{path}.{pos}", result)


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


def parse_components(sql: str, schema: dict, as_of: str | None) -> dict:
    result = {}
    collect_components(normalize_query(sql, schema, as_of), "1", result)
    return result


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

    responses = index_rows(base.load_jsonl(str(args.responses)), "모델 응답")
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


def compare_component(expected: Counter, actual: Counter) -> dict:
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


def score_row(row, schema: dict) -> dict:
    key, gold_sql, predicted_sql, as_of, metadata = row
    item = {"id": key, **metadata}
    try:
        gold = parse_components(gold_sql or "", schema, as_of)
    except (SqlglotError, ValueError) as error:
        return {**item, "status": "gold_parse_error", "error": str(error)}

    predicted = {}
    status = "missing_response" if predicted_sql is None else "ok"
    if predicted_sql is not None:
        try:
            predicted = parse_components(predicted_sql, schema, as_of)
        except (SqlglotError, ValueError) as error:
            status = "prediction_parse_error"
            item["error"] = str(error)

    components = {}
    for name in COMPONENTS:
        expected, actual = gold.get(name, Counter()), predicted.get(name, Counter())
        if expected or actual:
            components[name] = compare_component(expected, actual)
    return {**item, "status": status, "components": components}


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
    args = parser.parse_args()
    validate_input_arguments(parser, args)

    try:
        schema = base.load_schema(str(DDL))
        items = [score_row(row, schema) for row in input_rows(args)]
    except (OSError, ValueError, KeyError) as error:
        parser.exit(2, f"[오류] {error}\n")
    counts = Counter(item["status"] for item in items)
    aggregate = {}
    for name in COMPONENTS:
        rows = [item["components"][name] for item in items if name in item.get("components", {})]
        aggregate[name] = scores(*(sum(row[key] for row in rows)
                                   for key in ("matched", "predicted", "gold")))
    overall = scores(*(sum(component[key] for component in aggregate.values())
                       for key in ("matched", "predicted", "gold")))
    summary = {"n": len(items), "status_counts": counts, "overall": overall, "components": aggregate}

    args.output_dir.mkdir(parents=True, exist_ok=True)
    with (args.output_dir / "cm_items.jsonl").open("w", encoding="utf-8") as stream:
        for item in items:
            stream.write(json.dumps(item, ensure_ascii=False) + "\n")
    summary_path = args.output_dir / "cm_summary.json"
    summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"문항 {len(items)}건, 상태 {dict(counts)} → {summary_path}")


if __name__ == "__main__":
    main()
