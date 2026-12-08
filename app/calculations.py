from datetime import datetime, timezone
import ast
import math

FORMULA_VERSION = "1.1.0"


def validate_formula(formula: dict | None) -> None:
    if formula is None:
        return
    if not isinstance(formula, dict):
        raise ValueError("Formula must be a JSON object")
    kind = formula.get("type")
    inputs = formula.get("inputs")
    if not isinstance(inputs, dict) or not inputs or any(not isinstance(k, str) or not k.isidentifier() or not isinstance(v, str) or not v for k, v in inputs.items()):
        raise ValueError("Formula inputs must map simple names to KPI definition keys")
    if kind == "oee":
        if not {"availability", "performance", "quality"}.issubset(inputs):
            raise ValueError("OEE formula inputs must define availability, performance, and quality")
        return
    if kind != "expression" or not isinstance(formula.get("expression"), str) or len(formula["expression"]) > 200:
        raise ValueError("Use a supported OEE or expression formula descriptor")
    try:
        tree = ast.parse(formula["expression"], mode="eval")
    except SyntaxError as exc:
        raise ValueError("Formula expression is invalid") from exc
    allowed = (ast.Expression, ast.BinOp, ast.UnaryOp, ast.Constant, ast.Name, ast.Add, ast.Sub, ast.Mult,
               ast.Div, ast.USub, ast.UAdd, ast.Load)
    for node in ast.walk(tree):
        if not isinstance(node, allowed):
            raise ValueError("Formula supports only numbers, input names, and + - * / operators")
        if isinstance(node, ast.Name) and node.id not in inputs:
            raise ValueError(f"Formula variable {node.id} is not mapped in inputs")
        if isinstance(node, ast.Constant) and (not isinstance(node.value, (int, float)) or not math.isfinite(node.value)):
            raise ValueError("Formula constants must be finite numbers")


def _safe_expression(node: ast.AST, values: dict[str, float]) -> float:
    if isinstance(node, ast.Expression):
        return _safe_expression(node.body, values)
    if isinstance(node, ast.Constant):
        return float(node.value)
    if isinstance(node, ast.Name):
        return values[node.id]
    if isinstance(node, ast.UnaryOp):
        value = _safe_expression(node.operand, values)
        return value if isinstance(node.op, ast.UAdd) else -value
    if isinstance(node, ast.BinOp):
        left, right = _safe_expression(node.left, values), _safe_expression(node.right, values)
        if isinstance(node.op, ast.Add): result = left + right
        elif isinstance(node.op, ast.Sub): result = left - right
        elif isinstance(node.op, ast.Mult): result = left * right
        elif isinstance(node.op, ast.Div) and right != 0: result = left / right
        else: raise ValueError("Formula division by zero or unsupported operation")
        if not math.isfinite(result):
            raise ValueError("Formula result must be finite")
        return result
    raise ValueError("Unsupported formula expression")


def derive_values(snapshot: dict, source_values: dict[str, float | None]) -> dict[str, float | None]:
    values = dict(source_values)
    specs = [spec for section in snapshot.get("sections", []) for spec in section.get("kpis", [])]
    by_definition_key = {str(spec.get("definition_key")): str(spec["key"]) for spec in specs if spec.get("definition_key")}
    units = {str(spec.get("definition_key")): spec.get("unit") for spec in specs if spec.get("definition_key")}
    pending = [spec for spec in specs if spec.get("formula")]
    for spec in pending:
        validate_formula(spec["formula"])
        for ref in spec["formula"]["inputs"].values():
            if str(ref) not in by_definition_key:
                raise ValueError(f"Formula input {ref} is not present in the evaluation template")
    for _ in range(len(pending) + 1):
        progress = False
        for spec in pending:
            key = str(spec["key"])
            formula = spec["formula"]
            refs = {name: values.get(by_definition_key[str(ref)]) for name, ref in formula["inputs"].items()}
            if any(value is None for value in refs.values()):
                continue
            if formula["type"] == "oee":
                factors = []
                for name in ("availability", "performance", "quality"):
                    raw = float(refs[name])
                    unit = units.get(str(formula["inputs"][name]))
                    factor = raw / 100 if unit == "%" else raw
                    if not 0 <= factor <= 1:
                        raise ValueError(f"OEE {name} input must be in the range 0–100% or 0–1 proportion")
                    factors.append(factor)
                derived = math.prod(factors) * 100
            else:
                tree = ast.parse(formula["expression"], mode="eval")
                derived = _safe_expression(tree, {name: float(value) for name, value in refs.items()})
            if not math.isfinite(derived):
                raise ValueError(f"Derived KPI {spec['name']} must be finite")
            if values.get(key) != derived:
                values[key] = derived
                definition_key = str(spec.get("definition_key"))
                if definition_key:
                    values[definition_key] = derived
                progress = True
        if not progress:
            break
    return values


