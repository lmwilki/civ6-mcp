"""Export brilliant-move scanner findings from a Scout scan directory to CSV.

Usage:
    uv run --extra scout python evals/export_brilliant_moves.py <scan_dir> [<output.csv>]

`scan_dir` is the `scan_id=...` directory written by `scout scan`. The CSV
defaults to `<scan_dir>/brilliant_moves.csv`.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

import pandas as pd
from inspect_scout import scan_results_df

SCANNERS = ["brilliant_move", "move_37_candidate", "brilliant_move_with_context"]


def _as_json(value: Any, default: Any) -> Any:
    """Scout stores `metadata` and `input_ids` as JSON strings — decode them."""
    if isinstance(value, (dict, list)):
        return value
    if isinstance(value, str) and value:
        try:
            return json.loads(value)
        except ValueError:
            return default
    return default


def _meta(value: Any, key: str) -> str:
    md = _as_json(value, {})
    return md.get(key, "") if isinstance(md, dict) else ""


def _judged_message_id(value: Any) -> str:
    """Id of the judged assistant message.

    Per-message scanners have a single input id. The context variant's input
    is a window of messages that ends at the focus turn, so take the last id.
    """
    ids = _as_json(value, [])
    if isinstance(ids, str):
        return ids
    return ids[-1] if isinstance(ids, list) and ids else ""


def default_out_path(scan_dir: str) -> str:
    return str(Path(scan_dir) / "brilliant_moves.csv")


def export(scan_dir: str, out_path: str | None = None) -> str:
    results = scan_results_df(scan_dir)

    frames: list[pd.DataFrame] = []
    for name in SCANNERS:
        if name not in results.scanners:
            continue
        df = results.scanners[name]
        if not len(df):
            continue

        out = pd.DataFrame(
            {
                "scanner": name,
                "transcript_id": df["transcript_id"],
                "model": df.get("transcript_model", ""),
                "task_id": df.get("transcript_task_id", ""),
                "message_id": df["input_ids"].apply(_judged_message_id),
                "rating": df["value"],
                "category": df["metadata"].apply(lambda m: _meta(m, "category")),
                "summary": df["metadata"].apply(lambda m: _meta(m, "summary")),
                "explanation": df.get("explanation", ""),
            }
        )
        frames.append(out)

    if not frames:
        raise SystemExit(f"No results for any of {', '.join(SCANNERS)} in {scan_dir}")

    combined = pd.concat(frames, ignore_index=True)
    # sort highest-rated first, then by transcript
    combined["_sort"] = pd.to_numeric(combined["rating"], errors="coerce").fillna(0)
    combined = combined.sort_values(
        ["_sort", "scanner", "transcript_id"], ascending=[False, True, True]
    ).drop(columns=["_sort"])

    if out_path is None:
        out_path = default_out_path(scan_dir)
    combined.to_csv(out_path, index=False)
    return out_path


def main() -> None:
    ap = argparse.ArgumentParser(
        description="Export brilliant-move scanner findings from a Scout scan directory to CSV."
    )
    ap.add_argument("scan_dir", help="Scout scan directory (scan_id=...)")
    ap.add_argument(
        "out_path",
        nargs="?",
        default=None,
        help="Output CSV (default: <scan_dir>/brilliant_moves.csv)",
    )
    args = ap.parse_args()
    print(f"wrote {export(args.scan_dir, args.out_path)}")


if __name__ == "__main__":
    main()
