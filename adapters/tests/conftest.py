"""Make `adapters` importable when running pytest from this directory."""

import sys
from pathlib import Path

# repo root = adapters/tests/.. /..
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
