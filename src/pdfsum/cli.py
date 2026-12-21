from importlib.metadata import version as package_version

import typer

app = typer.Typer(help="Summarise ASX announcement PDFs.", no_args_is_help=True)


@app.callback()
def main() -> None:
    """Summarise ASX announcement PDFs."""


@app.command()
def version() -> None:
    """Print the version."""
    typer.echo(package_version("pdfsum"))
