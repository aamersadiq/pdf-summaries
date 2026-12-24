"""Load versioned prompt files (prompts/<name>_<version>.md)."""

from pathlib import Path


def load_prompt(name: str, version: str, prompts_dir: Path = Path("prompts")) -> str:
    """Return the text of ``<prompts_dir>/<name>_<version>.md``.

    Raises FileNotFoundError if the file does not exist.
    """
    return (prompts_dir / f"{name}_{version}.md").read_text(encoding="utf-8")
