"""Environment parsing with explicit validation, so a bad value fails loudly at startup."""

import os


class ConfigValueError(ValueError):
    """Raised when an environment value is missing or invalid."""


def env_str(name: str, default: str | None = None) -> str:
    """
    Read a string variable.

    Parameters
    ----------
    name : str
        Variable name.
    default : str | None
        Value when unset; None makes the variable required.

    Returns
    -------
    value : str
        The value.
    """
    value = os.environ.get(name, default)
    if value is None:
        raise ConfigValueError(f"{name} is required")
    return value


def env_int(name: str, default: int, minimum: int, maximum: int) -> int:
    """
    Read a bounded decimal integer; hexadecimal, negative-out-of-range and words are rejected.

    Parameters
    ----------
    name : str
        Variable name.
    default : int
        Value when unset.
    minimum : int
        Inclusive lower bound.
    maximum : int
        Inclusive upper bound.

    Returns
    -------
    value : int
        Parsed value.
    """
    raw_value = os.environ.get(name)
    if raw_value is None:
        return default
    stripped = raw_value.strip()
    if not stripped.lstrip("-").isdigit():
        raise ConfigValueError(f"{name}={raw_value!r} is not a decimal integer")
    value = int(stripped)
    if not minimum <= value <= maximum:
        raise ConfigValueError(f"{name}={value} is outside [{minimum}, {maximum}]")
    return value


def env_float(name: str, default: float, minimum: float, maximum: float) -> float:
    """
    Read a bounded float.

    Parameters
    ----------
    name : str
        Variable name.
    default : float
        Value when unset.
    minimum : float
        Inclusive lower bound.
    maximum : float
        Inclusive upper bound.

    Returns
    -------
    value : float
        Parsed value.
    """
    raw_value = os.environ.get(name)
    if raw_value is None:
        return default
    try:
        value = float(raw_value)
    except ValueError as error:
        raise ConfigValueError(f"{name}={raw_value!r} is not a number") from error
    if not minimum <= value <= maximum:
        raise ConfigValueError(f"{name}={value} is outside [{minimum}, {maximum}]")
    return value
