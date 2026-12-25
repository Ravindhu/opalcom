"""Minimal ERPNext (Frappe v15) REST client for the MVP scripts (API.md §4, §9).

Reads are the normal path. save_doc() creates or updates setup documents (dashboard fixtures)
and is called only by setup_promoter_dashboard.py with --apply. No script in this repo uses it
to change prices, stock, purchase orders or bank data.

Credentials come from ERP_BASE_URL, ERP_API_KEY and ERP_API_SECRET (.env). Blank or placeholder
values are refused. Error messages never include the key or the secret.
"""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.parse
import urllib.request
from typing import Callable

from send_digest import is_placeholder

Transport = Callable[[str, str, dict, "bytes | None"], tuple[int, bytes]]


class ErpError(RuntimeError):
    pass


def default_transport(method: str, url: str, headers: dict, body: bytes | None) -> tuple[int, bytes]:
    request = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


class ErpClient:
    def __init__(self, base_url: str, api_key: str, api_secret: str, transport: Transport | None = None):
        if is_placeholder(base_url) or is_placeholder(api_key) or is_placeholder(api_secret):
            raise ErpError("ERP credentials are blank or placeholders; fill ERP_BASE_URL, ERP_API_KEY, ERP_API_SECRET in .env")
        self.base_url = base_url.rstrip("/")
        self._key = api_key
        self._secret = api_secret
        self.transport = transport or default_transport

    @classmethod
    def from_env(cls, env: dict | None = None) -> "ErpClient":
        env = os.environ if env is None else env
        return cls(env.get("ERP_BASE_URL", ""), env.get("ERP_API_KEY", ""), env.get("ERP_API_SECRET", ""))

    def _call(self, method: str, path: str, body: dict | None = None) -> tuple[int, dict | None]:
        headers = {"Authorization": f"token {self._key}:{self._secret}", "Accept": "application/json"}
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        try:
            status, raw = self.transport(method, self.base_url + path, headers, data)
        except OSError as exc:
            raise ErpError(f"{method} {path}: network error {type(exc).__name__}") from None
        try:
            payload = json.loads(raw.decode("utf-8")) if raw else None
        except (UnicodeDecodeError, json.JSONDecodeError):
            payload = None
        return status, payload

    def get_doc(self, doctype: str, name: str) -> dict | None:
        status, body = self._call("GET", f"/api/resource/{urllib.parse.quote(doctype)}/{urllib.parse.quote(name)}")
        if status == 404:
            return None
        if status != 200 or not body:
            raise ErpError(f"GET {doctype}/{name}: HTTP {status}")
        return body["data"]

    def get_doctype_meta(self, doctype: str) -> dict | None:
        """Read-only: the DocType definition (its fields). GET only. None when the DocType does not exist."""
        status, body = self._call("GET", f"/api/resource/DocType/{urllib.parse.quote(doctype)}")
        if status == 404:
            return None
        if status != 200 or not body or "data" not in body:
            raise ErpError(f"DocType {doctype}: HTTP {status}")
        return body["data"]

    def doctype_exists(self, doctype: str) -> bool:
        status, _ = self._call("GET", f"/api/resource/DocType/{urllib.parse.quote(doctype)}")
        if status == 404:
            return False
        if status != 200:
            raise ErpError(f"DocType {doctype}: HTTP {status}")
        return True

    def get_list(self, doctype: str, filters: list | None = None, fields: list[str] | None = None, limit: int = 100) -> list[dict]:
        params = {"fields": json.dumps(fields or ["name"]), "limit_page_length": limit}
        if filters:
            params["filters"] = json.dumps(filters)
        status, body = self._call("GET", f"/api/resource/{urllib.parse.quote(doctype)}?{urllib.parse.urlencode(params)}")
        if status != 200 or not body:
            raise ErpError(f"list {doctype}: HTTP {status}")
        return body["data"]

    def count(self, doctype: str, filters: list | None = None) -> int:
        params = {"doctype": doctype}
        if filters:
            params["filters"] = json.dumps(filters)
        status, body = self._call("GET", f"/api/method/frappe.client.get_count?{urllib.parse.urlencode(params)}")
        if status != 200 or not body:
            raise ErpError(f"count {doctype}: HTTP {status}")
        return int(body["message"])

    def save_doc(self, doctype: str, doc: dict) -> dict:
        """Create or update a setup document (upsert by name). Setup fixtures only."""
        name = doc.get("name")
        if name and self.get_doc(doctype, name) is not None:
            status, body = self._call("PUT", f"/api/resource/{urllib.parse.quote(doctype)}/{urllib.parse.quote(name)}", doc)
        else:
            status, body = self._call("POST", f"/api/resource/{urllib.parse.quote(doctype)}", doc)
        if status not in (200, 201) or not body:
            raise ErpError(f"save {doctype} {name or ''}: HTTP {status}")
        return body["data"]

    def set_single(self, doctype: str, values: dict) -> None:
        """Update fields of a Single doctype (for example Webshop Settings). Setup only. Error text never echoes values."""
        status, body = self._call("POST", "/api/method/frappe.client.set_value",
                                  {"doctype": doctype, "name": doctype, "fieldname": values})
        if status != 200 or not body:
            raise ErpError(f"set {doctype}: HTTP {status}")
