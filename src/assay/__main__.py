"""Allow running the assay CLI via `python -m assay`."""

from assay.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
