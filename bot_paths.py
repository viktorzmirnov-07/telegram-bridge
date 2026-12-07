"""Locations for installed source and private per-instance data."""
import os
from pathlib import Path

SOURCE_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("TELEGRAM_BRIDGE_DATA_DIR", SOURCE_DIR / ".local")).expanduser().resolve()
