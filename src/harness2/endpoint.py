"""HTTP endpoint validation shared by the runner, provisioner and client."""

from ipaddress import ip_address

import httpx


def loopback(host: str) -> bool:
    """Whether a host refers to this machine."""
    if host.lower() == "localhost":
        return True
    try:
        return ip_address(host).is_loopback
    except ValueError:
        return False


def http_url(value: str, label: str, *, allow_insecure: bool = False) -> httpx.URL:
    """Parse an HTTP(S) endpoint without credentials, query or fragment.

    *label* names the setting or endpoint in error messages, e.g. ``H2_URL``.
    """
    try:
        url = httpx.URL(value)
    except (httpx.InvalidURL, TypeError):
        raise ValueError(f"invalid {label}") from None
    if (
        url.scheme not in {"http", "https"}
        or not url.host
        or url.userinfo
        or url.query
        or url.fragment
    ):
        raise ValueError(
            f"{label} requires HTTP(S) without credentials, query or fragment"
        )
    if url.scheme == "http" and not allow_insecure and not loopback(url.host):
        raise ValueError(f"{label} requires HTTPS outside loopback")
    return url
