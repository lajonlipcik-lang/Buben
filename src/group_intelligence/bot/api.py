"""Минимальный клиент Bot API на стандартной библиотеке."""
import json
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.request import Request, urlopen


class ApiError(Exception):
    """Не содержит URL и токена, поэтому безопасна для логов."""

    def __init__(self, method: str, code: int, retry_after: int | None = None):
        super().__init__(f"{method}: код {code}")
        self.code = code
        self.retry_after = retry_after


class BotApi:
    def __init__(self, token: str, opener=urlopen) -> None:
        self._base = f"https://api.telegram.org/bot{token}/"
        self._open = opener

    def call(self, method: str, params: dict | None = None, timeout: int = 20):
        request = Request(self._base + method,
                          data=json.dumps(params or {}).encode(),
                          headers={"Content-Type": "application/json"})
        try:
            with self._open(request, timeout=timeout) as response:
                body = json.load(response)
        except HTTPError as error:
            retry = None
            try:
                retry = json.load(error).get("parameters", {}).get("retry_after")
            except (ValueError, AttributeError, OSError):
                pass
            raise ApiError(method, error.code, retry) from None
        except (OSError, HTTPException, ValueError):
            raise ApiError(method, 0) from None
        if not body.get("ok"):
            raise ApiError(method, body.get("error_code", 0))
        return body["result"]
