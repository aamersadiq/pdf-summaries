"""Turn a Summary into Markdown. Code does this, never the model."""

from pdfsum.summarise.schema import Summary


def render_markdown(summary: Summary) -> str:
    lines = [f"**{summary.headline}**"]
    lines.extend(f"- {point}" for point in summary.key_points)
    if summary.key_figures:
        figures = " · ".join(f"{f.value} {f.label}".strip() for f in summary.key_figures)
        lines.append(f"**Key figures:** {figures}")
    for section in summary.sections:
        lines.append("")
        lines.append(f"### {section.title}")
        lines.extend(f"- {point}" for point in section.points)
    return "\n".join(lines)
