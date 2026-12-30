from __future__ import annotations

import json
from pathlib import Path
from typing import Any


class ConfigError(Exception):
    pass


def location(home: Path) -> Path:
    return home / "config.json"


def read(home: Path, key: str, default: Any) -> Any:
    path = location(home)
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8")).get(key, default)
    except (OSError, ValueError, AttributeError) as error:
        raise ConfigError(f"{path} を読めません: {error}")
