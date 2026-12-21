from sqlalchemy import Engine, create_engine


def to_psycopg_url(url: str) -> str:
    """Use the psycopg 3 driver for a plain postgresql:// URL. Others are left alone."""
    prefix = "postgresql://"
    if url.startswith(prefix):
        return "postgresql+psycopg://" + url[len(prefix) :]
    return url


def make_engine(url: str) -> Engine:
    return create_engine(to_psycopg_url(url), pool_pre_ping=True)
