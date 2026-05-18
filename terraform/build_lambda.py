"""
Cross-platform helper that prepares a Lambda zip's contents.

Why this exists:
  Terraform's `archive_file` data source can zip a directory but cannot install
  Python dependencies. This script does the dependency install + source copy
  step, leaving a clean directory that `archive_file` then zips. Splitting it
  out (rather than chaining shell commands inside `local-exec`) keeps the
  build deterministic and works identically on Windows, Linux, and macOS.

Usage:
    python build_lambda.py <function_name>

    where <function_name> is one of: ingest, transform, forecast

Output:
    terraform/build/<function_name>/  ← source + deps, ready for archive_file

Run via Terraform's `null_resource` (see lambda.tf) — you should not need to
invoke this directly during normal use.
"""

from __future__ import annotations

import contextlib
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent  # repo root

# Per-function build configuration:
#   source_dir     — directory containing the Lambda's *.py source files
#   requirements   — pip requirements file (relative to repo root)
# Add a new entry here when introducing a new Lambda function.
FUNCTIONS: dict[str, dict] = {
    "ingest": {
        "source_dir": ROOT / "ingestion",
        "requirements": ROOT / "requirements-ingest.txt",
    },
    "transform": {
        "source_dir": ROOT / "transformation",
        "requirements": ROOT / "requirements-transform.txt",
    },
    "load": {
        "source_dir": ROOT / "loading",
        "requirements": ROOT / "requirements-load.txt",
    },
    "forecast": {
        "source_dir": ROOT / "forecasting",
        "requirements": ROOT / "requirements-forecast.txt",
    },
}


def build(function_name: str) -> None:
    if function_name not in FUNCTIONS:
        raise SystemExit(f"Unknown function '{function_name}'. Choices: {sorted(FUNCTIONS)}")

    config = FUNCTIONS[function_name]
    source_dir: Path = config["source_dir"]
    requirements: Path = config["requirements"]
    build_dir: Path = ROOT / "terraform" / "build" / function_name

    # 1. Wipe any previous build so removed deps / files do not linger.
    if build_dir.exists():
        shutil.rmtree(build_dir)
    build_dir.mkdir(parents=True)

    # 2. Install runtime dependencies into the build dir.
    #
    # CRITICAL: --platform + --only-binary forces pip to fetch Linux x86_64
    # wheels, regardless of the host OS. Without these flags, building on a
    # Windows or macOS dev machine would download Windows/macOS wheels for
    # any package with native code (numpy, pandas, psycopg2 etc.) — those
    # wheels then fail to load inside AWS Lambda's Linux runtime, producing
    # a cryptic ImportError on cold start.
    #
    # The --python-version pin must match the runtime declared in lambda.tf
    # (currently python3.12). If you bump the runtime, bump it here too.
    print(f"[build_lambda:{function_name}] Installing deps from {requirements.name}", flush=True)
    subprocess.check_call([
        sys.executable, "-m", "pip", "install",
        "--quiet",
        "--target", str(build_dir),
        "--requirement", str(requirements),
        "--upgrade",
        "--platform", "manylinux2014_x86_64",
        "--python-version", "3.12",
        "--only-binary", ":all:",
        "--implementation", "cp",
    ])

    # 3. Copy the function's source files into the build dir.
    #    We walk the tree to pick up subpackages (e.g. transformers/) but
    #    skip __pycache__/ and dotfiles to keep the zip clean.
    print(f"[build_lambda:{function_name}] Copying source from {source_dir.name}/", flush=True)
    _copy_python_tree(source_dir, build_dir)

    # 4. Strip cache files installed by pip — saves ~30-50% on zip size.
    for cache_dir in build_dir.rglob("__pycache__"):
        shutil.rmtree(cache_dir, ignore_errors=True)

    # Remove .dist-info directories EXCEPT for packages that read their own
    # metadata at import time via importlib.metadata. Stripping those causes
    # a PackageNotFoundError on cold start before the handler even runs.
    # Known runtime metadata readers in this project:
    #   scramp — pg8000's SCRAM authentication dependency reads its version
    #            via importlib.metadata.version("scramp") at import time.
    #   pg8000  — reads its own metadata at import time as well.
    _PRESERVE_DIST_INFO: frozenset[str] = frozenset({"scramp", "pg8000"})
    for dist_info in build_dir.rglob("*.dist-info"):
        pkg_name = dist_info.name.split("-")[0].lower().replace("_", "-")
        if pkg_name not in _PRESERVE_DIST_INFO:
            shutil.rmtree(dist_info, ignore_errors=True)

    # 5. ML-package pruning. Only the forecast function carries the heavy
    #    statsmodels/scipy stack, and only it threatens Lambda's 250 MB cap.
    #    Pruning here is purely cosmetic for other functions but critical
    #    for forecast — keep the call unconditional so behaviour stays
    #    identical regardless of which function is being built.
    _prune_for_ml(build_dir)

    size_mb = _dir_size_mb(build_dir)
    print(f"[build_lambda:{function_name}] Build complete -> {build_dir} ({size_mb:.1f} MB)", flush=True)
    if size_mb > 240:
        print(
            f"[build_lambda:{function_name}] WARNING: build is {size_mb:.1f} MB. "
            "Lambda's unzipped limit is 250 MB. Consider migrating this function to a "
            "container image (see forecasting/README.md).",
            flush=True,
        )


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

