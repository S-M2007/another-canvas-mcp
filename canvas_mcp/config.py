"""Settings come from .env. Keys are generated there on first run."""
import os
import secrets
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent


@dataclass(frozen=True)
class Config:
    sync_key: str  # the extension uses this; it can only write
    mcp_key: str  # Claude uses this; it can only read
    db_path: Path
    timezone: str = "America/New_York"
    host: str = "127.0.0.1"
    port: int = 8787
    public_hosts: tuple[str, ...] = ()


def ensure_keys(env_path: Path) -> None:
    text = env_path.read_text(encoding="utf-8") if env_path.exists() else ""
    present = {
        line.split("=", 1)[0].strip()
        for line in text.splitlines()
        if "=" in line and line.split("=", 1)[1].strip()
    }
    new = [f"{k}={secrets.token_urlsafe(32)}" for k in ("SYNC_KEY", "MCP_KEY") if k not in present]
    if new:
        if text and not text.endswith("\n"):
            text += "\n"
        env_path.write_text(text + "\n".join(new) + "\n", encoding="utf-8")
        try:
            env_path.chmod(0o600)
        except OSError:
            pass


def load_config(env_path: Path = ROOT / ".env") -> Config:
    if not (os.environ.get("SYNC_KEY") and os.environ.get("MCP_KEY")):
        ensure_keys(env_path)
        load_dotenv(env_path)
    return Config(
        sync_key=os.environ["SYNC_KEY"],
        mcp_key=os.environ["MCP_KEY"],
        db_path=Path(os.environ.get("DB_PATH") or ROOT / "data" / "canvas.db"),
        timezone=os.environ.get("TIMEZONE") or "America/New_York",
        host=os.environ.get("HOST") or "127.0.0.1",
        port=int(os.environ.get("PORT") or 8787),
        public_hosts=tuple(h.strip() for h in os.environ.get("PUBLIC_HOSTS", "").split(",") if h.strip()),
    )
