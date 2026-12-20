import sys

print(sys.version)
try:
    import pytest

    print("pytest", pytest.__version__)
except ImportError as exc:
    print("no pytest:", exc)
