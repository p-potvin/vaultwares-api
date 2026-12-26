"""The commit figures of the Work Impact page, worked out here so the browser does not need every commit."""

import math
from typing import Any, Dict, Iterable, List, NamedTuple, Optional, Sequence

# A commit above this many clean lines is an outlier, unless it only moves ledger events around.
OUTLIER_LINES = 40_000
_LEDGER_MESSAGES = (
    "json spool",
    "batch of json",
    "archive agent-ledger",
    "events/2026",
    "agent-ledger events",
)
_BUCKET_EDGES = (0, 10, 25, 50, 100, 200, 400, 800, 1600, 3200, 6400)


class CommitRow(NamedTuple):
    project: str
    sha: str
    day: str
    insertions: int
    deletions: int
    files: int
    clean_insertions: int
    clean_deletions: int

    @property
    def clean_lines(self) -> int:
        return self.clean_insertions + self.clean_deletions


def _round(value: float) -> int:
    """Half rounds up, as in JavaScript."""
    return math.floor(value + 0.5)


def _quantile(ordered: Sequence[int], q: float) -> float:
    if not ordered:
        return 0
    index = q * (len(ordered) - 1)
    low, high = math.floor(index), math.ceil(index)
    return ordered[low] + (index - low) * (ordered[high] - ordered[low])


def _buckets(values: Iterable[int]) -> List[Dict[str, Any]]:
    counts = [0] * len(_BUCKET_EDGES)
    for value in values:
        counts[max(i for i, edge in enumerate(_BUCKET_EDGES) if i == 0 or value >= edge)] += 1
    labels = [f"{low}–{high}" for low, high in zip(_BUCKET_EDGES, _BUCKET_EDGES[1:])]
    labels.append(f"{_BUCKET_EDGES[-1]}+")
    return [{"edge": label, "count": count} for label, count in zip(labels, counts) if count]


def _month_boxes(rows: Sequence[CommitRow]) -> List[Dict[str, Any]]:
    months: Dict[str, List[int]] = {}
    for row in rows:
        months.setdefault(row.day[:7], []).append(row.clean_lines)
    boxes = []
    for month, values in sorted(months.items()):
        values.sort()
        boxes.append(
            {
                "month": month,
                "min": values[0],
                "q1": _round(_quantile(values, 0.25)),
                "median": _round(_quantile(values, 0.5)),
                "q3": _round(_quantile(values, 0.75)),
                "max": values[-1],
            }
        )
    return boxes


def _tech_row(label: str, insertions: int, deletions: int, files: Optional[int]) -> Dict[str, Any]:
    return {
        "label": label,
        "insertions": insertions,
        "deletions": deletions,
        "files": files,
        "churn": insertions + deletions,
        "net": insertions - deletions,
    }


def _tech_volume(rows: Sequence[CommitRow]) -> Dict[str, Any]:
    raw_in, raw_out = sum(r.insertions for r in rows), sum(r.deletions for r in rows)
    clean_in, clean_out = sum(r.clean_insertions for r in rows), sum(r.clean_deletions for r in rows)
    files = sum(r.files for r in rows)
    return {
        "raw": _tech_row("Raw", raw_in, raw_out, files),
        "clean": _tech_row("Clean", clean_in, clean_out, files),
        # The number of files left out is not recorded, only their lines.
        "excluded": _tech_row("Excluded", raw_in - clean_in, raw_out - clean_out, None),
    }


def outlier_rows(rows: Sequence[CommitRow]) -> List[CommitRow]:
    """Commits big enough to be outliers; their messages still have to be read."""
    return [r for r in rows if r.clean_lines >= OUTLIER_LINES and "agent-ledger" not in r.project.lower()]


def summarize_commits(rows: Sequence[CommitRow], outliers: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """`outliers`: the rows of `outlier_rows` as {sha, project, cleanChurnLines, day, message, author}."""
    if not rows:
        return {"totalCommits": 0}
    lines = sorted(r.clean_lines for r in rows)
    files = sorted(r.files for r in rows)
    counts: Dict[int, int] = {}
    for value in lines:
        counts[value] = counts.get(value, 0) + 1
    kept: Dict[str, Dict[str, Any]] = {}
    for item in outliers:
        message = str(item.get("message") or "").lower()
        if not any(text in message for text in _LEDGER_MESSAGES):
            kept.setdefault(item["sha"], item)
    return {
        "totalCommits": len(rows),
        "commitStats": {
            "mean": _round(sum(lines) / len(lines)),
            "median": _round(_quantile(lines, 0.5)),
            "mode": max(counts, key=lambda value: (counts[value], -value)),
            "samples": len(lines),
        },
        "commitBuckets": _buckets(lines),
        "monthBoxes": _month_boxes(rows),
        "commitOutliers": sorted(kept.values(), key=lambda item: -item["cleanChurnLines"]),
        "filesTouched": {
            "mean": _round(sum(files) / len(files)),
            "median": _round(_quantile(files, 0.5)),
            "p90": _round(_quantile(files, 0.9)),
            "max": files[-1],
        },
        "techVolume": _tech_volume(rows),
    }
