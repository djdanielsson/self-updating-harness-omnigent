"""Session-scoped HTTP client shared by the harness and optional MCP companion."""

from typing import Any

import httpx

from .endpoint import http_url


class SessionAPI:
    """Make requests with one scoped capability and an explicit server URL."""

    def __init__(
        self, url: str, token: str, *, allow_insecure_http: bool = False
    ) -> None:
        parsed = http_url(url, "H2_URL", allow_insecure=allow_insecure_http)
        if (
            not token
            or len(token) > 512
            or not token.isascii()
            or not token.isprintable()
            or " " in token
        ):
            raise ValueError("Invalid token in H2_TOKEN_FILE")
        self.client = httpx.Client(
            base_url=parsed,
            headers={"Authorization": f"Bearer {token}"},
            trust_env=False,
            follow_redirects=False,
            timeout=10,
        )

    def _request(self, method: str, path: str, **kwargs: Any) -> dict:
        try:
            response = self.client.request(method, path, **kwargs)
        except httpx.RequestError:
            raise ValueError("Harness² session service is unavailable") from None
        if response.is_redirect:
            raise ValueError("Harness² session service returned an unexpected redirect")
        try:
            result = response.json()
        except ValueError:
            raise ValueError(
                f"Invalid response from the Harness² session service ({response.status_code})"
            ) from None
        if not isinstance(result, dict):
            raise ValueError("Invalid response from the Harness² session service")  # noqa: TRY004
        if not response.is_success:
            raise ValueError(
                result.get("detail")
                or f"Harness² request failed ({response.status_code})"
            )
        return result

    def inspect(self) -> dict:
        return self._request("GET", "v1/session")

    def propose(self, patch: dict) -> dict:
        return self._request("POST", "v1/session/patch", json=patch)

    def revert(self, expected_digest: str) -> dict:
        return self._request(
            "POST", "v1/session/revert", json={"expected_digest": expected_digest}
        )

    def close(self) -> None:
        self.client.close()
