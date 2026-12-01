"""ci-timeline on the real CI history of public repositories: every completed run, read-only.

    GH_TOKEN=... python eval/measure.py [--owner NAME] [repo ...]

For each run it records the critical path, its share of the wall time, the job whose speed-up
would save the most, and what the obvious guess (the job with the longest running time) would
really save. Results go to eval/results/: runs.json (one row per run), summary.json, and an SVG
timeline for each run named in HIGHLIGHTS. API responses are cached in .cache/ (git-ignored),
so a second run makes almost no requests.
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
from pathlib import Path
from typing import Any

from ci_timeline.cache import Cache
from ci_timeline.cli import analyse_collected, collect
from ci_timeline.fetch import GitHub, GitHubError
from ci_timeline.graph import Analysis
from ci_timeline.render import format_duration, render_svg

ROOT = Path(__file__).resolve().parent.parent
RESULTS = ROOT / "eval" / "results"
IMAGES = ROOT / "docs" / "images"
CACHE = ROOT / ".cache" / "ci-timeline"

OWNER = "mohsinaliwork686-rgb"
# Only runs created before this count, so the numbers in eval/README.md can be reproduced
# after more pushes. The measurement was taken on 29 November 2026.
CUTOFF = "2026-11-29T10:00:00Z"
# A minute on 29 November when a README change was pushed to eleven of these repositories,
# so a dozen runs asked for runners at once.
BURST = ("2026-11-29T09:53:00Z", "2026-11-29T09:54:00Z")
REPOS = [
    "hookline",
    "rotadesk",
    "grounded",
    "redflag",
    "llm-router",
    "semcache",
    "helmdrift",
    "promptlint",
    "ragsweep",
    "evalboard",
    "contextlab",
    "mohsinaliwork686-rgb.github.io",
]
# Runs drawn as timelines: (repo, run id, attempt or None for the latest).
HIGHLIGHTS = [
    ("evalboard", 42821183414, None),
    ("contextlab", 46249628481, None),
    ("rotadesk", 44290503388, None),
    ("grounded", 45959613895, None),
    ("mohsinaliwork686-rgb.github.io", 44144200898, 1),
]
# The README's picture, in light and dark.
HERO = ("evalboard", 42821183414)


def row(analysis: Analysis) -> dict[str, Any]:
    run = analysis.run
    finished = [n for n in analysis.nodes if not n.carried and n.end is not None]
    longest = max(finished, key=lambda n: (n.run_time, n.name)) if finished else None
    single = {s.job_ids[0]: s for s in analysis.savings if len(s.job_ids) == 1}
    best = analysis.best
    longest_saves = 0.0
    if longest is not None and longest.id in single:
        longest_saves = single[longest.id].saves
    has_needs = any(n.preds for n in analysis.nodes)
    # The most jobs running at once: 1 means a straight chain, where the answer is obvious.
    events = sorted(
        [(n.start, 1) for n in finished if n.run_time > 0]
        + [(n.end, -1) for n in finished if n.run_time > 0],
        key=lambda e: (e[0], e[1]),
    )
    running = most = 0
    for _, step in events:
        running += step
        most = max(most, running)
    return {
        "repo": run.repo,
        "run_id": run.id,
        "number": run.run_number,
        "attempt": run.run_attempt,
        "outcome": run.outcome,
        "created_at": run.created_at.isoformat().replace("+00:00", "Z") if run.created_at else None,
        "url": run.html_url,
        "jobs": len(finished),
        "has_needs": has_needs,
        "max_parallel": most,
        "dependencies": analysis.dag,
        "wall": analysis.wall,
        "path": [step.name for step in analysis.path],
        "path_running": analysis.path_run,
        "path_waiting": analysis.path_wait,
        "share": round(analysis.share, 4),
        "tie_at_end": bool(analysis.path and analysis.path[-1].tied_with),
        "best": None
        if best is None
        else {"label": best.label, "saves": best.saves, "then": best.then, "run": best.run},
        "longest_job": None
        if longest is None
        else {
            "name": longest.name,
            "running": longest.run_time,
            "on_path": analysis.on_path(longest.id),
            "saves_if_instant": longest_saves,
        },
        "warnings": list(analysis.warnings),
    }


def guesses(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """What the obvious guess, the job with the longest running time, would really save."""
    if not rows:
        return {"runs": 0}
    longest = [r["longest_job"] for r in rows]
    share = [g["saves_if_instant"] / g["running"] for g in longest if g["running"] > 0]
    groups = [r for r in rows if r["best"] and "(all " in r["best"]["label"]]
    return {
        "runs": len(rows),
        "longest_job_on_path": sum(1 for g in longest if g["on_path"]),
        "longest_job_saves_nothing": sum(1 for g in longest if g["saves_if_instant"] == 0),
        "longest_job_saves_under_half": sum(
            1 for g in longest if g["saves_if_instant"] < 0.5 * g["running"]
        ),
        "median_longest_job_saving_share": round(statistics.median(share), 4),
        "longest_job_is_best": sum(
            1 for r in rows if r["best"] and r["best"]["label"] == r["longest_job"]["name"]
        ),
        "best_is_a_whole_matrix_job": len(groups),
        "median_saving_whole_matrix_job": statistics.median(r["best"]["saves"] for r in groups)
        if groups
        else None,
        "median_saving_longest_leg_in_those_runs": statistics.median(
            r["longest_job"]["saves_if_instant"] for r in groups
        )
        if groups
        else None,
    }


def summarise(rows: list[dict[str, Any]]) -> dict[str, Any]:
    done = [r for r in rows if r["longest_job"] is not None and r["wall"] > 0]
    by_repo: dict[str, int] = {}
    for r in rows:
        by_repo[r["repo"]] = by_repo.get(r["repo"], 0) + 1
    waiting = [r for r in done if r["path_waiting"] > r["path_running"]]
    burst = [
        r for r in done if r["attempt"] == 1 and BURST[0] <= (r["created_at"] or "") < BURST[1]
    ]
    calm = [r for r in done if r not in burst]
    return {
        "runs": len(rows),
        "repos": len(by_repo),
        "runs_per_repo": by_repo,
        "runs_with_needs": sum(1 for r in rows if r["has_needs"]),
        "runs_with_warnings": sum(1 for r in rows if r["warnings"]),
        "median_wall_seconds": statistics.median(r["wall"] for r in done),
        "longest_wall_seconds": max(r["wall"] for r in done),
        "median_share": round(statistics.median(r["share"] for r in done), 4),
        "ties_at_end": sum(1 for r in done if r["tie_at_end"]),
        "mostly_waiting": [f"{r['repo']} #{r['number']}" for r in waiting],
        "burst": {
            "window": list(BURST),
            "runs": [f"{r['repo']} #{r['number']}" for r in burst],
            "mostly_waiting": sum(1 for r in burst if r["path_waiting"] > r["path_running"]),
            "median_path_waiting": statistics.median(r["path_waiting"] for r in burst)
            if burst
            else None,
            "median_path_waiting_other_runs": statistics.median(r["path_waiting"] for r in calm),
            "longest_path_waiting": max((r["path_waiting"] for r in burst), default=None),
        },
        "straight_chains": guesses([r for r in done if r["max_parallel"] <= 1]),
        "parallel_runs": guesses([r for r in done if r["max_parallel"] > 1]),
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--owner", default=OWNER)
    parser.add_argument("--cache-dir", type=Path, default=CACHE)
    parser.add_argument("repos", nargs="*", default=REPOS)
    args = parser.parse_args()
    token = os.environ.get("GH_TOKEN")
    if not token:
        sys.exit("set GH_TOKEN (read-only use: runs, jobs and workflow files)")
    RESULTS.mkdir(parents=True, exist_ok=True)
    IMAGES.mkdir(parents=True, exist_ok=True)
    rows: list[dict[str, Any]] = []
    errors: list[str] = []
    with GitHub(token, cache=Cache(args.cache_dir), log=print) as github:
        for repo in args.repos:
            found = github.runs(args.owner, repo, status="completed", limit=1000)
            runs = [item for item in found if str(item.get("created_at", "")) < CUTOFF]
            print(f"{repo}: {len(runs)} completed runs before {CUTOFF}")
            for item in runs:
                try:
                    collected = collect(github, args.owner, repo, int(item["id"]))
                    rows.append(row(analyse_collected(collected)))
                except GitHubError as exc:
                    errors.append(f"{repo} {item['id']}: {exc}")
        for repo, run_id, attempt in HIGHLIGHTS:
            analysis = analyse_collected(collect(github, args.owner, repo, run_id, attempt))
            suffix = f"-attempt{attempt}" if attempt else ""
            name = f"{repo}-{analysis.run.run_number}{suffix}.svg"
            (RESULTS / name).write_text(render_svg(analysis, "auto"), encoding="utf-8")
            if (repo, run_id) == HERO:
                for theme in ("light", "dark"):
                    path = IMAGES / f"timeline-{theme}.svg"
                    path.write_text(render_svg(analysis, theme), encoding="utf-8")
        print(f"{github.requests} requests; {github.remaining} left this hour")
    rows.sort(key=lambda r: (r["repo"], r["number"], r["attempt"]))
    summary = summarise(rows)
    summary["errors"] = errors
    (RESULTS / "runs.json").write_text(json.dumps(rows, indent=1) + "\n", encoding="utf-8")
    (RESULTS / "summary.json").write_text(json.dumps(summary, indent=1) + "\n", encoding="utf-8")
    print(json.dumps(summary, indent=1))
    print()
    print("| Run | Wall | Critical path | Share | Worth speeding up | Longest job saves |")
    print("|---|--:|---|--:|---|--:|")
    for r in rows:
        guess = r["longest_job"]
        best = r["best"]
        best_text = f"{best['label']}: {format_duration(best['saves'])}" if best else "-"
        print(
            f"| {r['repo']} #{r['number']} | {format_duration(r['wall'])} | "
            f"{' → '.join(r['path'])} | {r['share']:.0%} | {best_text} | "
            f"{guess['name']}: {format_duration(guess['saves_if_instant'])} of "
            f"{format_duration(guess['running'])} |"
        )


if __name__ == "__main__":
    main()
