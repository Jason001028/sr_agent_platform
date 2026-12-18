"""Read-only DN audit, run with /opt/sr-venv/bin/python. No model imports."""
import argparse
import ast
import json
import re
from pathlib import Path
from xml.etree import ElementTree as ET


def audit(folder):
    bits = int(ET.parse(folder / "original.xml").findtext(".//DataBits"))
    if not 1 <= bits <= 16:
        raise ValueError("Invalid DataBits")
    limit = (1 << bits) - 1
    data = json.loads((folder / "progress.json").read_text(encoding="utf8"))
    print("\n#", folder.name, data.get("model", "unrecorded"), "DataBits", bits, "XML max", limit)
    for mode in ("recursive", "iterative"):
        conf = folder / mode / "config.xml"
        yml = Path(ET.parse(conf).findtext(".//OPT"))
        if yml.is_file():
            print(mode, yml, [line.strip() for line in yml.read_text(encoding="utf8").splitlines()
                              if re.match(r"\s*(max_dn|pretrain_model_G)\s*:", line)])
        baseline = data.get("baseline")
        for row in data["rows"]:
            if row["mode"] != mode or not baseline:
                continue
            target = Path(row["output"])
            log = folder / mode / (target.stem + ".partial.log")
            print(" ", mode, row["index"], row["state"], "input [min,max]/D",
                  [round(baseline[k]/limit, 6) for k in ("minimum", "maximum")])
            if log.is_file():
                with log.open(encoding="utf8", errors="replace") as stream:
                    for line in stream:
                        if re.search(r"max_DN:|Input ori img min|Output min|Exception in thread|Traceback|out of memory|could not broadcast|RuntimeError:", line, re.I):
                            print("  ", line.strip()[-250:])
            else:
                print("  log missing", log)
            baseline = row.get("stats")


def inspect_source(path):
    text = path.read_text(encoding="utf-8-sig", errors="replace")
    tree = ast.parse(text)
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name in {
            "get_LQ_tile", "tensor2img_fast_trt", "feed_data_grid", "get_current_visuals"
        }:
            print(path, node.lineno, ast.get_source_segment(text, node))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, default=Path("/DiskArray/tmp/wangrz/sr_agent_work/sr_experiments"))
    parser.add_argument("--bundle", type=Path, default=Path("/DiskArray/tmp/wangrz/mmsr_bundle_240617/codes"))
    args = parser.parse_args()
    for number in (104, 106, 107, 108, 109, 110):
        try:
            audit(args.root / str(number))
        except (OSError, ValueError, TypeError, KeyError, ET.ParseError) as error:
            print(number, "audit unavailable", error)
    for file in [args.bundle / "utils/util.py", *sorted((args.bundle / "models").glob("SR_model*.py"))]:
        try:
            inspect_source(file)
        except (OSError, SyntaxError) as error:
            print(file, error)

