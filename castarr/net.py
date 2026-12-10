"""Piccolo client HTTP (urllib) con cookie e trasporto sostituibile nei test."""

from __future__ import annotations

import http.cookiejar
import json as jsonlib
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Callable


class HttpError(RuntimeError):
    pass


@dataclass
class HttpResponse:
    status: int
    body: bytes = b""
    headers: dict = field(default_factory=dict)

    def json(self):
        return jsonlib.loads(self.body) if self.body else None

    @property
    def text(self) -> str:
        return self.body.decode("utf-8", errors="replace")


Transport = Callable[[str, str, dict, bytes | None], HttpResponse]


def urllib_transport(timeout: float = 30) -> Transport:
    opener = urllib.request.build_opener(
        urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))

    def send(method: str, url: str, headers: dict, body: bytes | None) -> HttpResponse:
        req = urllib.request.Request(url, data=body, method=method, headers=headers)
        try:
            with opener.open(req, timeout=timeout) as r:
                return HttpResponse(r.status, r.read(), dict(r.headers))
        except urllib.error.HTTPError as e:
            return HttpResponse(e.code, e.read(), dict(e.headers or {}))
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            reason = getattr(e, "reason", e)
            raise HttpError(f"{urllib.parse.urlparse(url).netloc} non raggiungibile: {reason}") \
                from e

    return send


class Http:
    def __init__(self, transport: Transport | None = None, timeout: float = 30):
        self.transport = transport or urllib_transport(timeout)

    def request(self, method: str, url: str, *, params: dict | None = None,
                form: dict | None = None, json=None, headers: dict | None = None,
                data: bytes | None = None, content_type: str | None = None) -> HttpResponse:
        if params:
            url += ("&" if "?" in url else "?") + urllib.parse.urlencode(
                {k: v for k, v in params.items() if v is not None})
        h = {"User-Agent": "castarr/0.1", **(headers or {})}
        body = None
        if form is not None:
            body = urllib.parse.urlencode(form).encode()
            h["Content-Type"] = "application/x-www-form-urlencoded"
        elif json is not None:
            body = jsonlib.dumps(json).encode()
            h["Content-Type"] = "application/json"
        elif data is not None:
            body = data
            if content_type:
                h["Content-Type"] = content_type
        return self.transport(method, url, h, body)

    def get(self, url: str, **kw) -> HttpResponse:
        return self.request("GET", url, **kw)

    def post(self, url: str, **kw) -> HttpResponse:
        return self.request("POST", url, **kw)


def public_url(url: str) -> bool:
    """Un link http(s) verso internet: niente indirizzi della rete di casa, del container o
    locali (un link suggerito da fuori non deve poter raggiungere il NAS o il router)."""
    import ipaddress
    import socket
    try:
        u = urllib.parse.urlparse(url)
        if u.scheme not in ("http", "https") or not u.hostname:
            return False
        infos = socket.getaddrinfo(u.hostname, u.port or (443 if u.scheme == "https" else 80))
    except (ValueError, OSError):
        return False
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if not ip.is_global:
            return False
    return bool(infos)
