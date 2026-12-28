"""Pair first attempts by case ID and report both coverage and regressions."""

import argparse
import csv
from collections import Counter
from pathlib import Path

from .experiment import read


def report(out):
    a, b = [read(out / (stage + ".json")) for stage in ("baseline", "finetuned")]
    if (a["benchmark"], a["smoke"]) != (b["benchmark"], b["smoke"]):
        raise ValueError("Incompatible evaluations")
    x, y = [{r["id"]: r for r in d["results"]} for d in (a, b)]
    if (
        not x
        or x.keys() != y.keys()
        or len(x) != len(a["results"])
        or len(y) != len(b["results"])
    ):
        raise ValueError("Unpaired results")
    changes = Counter()
    failures = []
    with (out / "comparison.csv").open("w", newline="", encoding="utf-8-sig") as f:
        writer = csv.writer(f)
        writer.writerow(
            [
                "id",
                "category",
                "baseline",
                "finetuned",
                "change",
                "before_reasons",
                "after_reasons",
                "before_tokens",
                "after_tokens",
                "before_run",
                "after_run",
            ]
        )
        for key, left in x.items():
            right = y[key]
            old, new = left["status"], right["status"]
            if {old, new} - {"pass", "fail"}:
                change = "ungraded"
            elif old == new:
                change = "unchanged"
            else:
                change = "gain" if new == "pass" else "regression"
            changes[change] += 1
            reasons = [" / ".join(r.get("reasons", [])) for r in (left, right)]
            writer.writerow(
                [
                    key,
                    left["category"],
                    old,
                    new,
                    change,
                    *reasons,
                    left.get("tokens"),
                    right.get("tokens"),
                    left.get("run_id"),
                    right.get("run_id"),
                ]
            )
            if new != "pass" or change == "ungraded":
                failures.append(
                    f"- {key} · {old} → {new} · {reasons[0] or '—'} → {reasons[1] or '—'}"
                )
    title = "脚本自测（无模型成绩）" if a["smoke"] else "微调前后固定集评测"
    lines = [
        "# " + title,
        "",
        f"{a['model']} → {b['model']}  ",
        f"评测指纹 `{a['benchmark']}`",
        "",
        f"共 {len(x)} 条，改善 {changes['gain']}，退化 {changes['regression']}，持平 {changes['unchanged']}，至少一侧未判定 {changes['ungraded']}。",
        "",
        "|指标|基座|微调|变化（百分点）|",
        "|---|---:|---:|---:|",
    ]
    for k, label in [
        ("pass_all", "全量通过"),
        ("pass_graded", "已判定通过"),
        ("tool_accuracy", "工具选择"),
        ("argument_accuracy", "参数正确"),
        ("recovery", "异常恢复"),
    ]:
        u, v = [d["summary"][k] for d in (a, b)]

        def show(r):
            return f"{r['n']}/{r['d']} ({r['rate']:.1%})" if r["d"] else "—"

        delta = f"{100*(v['rate']-u['rate']):+.2f}" if u["d"] and v["d"] else "—"
        lines.append(f"|{label}|{show(u)}|{show(v)}|{delta}|")
    for d in (a, b):
        s = d["summary"]
        pair = d["pairs"]["overall"]
        lines.extend(
            [
                "",
                f"**{d['model']}**　状态 {s['status']}，审批违规 {s['violations']} 次，反事实双侧严格通过 {pair['both_strict']}/{pair['pairs']}，已知 Token {s['known_tokens']}（缺失 {s['unknown_usage']} 条）。",
            ]
        )
    training = out / "training_metrics.json"
    deployment = b.get("deployment")
    if deployment:
        lines.extend(
            [
                "",
                f"Adapter `{deployment['adapter']}`，SHA256 `{deployment['adapter_sha256']}`，推理策略 {deployment['strategy']}。",
            ]
        )
    if (
        training.exists()
        and not a["smoke"]
        and deployment
        and read(training).get("adapter_sha256") == deployment["adapter_sha256"]
    ):
        t = read(training)
        lines.extend(
            [
                "",
                f"训练状态 {t['status']}，步数 {t.get('step')}，Loss {t.get('loss')}，验证 Loss {t.get('eval_loss')}，设备采样峰值 MiB {t['gpu_peak_mib']}。",
            ]
        )
    lines.extend(["", "## 失败与未判定案例", "", *failures] if failures else [])
    (out / "report.md").write_text("\n".join(lines) + "\n", encoding="utf8")


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--out", type=Path, required=True)
    report(p.parse_args().out)
