"""Test config: put the flat-import module dir on sys.path (repo style)."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
