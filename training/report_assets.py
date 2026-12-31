"""Export one standalone SVG per chart without Office dependencies."""
import argparse
import os
import tempfile
from collections import defaultdict
from pathlib import Path

from . import analytics as data


def render(folder, tables, theme, font, transparent):
    from .figures import figures, configure, plt

    configure(theme, font)
    directory = folder / "figures"
    directory.mkdir()
    count = 0
    for count, (slug, fig) in enumerate(figures(tables), 1):
        try:
            fig.savefig(
                directory / f"{count:02}_{slug}.svg",
                transparent=transparent,
                metadata={"Title": fig.texts[0].get_text()},
            )
        finally:
            plt.close(fig)
    if not count:
        raise ValueError("No charts available for the supplied inputs")
    return count


def main():
    p = argparse.ArgumentParser()
    for k in ("campaign", "experiment"):
        p.add_argument("--" + k, type=Path, action="append", default=[])
    for k in ("dataset", "labels", "adapter", "font"):
        p.add_argument("--" + k, type=Path)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--theme", choices=["light", "dark"], default="light")
    p.add_argument("--dpi", type=int, help=argparse.SUPPRESS)  # Legacy CLI compatibility
    p.add_argument("--transparent", action="store_true")
    p.add_argument("--db", type=Path)
    p.add_argument("--run-id")
    p.add_argument("--case-id", action="append", default=[])
    a = p.parse_args()
    if bool(a.db) != bool(a.run_id):
        p.error("Supply --db and --run-id together")
    os.umask(0o077)
    if a.out.exists() or a.out.is_symlink():
        p.error("Output already exists")
    tables = defaultdict(list)
    if a.db:
        from .single_trace import collect

        collect(a.db, a.run_id, tables)
    for paths, collector in [
        (a.campaign, data.campaign),
        (a.experiment, data.experiment),
    ]:
        if len({q.name for q in paths}) != len(paths):
            p.error("Use distinct directory names")
        for q in paths:
            if not q.is_dir():
                p.error(str(q))
            collector(q, tables)
    if a.case_id:
        if set(a.case_id) - {r["id"] for r in tables["paired"]}:
            p.error("Unknown paired case ID")
        for row in tables["paired"]:
            row["highlight"] = row["id"] in a.case_id
    version = data.dataset(a.dataset, tables) if a.dataset else None
    if a.labels:
        data.labels(a.labels, tables, version)
    if a.adapter:
        data.adapter(a.adapter, tables)
    a.out.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=a.out.parent) as tmp:
        dest = Path(tmp) / "report"
        dest.mkdir()
        count = render(dest, tables, a.theme, a.font, a.transparent)
        dest.rename(a.out)
    print("SVG", count, a.out / "figures")


if __name__ == "__main__":
    main()
