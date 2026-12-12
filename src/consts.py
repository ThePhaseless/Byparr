import logging

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    log_level: str = "INFO"
    version: str = "unknown"

    proxy_server: str | None = None
    proxy_username: str | None = None
    proxy_password: str | None = None

    host: str = "0.0.0.0"  # noqa: S104
    port: int = 8191

    block_media: bool = False
    return_only_cookies: bool = False
    owui_api_key: str | None = None
    browser_locale: str | None = None
    browser_timezone: str | None = None
    browser_ws_host: str | None = None
    browser_ws_port: int = 0
    browser_ws_path: str = "byparr"
    browser_ws_idle_seconds: int = 1800
    browser_idle_poll_seconds: int = 60


settings = Settings()

LOG_LEVEL = logging.getLevelNamesMapping()[settings.log_level.upper()]
VERSION = settings.version.removeprefix("v")

PROXY_SERVER = settings.proxy_server
PROXY_USERNAME = settings.proxy_username
PROXY_PASSWORD = settings.proxy_password

HOST = settings.host
PORT = settings.port

BLOCK_MEDIA = settings.block_media
RETURN_ONLY_COOKIES = settings.return_only_cookies

OWUI_API_KEY = settings.owui_api_key
BROWSER_LOCALE = settings.browser_locale
BROWSER_TIMEZONE = settings.browser_timezone
BROWSER_WS_HOST = settings.browser_ws_host
BROWSER_WS_PORT = settings.browser_ws_port
BROWSER_WS_PATH = settings.browser_ws_path
BROWSER_WS_IDLE_SECONDS = settings.browser_ws_idle_seconds
BROWSER_IDLE_POLL_SECONDS = settings.browser_idle_poll_seconds
