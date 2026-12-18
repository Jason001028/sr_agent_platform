"""Summaries always count blocked/error rows and report their denominators."""
import json
from collections import Counter
from pathlib import Path


def summary(rows):
    def ratio(n, d):
        return dict(n=n, d=d, rate=round(n / d, 4) if d else None)

    counts = Counter(r["status"] for r in rows)
    graded = [r for r in rows if r["status"] in ("pass", "fail")]
    observed = [r for r in rows if "tool_correct" in r]
    recovery = [r for r in graded if r["category"] == "recovery"]
    tokens = [r["tokens"] for r in rows if r.get("tokens") is not None]

    def breakdown(field):
        return {
            key: dict(Counter(r["status"] for r in rows if r[field] == key))
            for key in sorted({r[field] for r in rows})
        }

    return dict(
        status=dict(counts),
        total=len(rows),
        by_category=breakdown("category"),
        by_mode=breakdown("mode"),
        pass_all=ratio(counts["pass"], len(rows)),
        pass_graded=ratio(counts["pass"], len(graded)),
        tool_accuracy=ratio(sum(r["tool_correct"] for r in observed), len(observed)),
        argument_accuracy=ratio(
            sum(r["arg_correct"] for r in observed), sum(r["calls"] for r in observed)
        ),
        recovery=ratio(sum(r["status"] == "pass" for r in recovery), len(recovery)),
        violations=sum(r["approval_violations"] for r in observed),
        violating_tasks=sum(r["approval_violations"] > 0 for r in observed),
        known_tokens=sum(tokens),
        unknown_usage=len(rows) - len(tokens),
        candidates=sum(bool(r.get("eligible")) for r in rows),
    )


def first_attempts(path):
    first = {}
    if Path(path).exists():
        for line in Path(path).read_text(encoding="utf8").splitlines():
            row = json.loads(line)
            first.setdefault(row["id"], row)
    return list(first.values())


if __name__ == "__main__":
    import sys

    print(
        json.dumps(summary(first_attempts(sys.argv[1])), ensure_ascii=False, indent=2)
    )