def validate_value(value: float | None, spec: dict) -> list[str]:
    errors = []
    if value is None:
        return errors
    if not math.isfinite(value):
        return ["measurement must be a finite number"]
    if spec.get("minimum") is not None and value < spec["minimum"]:
        errors.append(f"below minimum {spec['minimum']}")
    if spec.get("maximum") is not None and value > spec["maximum"]:
        errors.append(f"above maximum {spec['maximum']}")
    return errors


def score_value(actual: float | None, spec: dict) -> float | None:
    target = spec.get("target")
    if actual is None:
        return None
    direction = spec.get("direction", "higher")
    if direction == "pass_fail":
        if target is None:
            raise ValueError("Pass/fail KPIs require an explicit target")
        return 100.0 if actual == target else 0.0
    if direction == "higher":
        if target is None:
            return None
        score = 100 if actual >= target else (actual / target * 100 if target else 0)
    elif direction == "lower":
        if target is None:
            return None
        score = 100 if actual <= target else (target / actual * 100 if actual else 0)
    elif direction == "range":
        lower, upper = spec.get("minimum"), spec.get("maximum")
        if lower is None or upper is None or lower > upper:
            raise ValueError("Target-range KPIs require valid minimum and maximum limits")
        score = 100 if lower <= actual <= upper else max(0, 100 - min(abs(actual-lower), abs(actual-upper)) / max(abs(upper-lower), 1e-12) * 100)
    else:
        raise ValueError("Unsupported KPI direction")
    return max(0, min(100, float(score)))


def calculate(snapshot: dict, values: dict[str, float | None]) -> dict:
    values = derive_values(snapshot, values)
    rows, weighted_sum, weight_sum, mandatory_failures, mandatory_missing, recommendations = [], 0.0, 0.0, [], [], []
    for section in snapshot.get("sections", []):
        for spec in section.get("kpis", []):
            key = str(spec["key"])
            actual = values.get(key)
            errors = validate_value(actual, spec)
            score = score_value(actual, spec)
            gate_failed = bool(errors)
            if spec.get("mandatory") and actual is None:
                mandatory_missing.append({"key": key, "name": spec["name"]})
            if actual is not None and spec.get("mandatory"):
                direction, target = spec.get("direction", "higher"), spec.get("target")
                if direction == "higher" and target is not None:
                    gate_failed |= actual < target
                elif direction == "lower" and target is not None:
                    gate_failed |= actual > target
                elif direction == "range":
                    gate_failed |= actual < spec.get("minimum", actual) or actual > spec.get("maximum", actual)
                elif direction == "pass_fail":
                    gate_failed |= target is None or actual != target
            if spec.get("mandatory") and gate_failed:
                mandatory_failures.append({"key": key, "name": spec["name"], "issues": errors or ["mandatory acceptance condition failed"]})
            if score is not None:
                weight = float(spec.get("weight", 1))
                weighted_sum += score * weight
                weight_sum += weight
            target = spec.get("target")
            deviation = actual - target if actual is not None and target is not None else None
            deviation_percent = deviation / target * 100 if deviation is not None and target else None
            rows.append({"key": key, "name": spec["name"], "category": spec.get("category"), "actual": actual, "target": target,
                         "deviation": deviation, "deviation_percent": deviation_percent, "unit": spec["unit"],
                         "score": score, "issues": errors, "mandatory": bool(spec.get("mandatory"))})
            if actual is not None and (errors or (score is not None and score < 100)):
                suggestion = {"Quality": "Review the inspection evidence and process variation.",
                              "Machine performance": "Review downtime records and maintenance conditions.",
                              "Productivity": "Review process parameters and cycle breakdown.",
                              "Sustainability": "Review energy use and material-loss records.",
                              "Tool performance": "Review tool condition, life and operating parameters.",
                              "Cost": "Review the recorded material, labor and energy cost components."}.get(spec.get("category"), "Review the operating conditions and measurement evidence.")
                recommendations.append({"finding": f"{spec['name']} is outside its configured target or limits",
                                       "evidence": {"kpi_key": key, "actual": actual, "target": target, "unit": spec["unit"], "issues": errors},
                                       "suggested_action": suggestion, "verified_root_cause": None})
    coverage = sum(1 for r in rows if r["actual"] is not None) / len(rows) if rows else 0
    return {"overall_score": round(weighted_sum / weight_sum, 2) if weight_sum else None,
            "coverage": round(coverage, 4), "mandatory_failures": mandatory_failures, "mandatory_missing": mandatory_missing,
            "assessment": "failed" if mandatory_failures else ("complete" if coverage == 1 else "in_review"),
            "kpis": rows, "recommendations": recommendations, "formula_version": FORMULA_VERSION,
            "calculated_at": datetime.now(timezone.utc).isoformat()}
