"""Text for people: one line of a readable length."""


def shorten(text: str, limit: int) -> str:
    """One line of a readable length."""
    line = " ".join(text.split())
    return line if len(line) <= limit else line[: limit - 3] + "..."
