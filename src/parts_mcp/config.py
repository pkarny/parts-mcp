"""Configuration: environment variables, optionally loaded from a .env file.

Lookup order for the .env file (first one found wins, real env vars always win):
  1. $PARTS_MCP_ENV
  2. ~/.config/parts-mcp/.env
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


def _load_env_file() -> Path | None:
    candidates = []
    if os.environ.get("PARTS_MCP_ENV"):
        candidates.append(Path(os.environ["PARTS_MCP_ENV"]).expanduser())
    candidates.append(Path("~/.config/parts-mcp/.env").expanduser())
    for path in candidates:
        if path.is_file():
            for raw in path.read_text(encoding="utf-8").splitlines():
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, value = line.partition("=")
                key = key.strip()
                if key.startswith("export "):
                    key = key[len("export "):].strip()
                value = value.strip().strip('"').strip("'")
                os.environ.setdefault(key, value)
            return path
    return None


def _bool(name: str, default: bool = False) -> bool:
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _paths(name: str, default: str) -> list[Path]:
    raw = os.environ.get(name, default)
    return [Path(p).expanduser().resolve() for p in raw.split(os.pathsep) if p.strip()]


@dataclass
class Settings:
    env_file: Path | None
    # TME
    tme_token: str = ""
    tme_secret: str = ""
    tme_country: str = "PL"
    tme_language: str = "en"
    tme_currency: str = "PLN"
    tme_min_interval: float = 0.25
    tme_base_url: str = "https://api.tme.eu"
    # InvenTree
    inventree_url: str = ""
    inventree_token: str = ""
    inventree_allow_write: bool = False
    inventree_supplier_name: str = "TME"
    inventree_verify_tls: bool = True
    # Files
    export_dir: Path = Path("~/Projects/parts-orders").expanduser()
    allowed_roots: list[Path] = field(default_factory=list)
    kicad_cli: str = "/Applications/KiCad/KiCad.app/Contents/MacOS/kicad-cli"

    @property
    def tme_configured(self) -> bool:
        return bool(self.tme_token and self.tme_secret)

    @property
    def inventree_configured(self) -> bool:
        return bool(self.inventree_url and self.inventree_token)


def load_settings() -> Settings:
    env_file = _load_env_file()
    return Settings(
        env_file=env_file,
        tme_token=os.environ.get("TME_APP_TOKEN", ""),
        tme_secret=os.environ.get("TME_APP_SECRET", ""),
        tme_country=os.environ.get("TME_COUNTRY", "PL").upper(),
        tme_language=os.environ.get("TME_LANGUAGE", "en").lower(),
        tme_currency=os.environ.get("TME_CURRENCY", "PLN").upper(),
        tme_min_interval=float(os.environ.get("TME_MIN_INTERVAL", "0.25")),
        tme_base_url=os.environ.get("TME_BASE_URL", "https://api.tme.eu").rstrip("/"),
        inventree_url=os.environ.get("INVENTREE_URL", "").rstrip("/"),
        inventree_token=os.environ.get("INVENTREE_TOKEN", ""),
        inventree_allow_write=_bool("INVENTREE_ALLOW_WRITE", False),
        inventree_supplier_name=os.environ.get("INVENTREE_SUPPLIER_NAME", "TME"),
        inventree_verify_tls=_bool("INVENTREE_VERIFY_TLS", True),
        export_dir=Path(os.environ.get("PARTS_EXPORT_DIR", "~/Projects/parts-orders")).expanduser(),
        allowed_roots=_paths("PARTS_ALLOWED_ROOTS", "~/Projects"),
        kicad_cli=os.environ.get(
            "KICAD_CLI", "/Applications/KiCad/KiCad.app/Contents/MacOS/kicad-cli"
        ),
    )
