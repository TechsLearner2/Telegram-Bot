"""Make `tradebot` importable regardless of where pytest is invoked from."""
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
