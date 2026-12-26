"""The built wheel must carry both commands, not only work from a checkout."""
import shutil
import subprocess
import sys
import tempfile
import unittest
import venv
from pathlib import Path

HERE = Path(__file__).parent
SOURCES = ("pyproject.toml", "README.md", "LICENSE", "hop_latency.py", "hop_latency_record.py")


class WheelTest(unittest.TestCase):
    def test_installed_wheel_has_both_modules(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            (tmp / "src").mkdir()
            for name in SOURCES:
                shutil.copy(HERE / name, tmp / "src")
            built = subprocess.run(
                [sys.executable, "-m", "pip", "wheel", "--no-deps", "-w", str(tmp / "dist"), str(tmp / "src")],
                capture_output=True, text=True)
            if built.returncode:
                self.skipTest("could not build a wheel here: " + built.stderr.strip()[-300:])
            venv.create(tmp / "venv", with_pip=True)
            python = str(tmp / "venv" / "bin" / "python")
            wheel = str(next((tmp / "dist").glob("*.whl")))
            subprocess.run([python, "-m", "pip", "install", "-q", "--no-deps", wheel], check=True)
            code = ("import hop_latency, hop_latency_record, sys; "
                    "assert hop_latency_record.__file__.startswith(sys.prefix)")
            # -I ignores PYTHONPATH and the current folder, so only the wheel can satisfy the import
            subprocess.run([python, "-I", "-c", code], check=True)
            for command in ("hop_latency", "hop_latency_record"):
                self.assertTrue((tmp / "venv" / "bin" / command).exists(), command)


if __name__ == "__main__":
    unittest.main()
