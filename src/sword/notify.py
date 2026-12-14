"""ntfy notifications: summarize run results and post them."""

import logging
import os
from typing import Literal, Self

import httpx

from sword.config import Config

log = logging.getLogger(__name__)

Priority = Literal["low", "default", "high"]
_PRIORITY = {"low": "2", "default": "3", "high": "5"}
BAD_STATUSES = ("failed", "partial", "unreachable")


class Notifier:
    def __init__(self, url: str, token: str | None, client: httpx.Client):
        self.url = url
        self.token = token
        self.client = client

    def send(self, title: str, message: str, priority: Priority) -> bool:
        headers = {"Title": title, "Priority": _PRIORITY[priority]}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        try:
            self.client.post(self.url, content=message.encode(), headers=headers).raise_for_status()
        except httpx.HTTPError as e:
            log.warning("ntfy notification failed: %s", type(e).__name__)  # never log the URL or token
            return False
        return True

    def close(self) -> None:
        """Release the HTTP connection pool; a notifier is built per batch, so this must always run."""
        self.client.close()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    @staticmethod
    def summarize(results: dict[str, str]) -> tuple[str, str, Priority] | None:
        return summarize(results)


def summarize(results: dict[str, str]) -> tuple[str, str, Priority] | None:
    """Title, body and priority for a set of device statuses; None when every device is `ok`."""
    if all(s == "ok" for s in results.values()):
        return None
    changed = sum(1 for s in results.values() if s == "changed")
    failed = sum(1 for s in results.values() if s in BAD_STATUSES)
    title = f"S.W.O.R.D.: {changed} changed, {failed} failed"
    body = "\n".join(f"{device}: {status}" for device, status in results.items())
    return title, body, "high" if failed else "low"


TOKEN_ENV_PREFIX = "NTFY_"


def token_env_allowed(name: str) -> bool:
    """The config names the token variable, so it must not name another secret (GITHUB_TOKEN) to send it away."""
    return name.startswith(TOKEN_ENV_PREFIX)


def notifier_from_config(config: Config) -> Notifier | None:
    if config.ntfy is None:
        return None
    token = None
    if token_env_allowed(config.ntfy.token_env):
        token = os.environ.get(config.ntfy.token_env) or None
    else:
        log.warning("ntfy.token_env must start with %s; sending without a token", TOKEN_ENV_PREFIX)
    return Notifier(str(config.ntfy.url), token, httpx.Client(timeout=10))
