"""Strict action replay from an approved text-only V2 archive."""
import json
from backend.services.training_capture import load_episode
from backend.tools.contract import err


def actions(episode):
    results = {(r["turn"], r["tool_call_id"]): r for r in episode["tool_results"]}
    if len(results) != len(episode["tool_results"]):
        raise ValueError("duplicate result")
    rows = []
    for index, step in enumerate(episode["steps"]):
        if step["kind"] != "agent" or any(
            block.get("type") != "text"
            for m in step["messages"]
            if isinstance(m.get("content"), list)
            for block in m["content"]
        ):
            raise ValueError("non-text episode")
        for call in step["assistant"].get("tool_calls", []):
            fn = call["function"]
            result = results.pop((step["turn"], call["id"]), None)
            if not result or result["name"] != fn["name"]:
                raise ValueError("unpaired call")
            rows.append(
                dict(
                    step=index,
                    name=fn["name"],
                    args=json.loads(fn["arguments"]),
                    result=result["result"],
                )
            )
    if results:
        raise ValueError("orphan result")
    return rows


class Replay:
    def __init__(self, root, env):
        from .tasks import digest

        episode = load_episode(root, env["run_id"])
        if digest(episode) != env["episode_hash"]:
            raise ValueError("source changed")
        self.rows = actions(episode)
        self.index = 0
        self.miss = False

    def execute(self, name, args):
        row = self.rows[self.index] if self.index < len(self.rows) else None
        if self.miss or not row or row["name"] != name or row["args"] != args:
            self.miss = True
            return err("replay_miss")
        self.index += 1
        return row["result"]
