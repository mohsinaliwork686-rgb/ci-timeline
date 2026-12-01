"""The run as an SVG timeline. Pure: an ``Analysis`` in, a string out, the same bytes every time.

One row per job, time across. A job's bar is split into its steps by thin gaps; the light wash
before it is the time it spent waiting to start once the jobs it needs were done. It is an
emphasis chart: the critical path in one accent colour, everything else grey. Failed and
cancelled jobs get a mark and a word, never colour alone. Every bar and step has a hover title.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from xml.sax.saxutils import escape

from ci_timeline.graph import Analysis, Node

THEMES = ("light", "dark", "auto")

# The reference palette from the dataviz method: categorical slot 1 as the accent, the
# chart-chrome greys for everything else, status red only for the failure mark.
LIGHT = {
    "surface": "#ffffff",
    "ink": "#191919",
    "ink2": "#666666",
    "grid": "#e7e7e7",
    "axis": "#c2c2c2",
    "accent": "#257de0",
    "muted": "#c2c2c2",
    "on_accent": "#ffffff",
    "critical": "#dc3c3d",
}
DARK = {
    "surface": "#191919",
    "ink": "#efefef",
    "ink2": "#9c9c9c",
    "grid": "#303030",
    "axis": "#474747",
    "accent": "#338ced",
    "muted": "#474747",
    "on_accent": "#ffffff",
    "critical": "#dc3c3d",
}

WIDTH = 960
PAD = 24
LABEL_MIN, LABEL_MAX = 120, 320
END_W = 140
ROW_H = 26
BAR_H = 14
TOP = 104
AXIS_BAND = 40
FONT = 'system-ui, -apple-system, "Segoe UI", Helvetica, Arial, sans-serif'
CHAR_W = 0.6  # average glyph width as a share of the font size, kept on the generous side

STATUS_MARK = {
    "failure": ("✕", "failed"),
    "timed_out": ("✕", "timed out"),
    "cancelled": ("–", "cancelled"),
    "skipped": ("", "skipped"),
    "running": ("", "running"),
    "queued": ("", "queued"),
    "waiting": ("", "waiting"),
    "pending": ("", "pending"),
    "carried over": ("", "from an earlier attempt"),
}


def format_duration(seconds: float) -> str:
    """``45s``, ``2m 05s``, ``1h 02m 03s``. Whole seconds, as the API gives them."""
    total = max(round(seconds), 0)
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return f"{hours}h {minutes:02d}m {secs:02d}s"
    if minutes:
        return f"{minutes}m {secs:02d}s"
    return f"{secs}s"


def percent(part: float, whole: float) -> str:
    """A share as a whole percentage that never rounds up to 100% or down to 0% falsely."""
    if whole <= 0:
        return "-"
    value = round(part / whole * 100)
    if value == 100 and part < whole:
        value = 99
    if value == 0 and part > 0:
        return "<1%"
    return f"{value}%"


def count(n: int, noun: str) -> str:
    """``1 job``, ``8 jobs``."""
    return f"{n} {noun}" if n == 1 else f"{n} {noun}s"


def _tick_label(seconds: float) -> str:
    total = round(seconds)
    if total == 0:
        return "0"
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    parts = []
    if hours:
        parts.append(f"{hours}h")
    if minutes:
        parts.append(f"{minutes}m")
    if secs:
        parts.append(f"{secs}s")
    return " ".join(parts)


def tick_step(span: float, max_ticks: int = 8) -> float:
    for step in (1, 2, 5, 10, 15, 20, 30, 60, 120, 300, 600, 900, 1200, 1800, 3600, 7200):
        if span / step <= max_ticks:
            return float(step)
    return float(3600 * max(1, round(span / 3600 / max_ticks)))


def text_width(text: str, size: float) -> float:
    return len(text) * size * CHAR_W


def fits(text: str, width: float, size: float, padding: float = 6.0) -> bool:
    """Whether a label fits inside a bar with comfortable padding on both sides."""
    return text_width(text, size) + 2 * padding <= width


def truncate(text: str, width: float, size: float) -> str:
    if text_width(text, size) <= width:
        return text
    keep = max(int(width / (size * CHAR_W)) - 1, 1)
    return text[:keep].rstrip() + "…"


def _n(value: float) -> str:
    """Coordinates rounded to a tenth, without trailing zeros, so output is stable."""
    text = f"{value:.1f}"
    return text[:-2] if text.endswith(".0") else text


def _style(theme: str) -> str:
    def rules(colors: dict[str, str]) -> str:
        return (
            f".bg{{fill:{colors['surface']}}}"
            f".t1{{fill:{colors['ink']}}}"
            f".t2{{fill:{colors['ink2']}}}"
            f".grid{{stroke:{colors['grid']}}}"
            f".axis{{stroke:{colors['axis']}}}"
            f".crit{{fill:{colors['accent']}}}"
            f".other{{fill:{colors['muted']}}}"
            f".wait-crit{{stroke:{colors['accent']}}}"
            f".wait-other{{stroke:{colors['ink2']}}}"
            f".halo{{stroke:{colors['surface']}}}"
            f".gap{{fill:{colors['surface']}}}"
            f".link{{stroke:{colors['ink2']}}}"
            f".inside{{fill:{colors['on_accent']}}}"
            f".bad{{fill:{colors['critical']}}}"
        )

    base = (
        f"text{{font-family:{FONT};font-size:12px}}"
        ".num{font-variant-numeric:tabular-nums}"
        ".title{font-size:16px;font-weight:600}"
        ".sub{font-size:13px}.small{font-size:11px}.strong{font-weight:600}"
        ".hit{fill:transparent}"
        ".grid,.axis,.link{stroke-width:1;fill:none}"
        ".wait-crit,.wait-other{stroke-width:2;stroke-linecap:round;fill:none}"
        ".halo{stroke-width:4px;stroke-linejoin:round;paint-order:stroke}"
    )
    if theme == "dark":
        return base + rules(DARK)
    if theme == "light":
        return base + rules(LIGHT)
    return base + rules(LIGHT) + "@media (prefers-color-scheme: dark){" + rules(DARK) + "}"


@dataclass(frozen=True)
class _Scale:
    x0: float
    x1: float
    span: float

    def x(self, seconds: float) -> float:
        return self.x0 + (self.x1 - self.x0) * (seconds / self.span if self.span else 0.0)


def _gate(node: Node, analysis: Analysis) -> float:
    ends = [analysis.node(p).end for p in node.preds]
    known = [0.0 if analysis.node(p).carried else e for p, e in zip(node.preds, ends, strict=True)]
    return max((e for e in known if e is not None), default=0.0)


def _title(analysis: Analysis) -> str:
    run = analysis.run
    attempt = f", attempt {run.run_attempt}" if run.run_attempt > 1 else ""
    return f"{run.slug} · {run.name} #{run.run_number}{attempt}"


def _subtitle(analysis: Analysis) -> str:
    jobs = len([n for n in analysis.nodes if not n.carried])
    if not analysis.path:
        return f"{count(jobs, 'job')}, none finished"
    so_far = " so far" if analysis.in_progress else ""
    share = percent(analysis.path_run, analysis.wall)
    return (
        f"{format_duration(analysis.wall)}{so_far} across {count(jobs, 'job')} · critical path "
        f"{format_duration(analysis.path_run)} running ({share}) + "
        f"{format_duration(analysis.path_wait)} waiting"
    )


def _job_tooltip(node: Node, analysis: Analysis) -> str:
    parts = [node.name, node.state]
    if node.start is not None and node.end is not None and not node.carried:
        wait = max(node.start - _gate(node, analysis), 0.0)
        parts.append(f"waited {format_duration(wait)}, ran {format_duration(node.run_time)}")
        if analysis.on_path(node.id):
            parts.append("on the critical path")
        elif node.id in analysis.slack:
            parts.append(f"{format_duration(analysis.slack[node.id])} of slack")
    return " · ".join(parts)


def _steps(node: Node, analysis: Analysis) -> Iterator[tuple[str, float, float]]:
    if node.start is None or node.end is None:
        return
    for step in node.job.steps:
        if step.started_at is None:
            continue
        start = (step.started_at - analysis.origin).total_seconds()
        end_at = step.completed_at
        end = (end_at - analysis.origin).total_seconds() if end_at is not None else node.end
        start, end = max(start, node.start), min(max(end, start), node.end)
        if end > start:
            yield step.name, start, end


def render_svg(analysis: Analysis, theme: str = "auto") -> str:
    if theme not in THEMES:
        raise ValueError(f"theme must be one of {', '.join(THEMES)}")
    nodes = [n for n in analysis.nodes if not n.carried]
    rows = max(len(nodes), 1)
    height = TOP + rows * ROW_H + AXIS_BAND
    widest = max((text_width(n.name, 12) for n in nodes), default=0.0)
    label_w = min(max(widest + 24, LABEL_MIN), LABEL_MAX)
    scale = _Scale(PAD + label_w, WIDTH - PAD - END_W, max(analysis.wall, 1.0))
    title = _title(analysis)
    subtitle = _subtitle(analysis)
    out: list[str] = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{WIDTH}" height="{height}" '
        f'viewBox="0 0 {WIDTH} {height}" role="img" aria-labelledby="t d">',
        f'<title id="t">{escape(title)}</title>',
        f'<desc id="d">{escape(_describe(analysis))}</desc>',
        f"<style>{_style(theme)}</style>",
        f'<rect class="bg" x="0" y="0" width="{WIDTH}" height="{height}"/>',
        f'<text class="t1 title" x="{PAD}" y="34">'
        f"{escape(truncate(title, WIDTH - 2 * PAD, 16))}</text>",
        f'<text class="t2 sub" x="{PAD}" y="56">{escape(subtitle)}</text>',
    ]
    out.extend(_legend())
    plot_top = TOP - 6
    plot_bottom = TOP + rows * ROW_H
    step = tick_step(scale.span)
    tick = 0.0
    while tick <= scale.span + 1e-9:
        x = _n(scale.x(tick))
        out.append(f'<line class="grid" x1="{x}" y1="{plot_top}" x2="{x}" y2="{_n(plot_bottom)}"/>')
        out.append(
            f'<text class="t2 small num" x="{x}" y="{_n(plot_bottom + 18)}" '
            f'text-anchor="middle">{_tick_label(tick)}</text>'
        )
        tick += step
    out.append(
        f'<line class="axis" x1="{_n(scale.x0)}" y1="{_n(plot_bottom)}" '
        f'x2="{_n(scale.x1)}" y2="{_n(plot_bottom)}"/>'
    )
    if not nodes:
        out.append(
            f'<text class="t2" x="{_n(scale.x0)}" y="{TOP + 17}">No jobs in this run.</text>'
        )

    row_of = {node.id: index for index, node in enumerate(nodes)}
    out.extend(_links(analysis, row_of, scale))
    for index, node in enumerate(nodes):
        out.extend(_row(node, index, analysis, scale))
    out.append("</svg>")
    return "\n".join(out) + "\n"


def _legend() -> list[str]:
    items = [("crit", "Critical path"), ("other", "Other jobs"), ("wait-other", "Waiting to start")]
    x = float(PAD)
    out = []
    for css, label in items:
        if css.startswith("wait"):
            out.append(f'<path class="{css}" d="M{_n(x + 1)} 76H{_n(x + 11)}"/>')
        else:
            out.append(f'<rect class="{css}" x="{_n(x)}" y="70" width="12" height="12" rx="3"/>')
        out.append(f'<text class="t2" x="{_n(x + 18)}" y="80">{escape(label)}</text>')
        x += 18 + text_width(label, 12) + 22
    return out


def _links(analysis: Analysis, row_of: dict[int, int], scale: _Scale) -> list[str]:
    """Thin elbows from each critical job's end down to the next one on the path."""
    out = []
    for before, after in zip(analysis.path, analysis.path[1:], strict=False):
        if before.job_id not in row_of or after.job_id not in row_of:
            continue
        node = analysis.node(before.job_id)
        if node.end is None:
            continue
        x = _n(scale.x(node.end))
        y1 = TOP + row_of[before.job_id] * ROW_H + (ROW_H + BAR_H) / 2
        y2 = TOP + row_of[after.job_id] * ROW_H + ROW_H / 2
        if y2 < y1:
            y1 -= BAR_H
            y2 += BAR_H / 2
        else:
            y2 -= BAR_H / 2
        out.append(f'<path class="link" d="M{x} {_n(y1)}V{_n(y2)}"/>')
    return out


