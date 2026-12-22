from importlib.metadata import version as package_version
from pathlib import Path
from typing import Annotated

import typer

from pdfsum.init_env import init_env as write_env

app = typer.Typer(help="Summarise ASX announcement PDFs.", no_args_is_help=True)


@app.callback()
def main() -> None:
    """Summarise ASX announcement PDFs."""


@app.command()
def version() -> None:
    """Print the version."""
    typer.echo(package_version("pdfsum"))


@app.command("init-env")
def init_env(
    path: Annotated[
        Path, typer.Option(help="The file to write. `.env.example` sits beside it.")
    ] = Path(".env"),
) -> None:
    """Write .env from .env.example with random secrets. Safe to run again."""
    example = path.with_name(".env.example")
    if not example.exists():
        typer.echo(f"Cannot find {example}.", err=True)
        raise typer.Exit(1)
    result = write_env(path, example)
    values = result.values
    typer.echo(f"Wrote {path}.")
    typer.echo(f"Langfuse: http://localhost:{values.get('LANGFUSE_WEB_PORT', '3000')}")
    typer.echo(f"Admin email: {values.get('LANGFUSE_INIT_USER_EMAIL', '')}")
    if "LANGFUSE_INIT_USER_PASSWORD" in result.generated:
        typer.echo(f"Admin password: {values['LANGFUSE_INIT_USER_PASSWORD']} (shown once)")
    else:
        typer.echo("Admin password: unchanged, see LANGFUSE_INIT_USER_PASSWORD in .env")
