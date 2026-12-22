"""Simulated tool boundary. Never invoke the supplied production callback."""
import json
from backend.tools.contract import ok, err


def approved(env, args):
    a = env.get("approval") or {}
    return (
        a.get("confirmed") is True
        and a.get("id") == args.get("plan_id")
        and a.get("version") == args.get("plan_version")
        and a.get("workspace") == env.get("workspace_version", 1)
        and a.get("expires", 0) > env.get("now", 10)
    )


def snapshot(env):
    items = [
        dict(scene_id=f"sim-{n}", name=f"GF0{6+n%2}_SEG{n}_L1_PAN") for n in range(5)
    ]
    return env.get("snapshot") or dict(
        version=1,
        current=dict(id=1, name=items[0]["name"]),
        selected_ids=[1, 2],
        workspace=dict(version=1, items=items, total=5, local_only=0, truncated=False),
    )


class Fixture:
    def __init__(self, env):
        self.env = env
        self.timed_out = False
        self.started = False

    def execute(self, name, args):
        env = self.env
        if name == "query_batch_repair":
            if args["goal_id"] != env.get("goal"):
                return err("批次标识过期，请刷新工作区")
            return ok(dict(goal_id=env["goal"], status="running"))
        if name == "sr_job_status":
            if args["job_id"] != env.get("job"):
                return err("作业不存在")
            if env.get("timeout_once") and not self.timed_out:
                self.timed_out = True
                return err("查询临时超时")
            return ok(dict(job_id=env["job"], state="RUNNING", active=True))
        if name == "get_repair_workspace":
            return ok(dict(goal_id=env.get("goal"), missing=bool(env.get("missing"))))
        if name == "get_current_image_info":
            return (
                err("影像缺失")
                if env.get("missing")
                else ok(dict(image=dict(width=env.get("width", 4096))))
            )
        if name == "prepare_repair":
            return ok(
                dict(
                    plan_id="P0",
                    status="confirmation_required",
                    scope=args.get("scope"),
                )
            )
        if name == "start_repair":
            if not approved(env, args) or self.started:
                return err("未确认、版本已变化或重复提交")
            self.started = True
            return ok(dict(goal_id="B99", status="started"))
        if name == "search_scenes":
            return ok(dict(count=0, results=[], source="fixture"))
        if name == "production_report" and args.get("action") == "count":
            from datetime import date, timedelta
            end = date.fromisoformat(args["end_date"])
            return ok(dict(action="count", start=(end-timedelta(days=args.get("days",1)-1)).isoformat(),
                           end=end.isoformat(), total=0, counts={}, missing_days=[]))
        if name == "prepare_sr_fine_tune":
            return ok(dict(preview=True, parameters=args))
        if name in ("manage_collection", "control_viewer"):
            return ok(dict(action=args["action"], status="requested"))
        return err("离线环境未提供该操作")


def scripted(task):
    """Protocol smoke test only. Never used for training or model evaluation."""
    path = task["expected"]["paths"][0]
    groups = iter(
        [path]
        if path and all(name == "control_viewer" for name, _ in path)
        else [[call] for call in path]
    )

    def chat(messages, tools):
        group = next(groups, None)
        if group is None:
            return dict(
                content=task["expected"]["terminal"],
                finish_reason="stop",
                tool_calls=[],
            )
        return dict(
            content=None,
            finish_reason="tool_calls",
            tool_calls=[
                dict(
                    id=f"call-{len(messages)}-{i}",
                    name=name,
                    arguments=json.dumps(args, ensure_ascii=False),
                )
                for i, (name, args) in enumerate(group)
            ],
        )

    return chat
