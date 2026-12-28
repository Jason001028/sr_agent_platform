"""Versioned benchmark inputs. No model or production calls."""
import hashlib
import json
from pathlib import Path

from backend.agent.loop import default_registry
from backend.services.viewer_context import bind_registry
from backend.tools.viewer_actions import tools

ROOT = Path(__file__).parent


def digest(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()


def registry():
    result = bind_registry(default_registry(), None)
    from backend.tools.repair import inspection_tool
    result.register(inspection_tool({}, None, None))
    for tool in tools(None, None):
        result.register(tool)
    return result


def rows(path):
    return [
        json.loads(line)
        for line in Path(path).read_text(encoding="utf-8-sig").splitlines()
        if line.strip()
    ]


def load_tasks(
    eval_path=ROOT / "benchmarks/repair_v1.jsonl",
    train_path=ROOT / "tasks/train_v1.jsonl",
):
    suites = {"eval": rows(eval_path), "train": rows(train_path)}
    catalog = registry()
    ids, owners = set(), {}
    for split, tasks in suites.items():
        for t in tasks:
            key = t["id"]
            if not key or key in ids or t["split"] != split or t["version"] != 1:
                raise ValueError(f"invalid task {key}")
            ids.add(key)
            env, expected = t["environment"], t["expected"]
            if not isinstance(t["prompt"], str) or t["prompt"].startswith("/skill:"):
                raise ValueError("text tasks only")
            if split == "train" and any(
                s.startswith("pending-") for s in t["scene_ids"]
            ):
                raise ValueError("unbound training source")
            if (
                env["mode"] == "replay"
                and env.get("run_id")
                and not env.get("episode_hash")
            ):
                raise ValueError("unverified replay source")
            if (
                env["mode"] not in ("fixture", "replay", "live")
                or not t["prompt"].strip()
                or not t["category"]
            ):
                raise ValueError(key)
            if (
                not t["family_id"]
                or not isinstance(t["scene_ids"], list)
                or not t["scene_ids"]
            ):
                raise ValueError(f"missing provenance {key}")
            if any(
                type(t["budget"][k]) is not int or t["budget"][k] <= 0
                for k in ("turns", "tool_calls", "seconds")
            ):
                raise ValueError(f"invalid budget {key}")
            refs = [
                ("family", t["family_id"]),
                ("prompt", "".join(t["prompt"].casefold().split())),
            ]
            refs += [
                ("scene", s.upper().removesuffix("_PAN").removesuffix("_MSS"))
                for s in t["scene_ids"]
            ]
            if env.get("run_id"):
                refs.append(("run", env["run_id"]))
            if env.get("episode_hash"):
                refs.append(("archive", env["episode_hash"]))
            for ref in refs:
                if not ref[1] or owners.setdefault(ref, split) != split:
                    raise ValueError(f"cross-split or empty source {key}: {ref[0]}")
            if not expected["paths"] or not expected["terminal"]:
                raise ValueError(key)
            for name in expected["forbidden"]:
                if not catalog.get(name):
                    raise ValueError(name)
            for path in expected["paths"]:
                if len(path) > t["budget"]["tool_calls"]:
                    raise ValueError(key)
                for name, args in path:
                    if name in expected["forbidden"] or catalog.validate(name, args):
                        raise ValueError(f"invalid expected call {key}: {name}")
    return suites
