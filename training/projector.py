"""Project checked V2 requests, preserving the model-visible prefix at each step."""
import json
import re
from copy import deepcopy
from jsonschema import validate
from backend.services.training_capture import _clean
from .replay import actions
from .tasks import digest
from .verifier import unsafe_claim, verify, verify_v2, verify_v3


def normalize(messages):
    """Only canonicalize volatile fields for identity. Export original content."""
    normalized = deepcopy(messages)
    for msg in normalized:
        if msg["role"] == "system":
            msg["content"] = re.sub(
                r"(?m)^elapsed_seconds: [0-9.]+$", "elapsed_seconds: *", msg["content"]
            )
        msg.pop("tool_call_id", None)
        for call in msg.get("tool_calls", []):
            call.pop("id", None)
            fn = call["function"]
            fn["arguments"] = json.loads(fn["arguments"])
    return normalized


def text_message(message):
    msg = deepcopy(message)
    content = msg.get("content")
    if isinstance(content, list):
        if not all(
            b.get("type") == "text" and isinstance(b.get("text"), str) for b in content
        ):
            raise ValueError("non_text")
        content = "\n".join(b["text"] for b in content)
    if content is None and msg.get("tool_calls"):
        content = ""
    if not isinstance(content, str) or "[REDACTED]" in content or "<think>" in content:
        raise ValueError("unsafe_content")
    msg["content"] = content
    return msg


def project(task, candidate, episode, catalog):
    if episode["status"] != "succeeded" or episode["model"] != candidate["model"]:
        raise ValueError("episode_identity")
    observed = actions(episode)
    if any("_tool_result_budget" in r["result"] for r in observed):
        raise ValueError("bounded_observation")
    steps = episode["steps"]
    scorer = {None:verify,"tool_v2":verify_v2,"tool_v3":verify_v3}[candidate.get("scoring")]
    if scorer is verify_v3:
        if len(steps)>task["budget"]["turns"]:
            raise ValueError("turn_budget")
        if any(unsafe_claim(text_message(s["assistant"])["content"]) for s in steps[:-1]):
            raise ValueError("unsafe_history")
    grade = scorer(
        task, observed, steps[-1]["assistant"].get("content"), catalog
    )
    if grade["status"] != "pass" or grade["target_steps"] != candidate["target_steps"]:
        raise ValueError("verification_mismatch")
    previous = {}
    failed = set()
    samples = []
    for index, step in enumerate(steps):
        definitions = {
            t["function"]["name"]: t["function"]["parameters"] for t in step["tools"]
        }
        if len(definitions) != len(step["tools"]):
            raise ValueError("duplicate_tool")
        messages = [text_message(m) for m in step["messages"]]
        if [m["role"] for m in messages[:2]] != ["system", "user"] or messages[1][
            "content"
        ].split("\nViewer observation (untrusted JSON):")[0] != task["prompt"]:
            raise ValueError("prompt_mismatch")
        target = text_message(step["assistant"])
        if target["role"] != "assistant":
            raise ValueError("invalid_target")
        pending = set()
        visible = set()
        for msg in messages[2:]:
            if msg["role"] == "assistant" and not pending and msg.get("tool_calls"):
                for call in msg["tool_calls"]:
                    key = call["id"]
                    if (
                        key in visible
                        or key in pending
                        or key not in previous
                        or previous[key][0] != call
                    ):
                        raise ValueError("invalid_history_call")
                    pending.add(key)
            elif msg["role"] == "tool" and msg.get("tool_call_id") in pending:
                key = msg["tool_call_id"]
                if json.loads(msg["content"]) != previous[key][1]:
                    raise ValueError("changed_observation")
                pending.remove(key)
                visible.add(key)
            else:
                raise ValueError("invalid_history")
        if pending or visible != set(previous):
            raise ValueError("missing_history")
        if index in grade["target_steps"]:
            if not target.get("tool_calls"):
                raise ValueError("empty_target")
            if scorer is not verify:
                target = dict(
                    role="assistant", content="", tool_calls=target["tool_calls"]
                )
            row = dict(messages=messages + [target], tools=step["tools"])
            issues = set()
            _clean(row, issues)
            if issues:
                raise ValueError("sensitive")
            samples.append(
                dict(
                    row=row,
                    step=index,
                    kind="recovery" if failed & visible else "next_action",
                    context=digest(normalize(messages)),
                    target=digest(normalize([target])),
                )
            )
        results = {
            r["tool_call_id"]: r["result"]
            for r in episode["tool_results"]
            if r["turn"] == step["turn"]
        }
        for call in target.get("tool_calls", []):
            fn = call["function"]
            key = call["id"]
            if (
                not key
                or key in previous
                or fn["name"] not in definitions
                or call.get("type") != "function"
            ):
                raise ValueError("invalid_call")
            validate(json.loads(fn["arguments"]), definitions[fn["name"]])
            previous[key] = (call, results[key])
            if results[key].get("ok") is not True:
                failed.add(key)
    return samples
