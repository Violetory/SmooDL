from pathlib import Path
from urllib.parse import urlparse

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="SMOODL_",
        env_file=".env",
        extra="ignore",
    )

    app_name: str = "SmooDL"
    version: str = "0.1.0"
    data_dir: Path = Path(".data")
    public_base_url: str = "http://127.0.0.1:8000"
    signing_secret: str = "replace-this-in-production"
    api_key: str | None = None
    shortcut_api_key: str | None = None
    job_timeout_seconds: int = 300
    # How long a job request may stay open for news. Proxies and phones give up
    # on a silent request after about a minute.
    job_wait_seconds: int = Field(default=25, ge=0, le=50)
    inspection_timeout_seconds: int = Field(default=30, gt=0)
    extractor_socket_timeout_seconds: int = Field(default=8, gt=0)
    download_token_ttl_seconds: int = 3600
    event_token_ttl_seconds: int = 3600
    preview_token_ttl_seconds: int = 900
    max_download_bytes: int = 2 * 1024 * 1024 * 1024
    http_timeout_seconds: int = 60
    yt_dlp_cookies_file: Path | None = None
    gallery_dl_cookies_file: Path | None = None
    douyin_cookies_file: Path | None = None
    platform_cookies_dir: Path | None = None

    def cookie_file_for(self, url: str, tool: str) -> Path | None:
        """Select a site's private cookie jar without exposing other site sessions."""
        host = (urlparse(url).hostname or "").lower().rstrip(".")
        sites = {
            "instagram": ("instagram.com",),
            "xiaohongshu": ("xiaohongshu.com", "rednote.com", "xhslink.cn", "xhslink.com"),
            "tiktok": ("tiktok.com",),
            "x": ("x.com", "twitter.com"),
            "youtube": ("youtube.com", "youtu.be"),
            "pinterest": ("pinterest.com", "pin.it"),
        }
        if self.platform_cookies_dir:
            for platform, domains in sites.items():
                if any(host == domain or host.endswith(f".{domain}") for domain in domains):
                    path = self.platform_cookies_dir / f"{platform}.txt"
                    if path.is_file():
                        return path
                    break
        if tool == "yt-dlp":
            return self.yt_dlp_cookies_file
        if tool == "gallery-dl":
            return self.gallery_dl_cookies_file
        return None

    @property
    def artifact_dir(self) -> Path:
        return self.data_dir / "artifacts"

    @property
    def work_dir(self) -> Path:
        return self.data_dir / "work"
