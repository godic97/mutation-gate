"""Standard-library features newer than Python 3.8, the oldest version mutation-gate runs on.

Hooks run with whatever `python3` comes first on PATH, which on macOS is often 3.9.
"""

try:
    import tomllib  # Python 3.11+
except ImportError:  # tomli is the parser tomllib was made from; vendored, MIT
    from ._vendor import tomli as tomllib

__all__ = ["tomllib", "is_relative_to"]


def is_relative_to(path, root):
    """Path.is_relative_to (Python 3.9+)."""
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True