# Paths within installed packages that are safe to remove for runtime use.
# These are tests, docs, and data files that no library actually imports.
PRUNE_PATTERNS: tuple[str, ...] = (
    # NOTE: do NOT add "tests", "test", or "testing" here.
    # NumPy 2.x imports from numpy/_core/tests and numpy/testing at runtime
    # (statsmodels uses numpy.testing internally). Broad removal of any
    # directory named "tests" breaks these. The specific test subdirectories
    # we actually want removed are enumerated in PRUNE_DIRS above.
    "datasets/tests",
    "*.pyi",                # type stubs — runtime ignores these
    "*.html",
    "*.md",
    "*.rst",
    "*.txt",                # README/changelog files in package roots
    "examples",
    "doc",
    "docs",
)

# Specific large directories inside scientific packages that aren't used at runtime.
# Verified by importing each package and checking what's actually loaded; nothing
# in this list is imported transitively by ARIMA fitting / forecasting.
PRUNE_DIRS: tuple[str, ...] = (
    "scipy/io/tests",
    "scipy/sparse/tests",
    "scipy/spatial/tests",
    "scipy/stats/tests",
    "scipy/optimize/tests",
    "scipy/signal/tests",
    "scipy/special/tests",
    "scipy/linalg/tests",
    "scipy/integrate/tests",
    "scipy/interpolate/tests",
    "scipy/cluster/tests",
    "scipy/fft/tests",
    "scipy/ndimage/tests",
    "scipy/odr/tests",
    "numpy/tests",
    "pandas/tests",
    "statsmodels/tests",
    "statsmodels/datasets/tests",
)


def _prune_for_ml(build_dir: Path) -> None:
    """Remove test trees and other dead weight from installed ML packages."""
    # Targeted directory removals first (cheaper than walk-then-match).
    for rel in PRUNE_DIRS:
        target = build_dir / rel
        if target.exists():
            shutil.rmtree(target, ignore_errors=True)

    # Pattern-based sweep across the whole tree.
    for pattern in PRUNE_PATTERNS:
        for hit in build_dir.rglob(pattern):
            if hit.is_dir():
                shutil.rmtree(hit, ignore_errors=True)
            else:
                with contextlib.suppress(OSError):
                    hit.unlink()


def _dir_size_mb(path: Path) -> float:
    total = sum(f.stat().st_size for f in path.rglob("*") if f.is_file())
    return total / (1024 * 1024)


def _copy_python_tree(src: Path, dst: Path) -> None:
    """Copy *.py files from src into dst, preserving subdirectory structure."""
    for path in src.rglob("*.py"):
        # Skip __init__.py at the package root — Lambda imports modules directly
        # from the zip root, not as a package, so a top-level __init__.py
        # would shadow nothing useful. Nested __init__.py files (in subpackages)
        # ARE preserved because the transformer subpackage needs them.
        if path == src / "__init__.py":
            continue
        if "__pycache__" in path.parts:
            continue

        relative = path.relative_to(src)
        target = dst / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, target)


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit(f"Usage: {sys.argv[0]} <function_name>")
    build(sys.argv[1])
