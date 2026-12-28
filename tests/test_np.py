"""Loading numpy must not set memory aside for math threads, nor change the environment of the programs we open."""
import os
import pathlib
import re
import subprocess
import sys

ROOT = pathlib.Path(__file__).parents[1]


def test_numpy_loads_with_one_math_thread_and_leaves_the_environment_alone():
    code = ("import os, builtins; seen = []; real = builtins.__import__\n"
            "def spy(n, *a, **k):\n"
            "    if n == 'numpy' and not seen: seen.append(os.environ.get('OPENBLAS_NUM_THREADS'))\n"
            "    return real(n, *a, **k)\n"
            "builtins.__import__ = spy\n"
            "from winhands._np import np\n"
            "print(seen[0], os.environ.get('OPENBLAS_NUM_THREADS'), np.arange(3).sum())")
    for old in (None, "4"):
        env = {k: v for k, v in os.environ.items() if k != "OPENBLAS_NUM_THREADS"} | {"PYTHONPATH": str(ROOT)}
        if old:
            env["OPENBLAS_NUM_THREADS"] = old
        out = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True, timeout=60)
        assert out.stdout.split() == ["1", str(old), "3"], out.stderr


def test_every_module_takes_numpy_from_there():
    direct = [p.name for p in (ROOT / "winhands").rglob("*.py")
              if p.name != "_np.py" and "exo" not in p.parts and re.search(r"^\s*(import|from) numpy\b", p.read_text("utf-8"), re.M)]
    assert direct == []
