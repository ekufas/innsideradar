from __future__ import annotations

from pathlib import Path

import yaml

DEFAULT_PATH = Path(__file__).resolve().parent.parent / "config.yaml"


def load_config(path: str | Path | None = None) -> dict:
    p = Path(path) if path else DEFAULT_PATH
    with open(p, encoding="utf-8") as f:
        cfg = yaml.safe_load(f) or {}
    base = p.parent
    for key in ("database", "reports_dir"):
        if key in cfg and not Path(cfg[key]).is_absolute():
            cfg[key] = str(base / cfg[key])
    # YAML-nøkler i cluster_bonus kan bli lest som int – sørg for int
    cfg["cluster_bonus"] = {int(k): v for k, v in cfg.get("cluster_bonus", {}).items()}
    cfg.setdefault("llm", {}).setdefault("mode", "off")
    if cfg["llm"]["mode"] is False:  # YAML tolker 'off' som False
        cfg["llm"]["mode"] = "off"
    return cfg
