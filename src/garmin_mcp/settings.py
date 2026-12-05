"""Configuration, loaded from environment / .env."""

from __future__ import annotations

from pathlib import Path

from typing import Literal

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # --- Public URL this server is reachable at (no trailing slash). ---
    base_url: str = Field(alias="BASE_URL")

    # --- Inbound auth: GitHub OAuth app used to authenticate MCP clients. ---
    # AUTH_MODE=proxy (default): this server runs its own GitHub login via
    # FastMCP OAuthProxy and needs the GITHUB_* values below.
    # AUTH_MODE=external: tokens come from the shared authorization server at
    # AUTH_ISSUER and are only verified here (JWKS, issuer, audience).
    auth_mode: Literal["proxy", "external"] = Field(default="proxy", alias="AUTH_MODE")
    github_client_id: str = Field(default="", alias="GITHUB_CLIENT_ID")
    github_client_secret: str = Field(default="", alias="GITHUB_CLIENT_SECRET")

    auth_issuer: str = Field(default="", alias="AUTH_ISSUER")
    # Defaults to this server's MCP URL, which is what clients send as the
    # RFC 8707 `resource` and what the shared AS puts in `aud`.
    auth_audience: str = Field(default="", alias="AUTH_AUDIENCE")

    # Only these GitHub logins may use the server. Empty means nobody, on
    # purpose: an unset allowlist must fail closed, never open.
    # Kept as a raw string because pydantic-settings JSON-decodes list fields
    # straight out of the environment, which a comma-separated value fails.
    allowed_github_logins_raw: str = Field(default="", alias="ALLOWED_GITHUB_LOGINS")

    # Stable signing key for the tokens FastMCP issues to clients. Without it
    # a fresh key is generated per process, so every restart silently logs
    # every client out.
    jwt_signing_key: str | None = Field(default=None, alias="JWT_SIGNING_KEY")

    # Garmin OAuth tokens produced by the one-time `garmin-mcp-auth` run.
    data_dir: Path = Field(default=Path("/data"), alias="DATA_DIR")

    host: str = Field(default="0.0.0.0", alias="HOST")
    port: int = Field(default=8000, alias="PORT")

    @field_validator("base_url")
    @classmethod
    def _strip_slash(cls, v: str) -> str:
        return v.rstrip("/")

    @model_validator(mode="after")
    def _check_auth_mode(self) -> "Settings":
        if self.auth_mode == "proxy":
            if not (self.github_client_id and self.github_client_secret):
                raise ValueError(
                    "GITHUB_CLIENT_ID and GITHUB_CLIENT_SECRET are required "
                    "when AUTH_MODE=proxy."
                )
        else:
            if not self.auth_issuer.startswith("https://"):
                raise ValueError("AUTH_ISSUER (https URL) is required when AUTH_MODE=external.")
            self.auth_issuer = self.auth_issuer.rstrip("/")
            if not self.auth_audience:
                self.auth_audience = f"{self.base_url}/mcp"
        return self

    @property
    def allowed_github_logins(self) -> list[str]:
        return [
            item.strip()
            for item in self.allowed_github_logins_raw.split(",")
            if item.strip()
        ]

    @property
    def token_dir(self) -> Path:
        return self.data_dir / "garminconnect"


def load_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]
