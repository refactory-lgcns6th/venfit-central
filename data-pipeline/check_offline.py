"""Run the public, offline test profile from a clean extraction."""

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

root = Path(__file__).resolve().parent
env = {
    k: v
    for k, v in os.environ.items()
    if k not in {"PYTHONPATH", "VENFIT_ARCHIVE_TESTS", "PGPASSWORD", "DATABASE_URL"}
    and not k.startswith(("OPENAI_", "AWS_", "ANTHROPIC_"))
}
env.update(PYTHONNOUSERSITE="1", PYTHONDONTWRITEBYTECODE="1", PYTHONUTF8="1")


def run(*args, cwd=root):
    subprocess.run(args, cwd=cwd, env=env, check=True)


def main():
    npm = shutil.which("npm.cmd" if os.name == "nt" else "npm")
    if not npm:
        raise SystemExit("Node and npm required")
    py = sys.executable
    with tempfile.TemporaryDirectory() as folder:
        env.update(TEMP=folder, TMP=folder, TMPDIR=folder)
        for owner in "ABCD":
            run(py, "collectors/check_urls.py", owner)
            run(py, f"collectors/{owner}/collector.py", "--help")
        run(py, "-m", "pipeline.run_continuous", "--help")
        run(py, "-m", "pipeline.offline")
        run(npm, "test", "--ignore-scripts")
        run(py, "-m", "unittest", "discover", "-s", "tests")
        run(py, "-m", "unittest", "discover", "-s", "tests", cwd=root / "intake")
    print("Offline checks complete")


if __name__ == "__main__":
    main()
