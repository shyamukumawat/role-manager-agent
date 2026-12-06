"""Thin HTTP client for the rolemgr API (``{server}/api/v1``).

- Bearer auth with the stored access token.
- On ``401 invalid_token`` it refreshes once (rotating the refresh token) and retries.
- On ``401 refresh_token_reused`` / ``invalid_refresh_token`` it clears the stored tokens
  and raises :class:`NotLoggedIn`.
- Error bodies ``{"error": {code, message, details}}`` become :class:`ApiError`.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import httpx

from rolemgr_cli import __version__
from rolemgr_cli.auth_store import TokenStore
from rolemgr_cli.errors import ApiError, CliError, ConnectionLost, NotLoggedIn

API_PREFIX = "/api/v1"
SESSION_ENDED_CODES = {"refresh_token_reused", "invalid_refresh_token"}
# Server-sent event streams: the server pings every 15 s, so a long read timeout is safe.
STREAM_TIMEOUT = httpx.Timeout(connect=10.0, read=60.0, write=30.0, pool=10.0)


def parse_error(resp: httpx.Response) -> ApiError:
    try:
        body = resp.json()
    except ValueError:
        body = None
    if isinstance(body, dict) and isinstance(body.get("error"), dict):
        err = body["error"]
        return ApiError(
            resp.status_code,
            str(err.get("code") or f"http_{resp.status_code}"),
            str(err.get("message") or resp.reason_phrase or "Request failed"),
            err.get("details") if isinstance(err.get("details"), dict) else {},
        )
    text = resp.text.strip() if resp.text else ""
    message = text[:200] if text else (resp.reason_phrase or "Request failed")
    return ApiError(resp.status_code, f"http_{resp.status_code}", message)


class ApiClient:
    def __init__(
        self,
        server: str,
        store: TokenStore | None = None,
        *,
        timeout: float = 30.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.server = server
        self.store = store or TokenStore()
        self._http = httpx.Client(
            base_url=server + API_PREFIX,
            timeout=timeout,
            transport=transport,
            headers={"User-Agent": f"rolemgr-cli/{__version__}", "Accept": "application/json"},
        )

    # ------------------------------------------------------------ tokens

    @property
    def tokens(self) -> dict[str, Any] | None:
        return self.store.get(self.server)

    def save_tokens(self, token_response: dict[str, Any]) -> None:
        self.store.set(
            self.server,
            {
                "access_token": token_response["access_token"],
                "refresh_token": token_response["refresh_token"],
            },
        )

    def clear_tokens(self) -> None:
        self.store.clear(self.server)

    # ------------------------------------------------------------ transport

    def _send(
        self,
        method: str,
        path: str,
        *,
        json: Any = None,
        params: dict[str, Any] | None = None,
        access_token: str | None = None,
    ) -> httpx.Response:
        headers = {"Authorization": f"Bearer {access_token}"} if access_token else {}
        clean = {k: v for k, v in (params or {}).items() if v is not None}
        try:
            return self._http.request(method, path, json=json, params=clean, headers=headers)
        except httpx.TimeoutException as exc:
            raise CliError(f"The server at {self.server} did not respond in time.") from exc
        except httpx.HTTPError as exc:
            raise CliError(
                f"Could not connect to {self.server}: {exc}",
                hint="Check the server URL (--server) and your network.",
            ) from exc

    @staticmethod
    def _result(resp: httpx.Response) -> Any:
        if resp.is_success:
            if resp.status_code == 204 or not resp.content:
                return None
            return resp.json()
        raise parse_error(resp)

    def refresh(self) -> dict[str, Any]:
        tokens = self.tokens
        if not tokens or not tokens.get("refresh_token"):
            raise NotLoggedIn(f"You are not logged in to {self.server}.")
        resp = self._send("POST", "/auth/refresh", json={"refresh_token": tokens["refresh_token"]})
        if resp.is_success:
            data = resp.json()
            self.save_tokens(data)
            return data
        err = parse_error(resp)
        if err.code in SESSION_ENDED_CODES or resp.status_code == 401:
            self.clear_tokens()
            if err.code == "refresh_token_reused":
                raise NotLoggedIn(
                    "Your session was revoked: a refresh token was used twice, so the server "
                    "signed out all of your sessions as a precaution.",
                    hint="Run `rolemgr login` again. If you didn't expect this, tell an admin.",
                )
            raise NotLoggedIn("Your session has expired.")
        raise err

    def _access_token(self) -> str:
        tokens = self.tokens
        if not tokens or not tokens.get("access_token"):
            raise NotLoggedIn(f"You are not logged in to {self.server}.")
        return str(tokens["access_token"])

    def send_authed(
        self,
        method: str,
        path: str,
        *,
        json: Any = None,
        params: dict[str, Any] | None = None,
    ) -> httpx.Response:
        """Authenticated request (refreshing once on ``invalid_token``); the raw response."""
        resp = self._send(method, path, json=json, params=params, access_token=self._access_token())
        if resp.status_code == 401 and parse_error(resp).code == "invalid_token":
            new = self.refresh()
            resp = self._send(
                method, path, json=json, params=params, access_token=new["access_token"]
            )
        return resp

    def request(
        self,
        method: str,
        path: str,
        *,
        json: Any = None,
        params: dict[str, Any] | None = None,
        auth: bool = True,
    ) -> Any:
        if not auth:
            return self._result(self._send(method, path, json=json, params=params))
        return self._result(self.send_authed(method, path, json=json, params=params))

    def download(self, path: str, **params: Any) -> bytes:
        """GET a non-JSON body (e.g. a YAML file). Raises ApiError on an error status."""
        resp = self.send_authed("GET", path, params=params)
        if not resp.is_success:
            raise parse_error(resp)
        return resp.content

    # ------------------------------------------------------------ streaming

    def _open_stream(
        self, path: str, params: dict[str, Any], headers: dict[str, str], token: str
    ) -> httpx.Response:
        req = self._http.build_request(
            "GET",
            path,
            params={k: v for k, v in params.items() if v is not None},
            headers=headers | {"Authorization": f"Bearer {token}"},
            timeout=STREAM_TIMEOUT,
        )
        try:
            return self._http.send(req, stream=True)
        except httpx.TransportError as exc:
            raise ConnectionLost(f"Could not open the event stream on {self.server}.") from exc

    @contextmanager
    def stream(
        self,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> Iterator[httpx.Response]:
        """Open a long-lived authenticated GET (SSE) and yield the streaming response.

        A ``401 invalid_token`` is answered by refreshing the tokens and reopening, **before**
        anything is streamed. An error status raises :class:`ApiError`; a transport failure
        while opening raises :class:`ConnectionLost`. Errors while reading the body are raw
        ``httpx.TransportError`` so the caller can reconnect.
        """
        params = params or {}
        hdrs = {"Accept": "text/event-stream", "Cache-Control": "no-cache"} | (headers or {})
        resp = self._open_stream(path, params, hdrs, self._access_token())
        try:
            if resp.status_code == 401:
                resp.read()
                if parse_error(resp).code == "invalid_token":
                    resp.close()
                    new = self.refresh()
                    resp = self._open_stream(path, params, hdrs, new["access_token"])
            if not resp.is_success:
                resp.read()
                raise parse_error(resp)
            yield resp
        finally:
            resp.close()

    # ------------------------------------------------------------ helpers

    def get(self, path: str, **params: Any) -> Any:
        return self.request("GET", path, params=params)

    def post(self, path: str, json: Any = None, **kw: Any) -> Any:
        return self.request("POST", path, json=json, **kw)

    def patch(self, path: str, json: Any) -> Any:
        return self.request("PATCH", path, json=json)

    def put(self, path: str, json: Any) -> Any:
        return self.request("PUT", path, json=json)

    def delete(self, path: str) -> Any:
        return self.request("DELETE", path)

    def iter_pages(
        self, path: str, params: dict[str, Any] | None = None, *, limit: int = 200
    ) -> Iterator[dict[str, Any]]:
        """Yield every item of a list endpoint, following ``next_cursor``."""
        query = dict(params or {})
        query["limit"] = limit
        cursor: str | None = None
        while True:
            query["cursor"] = cursor
            page = self.request("GET", path, params=query)
            yield from page.get("items", [])
            cursor = page.get("next_cursor")
            if not cursor:
                return

    def list_all(self, path: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        return list(self.iter_pages(path, params))

    def close(self) -> None:
        self._http.close()