def _row(node: Node, index: int, analysis: Analysis, scale: _Scale) -> list[str]:
    critical = analysis.on_path(node.id)
    y = TOP + index * ROW_H
    bar_y = y + (ROW_H - BAR_H) / 2
    text_y = y + ROW_H / 2 + 4
    ink = "t1" if critical else "t2"
    out = [f"<g><title>{escape(_job_tooltip(node, analysis))}</title>"]
    label = truncate(node.name, scale.x0 - PAD - 16, 12)
    weight = " strong" if critical else ""
    out.append(f'<text class="{ink}{weight}" x="{PAD}" y="{_n(text_y)}">{escape(label)}</text>')

    if node.start is None or node.end is None:
        word = STATUS_MARK.get(node.state, ("", node.state))[1]
        out.append(
            f'<text class="t2 small" x="{_n(scale.x0)}" y="{_n(text_y)}">{escape(word)}</text>'
        )
        out.append("</g>")
        return out

    gate = _gate(node, analysis)
    css = "crit" if critical else "other"
    if node.start > gate:
        x0, x1 = scale.x(gate), scale.x(node.start)
        if x1 - x0 >= 3:
            mid = _n(bar_y + BAR_H / 2)
            out.append(f'<path class="wait-{css}" d="M{_n(x0 + 1)} {mid}H{_n(x1 - 1)}"/>')
    x0, x1 = scale.x(node.start), scale.x(node.end)
    width = max(x1 - x0, 2.0) if node.run_time > 0 else 0.0
    if width > 0:
        radius = min(3.0, width / 2)
        out.append(
            f'<rect class="{css}" x="{_n(x0)}" y="{_n(bar_y)}" width="{_n(width)}" '
            f'height="{BAR_H}" rx="{_n(radius)}"/>'
        )
        out.extend(_step_marks(node, analysis, scale, bar_y, critical))
    else:
        out.append(
            f'<rect class="{css}" x="{_n(x0 - 1)}" y="{_n(bar_y + 3)}" width="2" '
            f'height="{BAR_H - 6}"/>'
        )

    end_x = x0 + max(width, 2.0) + 6
    end_label = format_duration(node.run_time) if node.state != "skipped" else ""
    if end_label and node.running:
        end_label += " so far"
    icon, word = STATUS_MARK.get(node.state, ("", ""))
    if node.state == "running":
        word = ""
    pieces = []
    plain = []
    if end_label:
        pieces.append(f'<tspan class="{ink} num">{escape(end_label)}</tspan>')
        plain.append(end_label)
    if icon:
        # Red only means failure; a cancelled job's mark stays neutral.
        mark = "bad" if node.state in ("failure", "timed_out") else "t2"
        pieces.append(f'<tspan class="{mark}" dx="{6 if pieces else 0}">{escape(icon)}</tspan>')
        plain.append(icon)
    if word:
        pieces.append(f'<tspan class="t2" dx="{4 if pieces else 0}">{escape(word)}</tspan>')
        plain.append(word)
    if pieces:
        # A plate in the surface colour, so a path line passing behind never cuts the text.
        plate_w = text_width(" ".join(plain), 11) + 8
        out.append(
            f'<rect class="bg" x="{_n(end_x - 3)}" y="{_n(text_y - 11)}" '
            f'width="{_n(plate_w)}" height="15"/>'
        )
        out.append(
            f'<text class="small halo" x="{_n(end_x)}" y="{_n(text_y)}">{"".join(pieces)}</text>'
        )
    out.append("</g>")
    return out


