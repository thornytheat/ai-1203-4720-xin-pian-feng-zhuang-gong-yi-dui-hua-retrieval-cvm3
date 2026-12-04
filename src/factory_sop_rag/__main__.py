from __future__ import annotations

import os
import sys
from pathlib import Path

from factory_sop_rag.cli import main


def _ensure_environment_defaults() -> None:
    package_root = Path(__file__).resolve().parents[2]
    default_data_dir = package_root / "runtime_data"
    os.environ.setdefault("FAB_RAG_DATA_DIR", str(default_data_dir))
    os.environ.setdefault(
        "FAB_RAG_RETRIEVAL_CONFIG",
        str(package_root / "configs" / "retrieval_policy.json"),
    )
    os.environ.setdefault(
        "FAB_RAG_CALIBRATION_CONFIG",
        str(package_root / "configs" / "calibration_policy.json"),
    )


def run_module_entrypoint() -> int:
    _ensure_environment_defaults()
    try:
        return int(main(sys.argv[1:]))
    except KeyboardInterrupt:
        sys.stderr.write("Interrupted by operator signal.\n")
        return 130
    except ValueError as err:
        sys.stderr.write(f"Input validation error: {err}\n")
        return 2


if __name__ == "__main__":
    raise SystemExit(run_module_entrypoint())
