"""Explicit local configuration loading before building or interpreting a request."""

from pathlib import Path

from dotenv import load_dotenv


DEFAULT_ENV_PATH = Path(__file__).resolve().parents[2] / ".env"


def load_local_environment(path: str | Path = DEFAULT_ENV_PATH) -> bool:
    """Load a local dotenv file while preserving process-provided configuration.

    Call once at a local entry point. Production/test containers can use their
    injected environment directly. The interpreter still reads its key and model
    exclusively from the process environment.
    """
    return load_dotenv(dotenv_path=path, override=False)
