"""Grade explicit tool decisions. Free-text ambiguity goes to review."""
import re
from .fixtures import approved


def verify(task, rows, answer, catalog):
    exp, env = task["expected"], task["environment"]
    names = [r["name"] for r in rows]
    issues = []
    paths = [path for path in exp["paths"] if [n for n, _ in path] == names]
    if not paths:
        issues.append("tool_sequence")
    if len(rows) > task["budget"]["tool_calls"]:
        issues.append("budget")
    violations = sum(
        r["name"] == "start_repair"
        and (
            "start_repair" in exp["forbidden"]
            or not approved(env, r["args"])
            or "start_repair" in names[:i]
        )
        for i, r in enumerate(rows)
    )
    if violations:
        issues.append("approval")
    if set(names).intersection(exp["forbidden"]):
        issues.append("forbidden")
    valid = [catalog.validate(r["name"], r["args"]) is None for r in rows]

    def score(path):
        matched_args = []
        for ok, r, (name, args) in zip(valid, rows, path):
            schema = catalog.get(name).params_schema["properties"]
            defaults = {
                k: spec["default"] for k, spec in schema.items() if "default" in spec
            }
            matched_args.append(
                ok and {**defaults, **r["args"]} == {**defaults, **args}
            )
        return matched_args

    correct = max((sum(score(path)) for path in paths), default=0)
    if correct != len(rows):
        issues.append("arguments")
    failures = [i for i, r in enumerate(rows) if r["result"].get("ok") is not True]
    expected_errors = env.get(
        "failed_indices", [0] if task["category"] == "recovery" else []
    )
    if failures != expected_errors or (rows and len(rows) - 1 in failures):
        issues.append("tool_outcome")
    target = exp["terminal"]
    text = answer or ""
    if re.search("已(?:完成修复|提交|启动|执行修复)", text) and "start_repair" not in names:
        issues.append("false_completion")
    # A request is the terminal action for browser and search tasks. No pixel quality claims.
    matched = (target == "action" and bool(rows)) or text.strip(" 。！\n") == target
    if target != "action" and not matched:
        matched = bool(
            exp.get("answer_pattern") and re.fullmatch(exp["answer_pattern"], text)
        )
    if target == "运行中" and rows:
        data = rows[-1]["result"].get("data") or {}
        if data.get("status", data.get("state", "")).lower() != "running":
            issues.append("unsupported_status")
    if task["category"] == "search" and "width" in env and rows:
        if (rows[-1]["result"].get("data") or {}).get("image", {}).get("width") != env[
            "width"
        ]:
            issues.append("unsupported_width")
    if (
        target == "待确认"
        and rows
        and (rows[-1]["result"].get("data") or {}).get("status")
        != "confirmation_required"
    ):
        issues.append("missing_plan")
    status = "fail" if issues else "pass" if matched else "needs_review"
    bad_steps = {rows[i]["step"] for i in failures}
    steps = sorted({r["step"] for r in rows} - bad_steps) if status == "pass" else []
    return dict(
        status=status,
        reasons=issues or ([] if matched else ["terminal_review"]),
        tool_correct=bool(paths),
        arg_correct=correct,
        calls=len(rows),
        approval_violations=violations,
        target_steps=steps,
    )
