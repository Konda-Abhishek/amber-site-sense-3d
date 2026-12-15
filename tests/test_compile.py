"""Every module must at least compile (a syntax error once hid behind the offline fallback)."""
import compileall
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_all_modules_compile():
    for d in ("app", "scripts"):
        assert compileall.compile_dir(ROOT / d, quiet=1, force=True), f"syntax error under {d}/"
