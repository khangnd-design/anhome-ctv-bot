"""Run from a stopped Windows installation before starting its cloud replacement."""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.services.cloud_state_sync import (
    StateSyncError,
    backup_state_to_hf,
    cloud_state_configured,
)


def main() -> int:
    parser = argparse.ArgumentParser(description="Encrypt local SQLite, images and browser profiles and upload to a private HF dataset.")
    parser.parse_args()
    if not cloud_state_configured():
        print("Configure HF_TOKEN, HF_STATE_DATASET_REPO and STATE_ENCRYPTION_KEY in .env.", file=sys.stderr)
        return 2
    try:
        result = asyncio.run(backup_state_to_hf())
    except StateSyncError:
        print("Encrypted migration failed. Check dataset access and configuration. Local files were preserved.", file=sys.stderr)
        return 1
    print(result["message"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
