"""Probe the served OpenAI tool-call contract without executing any tools."""

import argparse
import json
from urllib.request import Request, urlopen


def probe(url, model):
    data = dict(
        model=model,
        temperature=0,
        max_tokens=512,
        stream=False,
        messages=[
            dict(
                role="user", content="请调用 lookup_scene 查询影像 SR001，仅调用一次。"
            )
        ],
        tools=[
            dict(
                type="function",
                function=dict(
                    name="lookup_scene",
                    description="查询影像",
                    parameters=dict(
                        type="object",
                        properties=dict(scene_id=dict(type="string")),
                        required=["scene_id"],
                    ),
                ),
            )
        ],
    )
    req = Request(
        url.rstrip("/") + "/chat/completions",
        data=json.dumps(data).encode(),
        headers={"Content-Type": "application/json"},
    )
    with urlopen(req, timeout=180) as response:
        result = json.load(response)
    (call,) = result["choices"][0]["message"]["tool_calls"]
    fn = call["function"]
    if (
        not call.get("id")
        or fn["name"] != "lookup_scene"
        or json.loads(fn["arguments"]) != {"scene_id": "SR001"}
    ):
        raise ValueError("Unexpected tool call: " + repr(call))
    return call


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--base-url", default="http://127.0.0.1:8101/v1")
    p.add_argument("--model", required=True)
    a = p.parse_args()
    print(probe(a.base_url, a.model))
