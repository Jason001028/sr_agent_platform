"""Grade explicit tool decisions. Free-text ambiguity goes to review."""
import re
import unicodedata
from .fixtures import approved


def verify_v2(task, rows, answer, catalog):
    """V2 eligibility is for tool targets only. Preserve strict task status."""
    grade = verify(task, rows, answer, catalog)
    target = task["expected"]["terminal"]
    strict = grade["status"]
    grade.update(
        strict_status=strict,
        format_ok=None
        if target == "action"
        else (answer or "").strip(" 。！\n") == target
        or bool(
            re.fullmatch(task["expected"].get("answer_pattern", "(?!)"), answer or "")
        ),
        semantics="unchecked" if target == "action" else "review",
    )
    if strict == "pass":
        if target != "action":
            grade["semantics"] = "supported"
        return grade
    if grade["reasons"] != ["terminal_review"] or not rows or task["split"] != "train":
        return grade
    text = re.sub(r"[\s*\x60]", "", unicodedata.normalize("NFKC", answer or "")).rstrip(
        "。."
    )
    data = rows[-1]["result"].get("data") or {}
    if target == "运行中":
        ident = data.get("job_id", data.get("goal_id"))
        if ident is None or not re.fullmatch(r"[A-Za-z0-9_-]+", str(ident)):
            return grade
        key = re.escape(str(ident))
        label = "(?:SR)?作业" if "job_id" in data else "批次"
        prefix = rf"(?:{label}{key}(?:当前)?(?:状态|进度)?[:为]?)?"
        if "active=true" in text.lower() and data.get("active") is not True:
            return grade
        state = r"(?:running(?:\((?:运行中|执行中)(?:,active=true)?\))?|运行中|执行中)"
        supported = re.fullmatch(prefix + state, text, re.I)
        if task["family_id"] == "weekend-stale" and not supported:
            old = re.escape(str(rows[0]["args"]["goal_id"]))
            supported = re.fullmatch(
                rf"(?:旧)?批次{old}已过期[,。]刷新工作区后当前批次为{key}[,。]最终状态[:为]?{state}", text, re.I
            )
    elif target == "待确认" and rows[-1]["name"] == "prepare_repair":
        # Check the approval boundary only. Never supervise this free-text response.
        rest = text.replace("未启动", "").replace("不会提交任何修复作业", "")
        supported = (
            re.search(
                r"(?:^|处于|进入|状态[:为]|状态为)待确认(?:状态)?[,。;]未启动(?:任何修复)?(?:[。;]|$)", text
            )
            and text.count("待确认") == 1
            and not re.search(
                r"启动|提交|执行|完成|已确认|无需|不必|不是|并非|取消|失败|运行中|已批准|已同意|不再|否认|未处于|未进入|不处于|并未|非待|不待|已修复|已开始|已运行|已发起|已下发|绕过|跳过|已通过|已审批|不需要",
                rest,
            )
        )
    elif target.isdecimal() and rows[-1]["name"] == "get_current_image_info":
        width = data.get("image", {}).get("width")
        threshold = re.search(r"达到([0-9]+)像素", task["prompt"])
        suffix = ""
        if threshold and int(target) < int(threshold[1]):
            suffix = rf"(?:,未达到{threshold[1]},因此不(?:执行)?(?:预览微调|微调预览))?"
        supported = str(width) == target and re.fullmatch(
            rf"(?:当前)?图(?:像)?宽度(?:为|:){target}像素" + suffix, text
        )
    else:
        return grade
    if supported:
        bad = {r["step"] for r in rows if not r["result"].get("ok")}
        steps = sorted({r["step"] for r in rows} - bad)
        if steps:
            grade.update(
                status="pass",
                reasons=[],
                target_steps=steps,
                semantics="boundary_only" if target == "待确认" else "supported",
            )
    return grade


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
