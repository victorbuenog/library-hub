"""Explicit local configuration; never reads credentials from the environment."""
from dataclasses import dataclass, field
import os
from pathlib import Path
from urllib.parse import urlsplit

DEFAULT_HOSTS = ('127.0.0.1', 'localhost', '192.168.5.29', 'omv-minecraft-node.tail08de93.ts.net')
DEFAULT_ORIGINS = ('https://192.168.5.29:9443', 'https://omv-minecraft-node.tail08de93.ts.net:9443')


@dataclass(frozen=True)
class Settings:
    data_dir: Path = field(default_factory=lambda: Path(os.environ.get('LIBRARY_HUB_DATA_DIR', '~/.local/share/library-hub')).expanduser())
    allowed_hosts: tuple[str, ...] = DEFAULT_HOSTS
    trusted_origins: tuple[str, ...] = DEFAULT_ORIGINS
    worker_enabled: bool = True
    sync_interval: int = 14400
    session_seconds: int = 28800
    max_request_bytes: int = 8192

    def __post_init__(self):
        if not self.allowed_hosts or any('*' in host or '/' in host for host in self.allowed_hosts):
            raise ValueError('Use an explicit, nonempty Host allowlist.')
        for origin in self.trusted_origins:
            parsed = urlsplit(origin)
            if parsed.scheme != 'https' or not parsed.netloc or parsed.path or parsed.query or parsed.fragment or parsed.username:
                raise ValueError('Trusted origins must be exact HTTPS origins without paths.')
        if not self.trusted_origins or self.sync_interval < 1 or self.session_seconds < 1:
            raise ValueError('Origins and positive timing settings are required.')

    @classmethod
    def from_env(cls):
        kwargs = {}
        for env, field_name in [('LIBRARY_HUB_ALLOWED_HOSTS', 'allowed_hosts'), ('LIBRARY_HUB_TRUSTED_ORIGINS', 'trusted_origins')]:
            if env in os.environ:
                kwargs[field_name] = tuple(v.strip() for v in os.environ[env].split(',') if v.strip())
        return cls(**kwargs)
