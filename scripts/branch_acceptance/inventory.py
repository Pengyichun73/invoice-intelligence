"""路由与状态静态台账；关联测试不等同于该路由已贯通。"""

import ast
import re

FAMILIES = {
    "documents": "documents",
    "runs": "extraction",
    "invoice_batches": "batch",
    "reviews": "reviews",
    "review_revisions": "reviews",
    "memory": "memory",
    "field_semantics": "field-publication",
    "field_alias_annotations": "field-publication",
    "memory_gold": "gold",
    "evaluations": "evaluation",
    "memory_effectiveness": "evaluation",
    "model_effectiveness": "evaluation",
    "training": "training",
    "promotion": "promotion",
    "transactions": "transactions",
    "accounting": "accounting",
    "code_harness": "harness",
    "code_harness_postmortems": "harness",
    "health": "identity",
}


def route_inventory(root):
    routes = []
    for file in sorted((root / "src/invoice_intelligence/api/routes").glob("*.py")):
        tree = ast.parse(file.read_text(encoding="utf-8"))
        prefix = ""
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "APIRouter":
                prefix = next(
                    (
                        v.value.value
                        for v in node.keywords
                        if v.arg == "prefix" and isinstance(v.value, ast.Constant)
                    ),
                    "",
                )
        tests = sorted(p.name for p in (root / "tests").glob(f"*{file.stem}*.py"))
        for node in tree.body:
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for decorator in node.decorator_list:
                if not isinstance(decorator, ast.Call) or not isinstance(
                    decorator.func, ast.Attribute
                ):
                    continue
                method = decorator.func.attr.upper()
                if method not in {"GET", "POST", "PUT", "PATCH", "DELETE"} or not decorator.args:
                    continue
                if not isinstance(decorator.args[0], ast.Constant):
                    continue
                routes.append(
                    {
                        "method": method,
                        "path": "/api/v1" + prefix + decorator.args[0].value,
                        "file": file.relative_to(root).as_posix(),
                        "line": node.lineno,
                        "handler": node.name,
                        "family": FAMILIES.get(file.stem, "unassigned"),
                        "test_candidates": tests,
                        "integration_status": "not_executed",
                    }
                )
    return routes


def annotate_routes(routes, requests):
    result = []
    for row in routes:
        pattern = "^" + re.sub(r"\{[^}]+\}", "[^/]+", row["path"]) + "$"
        matches = [
            r
            for r in requests
            if r["method"] == row["method"] and re.match(pattern, r["path"].split("?", 1)[0])
        ]
        result.append(
            {
                **row,
                "integration_status": "exercised" if matches else "not_executed",
                "statuses": sorted({r["status"] for r in matches}),
            }
        )
    return result


def state_inventory(root):
    rows = []
    for file in sorted((root / "src/invoice_intelligence/domain").glob("*.py")):
        tree = ast.parse(file.read_text(encoding="utf-8"))
        for node in tree.body:
            if not isinstance(node, ast.ClassDef) or not any(
                getattr(b, "id", None) == "StrEnum" for b in node.bases
            ):
                continue
            values = [
                item.value.value
                for item in node.body
                if isinstance(item, ast.Assign)
                and isinstance(item.value, ast.Constant)
                and isinstance(item.value.value, str)
            ]
            if values:
                rows.append(
                    {"type": node.name, "file": file.relative_to(root).as_posix(), "values": values}
                )
    return rows
