"""Who makes a decision that is kept with a name."""

import getpass


def person_deciding(by: str | None) -> str | None:
    """The given name, else the OS user. None if that has no name, as in a container that runs
    under a user id the image does not know."""
    try:
        return by or getpass.getuser()
    except (KeyError, OSError, ImportError):  # Python 3.12 raises a KeyError, 3.13 an OSError
        return None
