from pdfsum.summarise.render import render_markdown
from pdfsum.summarise.schema import KeyFigure, Section, Summary


def test_render_short_summary() -> None:
    summary = Summary(
        headline="XYZ raises $25m via placement at $0.42",
        announcement_type="capital_raising",
        key_points=[
            "Placement to institutional investors, 12% discount to last close",
            "Funds for Stage 2 drilling at Mt Example and working capital",
        ],
        key_figures=[
            KeyFigure(label="raised", value="$25.0m", page=1),
            KeyFigure(label="", value="$0.42/share", page=1),
            KeyFigure(label="new shares", value="59.5m", page=2),
        ],
        sections=[],
        is_scanned_or_unreadable=False,
    )
    assert render_markdown(summary) == (
        "**XYZ raises $25m via placement at $0.42**\n"
        "- Placement to institutional investors, 12% discount to last close\n"
        "- Funds for Stage 2 drilling at Mt Example and working capital\n"
        "**Key figures:** raised: $25.0m (p. 1) · $0.42/share (p. 1) · new shares: 59.5m (p. 2)"
    )


def test_render_long_summary_has_section_headings() -> None:
    summary = Summary(
        headline="ABC annual result",
        announcement_type="results",
        key_points=["Profit up"],
        key_figures=[],
        sections=[
            Section(title="Financial results", points=["p1", "p2"]),
            Section(title="Outlook and guidance", points=["p3", "p4"]),
        ],
        is_scanned_or_unreadable=False,
    )
    md = render_markdown(summary)
    assert md == (
        "**ABC annual result**\n"
        "- Profit up\n"
        "\n"
        "### Financial results\n"
        "- p1\n"
        "- p2\n"
        "\n"
        "### Outlook and guidance\n"
        "- p3\n"
        "- p4"
    )


def test_render_figure_whose_label_repeats_the_value_shows_value_once() -> None:
    summary = Summary(
        headline="h",
        announcement_type="other",
        key_points=["p"],
        key_figures=[
            KeyFigure(label=" $5M ", value="$5m", page=3),
            KeyFigure(label="   ", value="12%", page=4),
        ],
        sections=[],
        is_scanned_or_unreadable=False,
    )
    assert render_markdown(summary).endswith("**Key figures:** $5m (p. 3) · 12% (p. 4)")
