"""Turn a Summary into Markdown. Code does this, never the model."""

from pdfsum.summarise.schema import KeyFigure, Summary


def _figure(figure: KeyFigure) -> str:
    """``Label: value (p. N)``; ``value (p. N)`` if the label is empty or repeats the value."""
    value = figure.value.strip()
    label = figure.label.strip()
    text = value if not label or label.casefold() == value.casefold() else f"{label}: {value}"
    return f"{text} (p. {figure.page})"


def render_markdown(summary: Summary) -> str:
    lines = [f"**{summary.headline}**"]
    lines.extend(f"- {point}" for point in summary.key_points)
    if summary.key_figures:
        figures = " · ".join(_figure(f) for f in summary.key_figures)
        lines.append(f"**Key figures:** {figures}")
    for section in summary.sections:
        lines.append("")
        lines.append(f"### {section.title}")
        lines.extend(f"- {point}" for point in section.points)
    return "\n".join(lines)
