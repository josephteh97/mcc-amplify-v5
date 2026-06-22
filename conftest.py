"""Root conftest — put the repo root on sys.path so `import backend.…` works
under pytest's default (prepend) import mode regardless of where tests live."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