def _step_marks(
    node: Node, analysis: Analysis, scale: _Scale, bar_y: float, critical: bool
) -> list[str]:
    """2px surface gaps between steps wide enough to tell apart, hover areas, one label."""
    steps = list(_steps(node, analysis))
    out: list[str] = []
    last_gap = scale.x(node.start or 0.0)
    for position, (_name, start, _end) in enumerate(steps):
        x = scale.x(start)
        if position and x - last_gap >= 6 and scale.x(node.end or 0.0) - x >= 6:
            out.append(
                f'<rect class="gap" x="{_n(x - 1)}" y="{_n(bar_y)}" width="2" height="{BAR_H}"/>'
            )
            last_gap = x
    for name, start, end in steps:
        x0, x1 = scale.x(start), scale.x(end)
        if x1 - x0 < 1:
            continue
        out.append(
            f'<rect class="hit" x="{_n(x0)}" y="{_n(bar_y - 4)}" width="{_n(x1 - x0)}" '
            f'height="{BAR_H + 8}"><title>{escape(name)} · {format_duration(end - start)}'
            "</title></rect>"
        )
    if critical and steps:
        name, start, end = max(steps, key=lambda s: (s[2] - s[1], s[0]))
        x0, x1 = scale.x(start), scale.x(end)
        if fits(name, x1 - x0, 11):
            out.append(
                f'<text class="inside small" x="{_n(x0 + 6)}" y="{_n(bar_y + BAR_H - 3.5)}">'
                f"{escape(name)}</text>"
            )
    return out


def _describe(analysis: Analysis) -> str:
    lines = [_subtitle(analysis) + "."]
    if analysis.path:
        chain = ", then ".join(
            f"{step.name} ({format_duration(step.run)})" for step in analysis.path
        )
        lines.append(f"Critical path: {chain}.")
    best = analysis.best
    if best is not None:
        lines.append(f"Speeding up {best.label} would save up to {format_duration(best.saves)}.")
    return " ".join(lines)
