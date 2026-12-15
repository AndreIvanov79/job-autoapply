"""Sites the bot does not visit: from config.yaml (apply.skip_domains) and added with the
"🚫 Skip site" button in Telegram (stored in data/skip_domains.txt, survive restarts)."""
from __future__ import annotations

import logging
from pathlib import Path
from urllib.parse import urlparse

log = logging.getLogger("sites")

# the bot cannot work without these sites, so they are never offered for skipping
PROTECTED = ("hirify.me", "t.me", "telegram.org")
_SECOND_LEVEL = {"co", "com", "org", "net", "gov", "edu", "ac", "in", "spb", "msk"}


def host_of(url_or_host: str) -> str:
    s = (url_or_host or "").strip().lower()
    if "://" in s:
        s = urlparse(s).hostname or ""
    s = s.split("/")[0].split(":")[0].strip(".")
    return s[4:] if s.startswith("www.") else s


def site_of(url_or_host: str) -> str:
    """Registrable domain: jobs.lever.co → lever.co, spb.hh.ru → hh.ru, foo.co.uk → foo.co.uk."""
    host = host_of(url_or_host)
    parts = host.split(".")
    if len(parts) <= 2 or host.replace(".", "").isdigit():
        return host
    if parts[-2] in _SECOND_LEVEL and len(parts[-1]) == 2:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def _matches(host: str, domain: str) -> bool:
    return host == domain or host.endswith("." + domain)


class SkipSites:
    def __init__(self, configured: list[str] | None, path: Path):
        self.configured = [host_of(d) for d in (configured or []) if host_of(d)]
        self.path = path
        self.learned: list[str] = []
        self.load()

    def load(self):
        try:
            lines = self.path.read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            lines = []
        except Exception as e:
            log.warning("cannot read %s: %s", self.path, e)
            lines = []
        self.learned = [host_of(x) for x in lines if host_of(x) and not x.lstrip().startswith("#")]

    def _save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text("".join(d + "\n" for d in self.learned), encoding="utf-8")

    @property
    def all(self) -> list[str]:
        return list(dict.fromkeys(self.configured + self.learned))

    def match(self, url_or_host: str) -> str | None:
        host = host_of(url_or_host)
        if not host:
            return None
        for d in self.all:
            if _matches(host, d):
                return d
        return None

    @staticmethod
    def can_skip(url_or_host: str) -> bool:
        host = host_of(url_or_host)
        return bool(host) and "." in host and not any(_matches(host, p) for p in PROTECTED)

    def add(self, url_or_host: str) -> str | None:
        site = site_of(url_or_host)
        if not self.can_skip(site):
            return None
        if site not in self.learned:
            self.learned.append(site)
            self._save()
        return site

    def remove(self, url_or_host: str) -> bool:
        site = host_of(url_or_host)
        if site in self.learned:
            self.learned.remove(site)
            self._save()
            return True
        return False
