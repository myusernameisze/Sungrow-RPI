#!/usr/bin/env python3
"""Plain Python 3 stdlib module for PersonalNotificationEngine live telemetry values."""

from __future__ import annotations

import copy
import http.client
import json
import math
import os
import socket
import threading
import time
import urllib.parse
import uuid
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple, Union

RESPONSE_TIME_INTERVALS: Dict[str, float] = {
    "fast": 1.0,
    "relaxed": 3.0,
    "slow": 5.0,
}
DEFAULT_TIMEOUT_SEC: float = 6.0
DEFAULT_ENV_FILE: str = "~/.config/environment.d/pne.conf"
DEFAULT_IDENTITY_TOOLKIT_URL: str = (
    "https://identitytoolkit.googleapis.com/v1/accounts:signInWithCustomToken"
)
MAX_TYPE_CHARS = 40
MAX_NAME_CHARS = 120
MAX_REQUEST_ID_CHARS = 128
INITIAL_STALE_REQUEST_WINDOW_MS = 6000
DEFAULT_SSE_SOCKET_TIMEOUT_SEC = 45.0
MAX_TOKEN_AGE_SEC = 50 * 60.0  # Refresh before 50 minutes (Firebase ID token TTL is 60 min)


class PneValuesError(Exception):
    """Base exception for PersonalNotificationEngine Values operations."""


class PneAuthError(PneValuesError):
    """Raised when credentials or Firebase auth tokens are invalid, missing, or revoked."""


class PneValidationError(PneValuesError):
    """Raised when configuration, host metadata, or telemetry values fail validation."""


class PneTimeoutError(PneValuesError):
    """Raised when a host does not answer a value request within the timeout window."""


class PneHostNotFoundError(PneValuesError):
    """Raised when a requested host ID or host name does not exist in hostsIndex."""


def _strip_matching_quotes(value: str) -> str:
    """Remove matching surrounding single or double quotes from a value."""
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
        return value[1:-1]
    return value


def load_fallback_env_file() -> None:
    """Load unset env vars from PNE_ENV_FILE or ~/.config/environment.d/pne.conf."""
    if "PNE_API_URL" in os.environ and "PNE_API_KEY" in os.environ:
        return

    env_file_raw = os.environ.get("PNE_ENV_FILE", "").strip() or DEFAULT_ENV_FILE
    env_file = os.path.expanduser(env_file_raw)

    try:
        with open(env_file, "r", encoding="utf-8") as fh:
            lines = fh.readlines()
    except OSError:
        return

    for raw_line in lines:
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export") and len(line) > 6 and line[6].isspace():
            line = line[6:].lstrip()
        if "=" not in line:
            continue
        key, raw_value = line.split("=", 1)
        key = key.strip()
        if not key or key in os.environ:
            continue
        os.environ[key] = _strip_matching_quotes(raw_value.strip())


def redact_secret(text: str, secret: str) -> str:
    """Replace any occurrence of the API key in text with [REDACTED]."""
    if not text or not secret:
        return text
    return text.replace(secret, "[REDACTED]")


def resolve_credentials(
    api_url: Optional[str] = None,
    api_key: Optional[str] = None,
) -> Tuple[str, str]:
    """Resolve and validate PNE_API_URL and PNE_API_KEY, redacting api_key in errors."""
    load_fallback_env_file()

    resolved_key = (api_key if api_key is not None else os.environ.get("PNE_API_KEY", "")).strip()
    resolved_url = (
        (api_url if api_url is not None else os.environ.get("PNE_API_URL", ""))
        .strip()
        .rstrip("/")
    )

    try:
        if not resolved_url:
            raise PneValidationError(
                "PNE_API_URL is required (set PNE_API_URL or configure ~/.config/environment.d/pne.conf)."
            )
        parsed = urllib.parse.urlsplit(resolved_url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise PneValidationError("PNE_API_URL must be a valid http:// or https:// URL.")

        if not resolved_key:
            raise PneAuthError(
                "PNE_API_KEY is required (set PNE_API_KEY or configure ~/.config/environment.d/pne.conf)."
            )
        if not resolved_key.startswith("pne_") or len(resolved_key) <= 4:
            raise PneAuthError("PNE_API_KEY must be a valid key starting with 'pne_'.")
    except PneValuesError as exc:
        if resolved_key and resolved_key in str(exc):
            raise type(exc)(redact_secret(str(exc), resolved_key)) from exc
        raise

    return resolved_url, resolved_key


def encode_metric_key(name: str) -> str:
    """Encode a metric name into a collision-free Firebase RTDB key."""
    if not isinstance(name, str) or not name.strip():
        raise PneValidationError("Metric 'name' must be a non-empty string.")
    if len(name) > MAX_NAME_CHARS:
        raise PneValidationError(f"Metric 'name' must be at most {MAX_NAME_CHARS} characters.")

    forbidden = {".", "$", "#", "[", "]", "/"}
    out: List[str] = []
    for ch in name:
        code = ord(ch)
        if ch == "%":
            out.append("%25")
        elif ch in forbidden or code <= 0x1F or code == 0x7F:
            out.append(f"%{code:02X}")
        else:
            out.append(ch)
    return "".join(out)


def _assert_json_serializable(value: Any, label: str) -> None:
    """Ensure value is JSON-serializable with no NaN or Infinity."""
    try:
        json.dumps(value, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise PneValidationError(f"{label} must be finite and JSON-serializable: {exc}") from exc


def validate_value_item(item: Dict[str, Any]) -> Dict[str, Any]:
    """Validate and normalize an elastic telemetry value item dict."""
    if not isinstance(item, dict):
        raise PneValidationError("Each telemetry value item must be a dict.")

    val_type = item.get("type")
    if not isinstance(val_type, str) or not val_type.strip():
        raise PneValidationError("Telemetry item 'type' must be a non-empty string.")
    if len(val_type) > MAX_TYPE_CHARS:
        raise PneValidationError(f"Telemetry item 'type' must be at most {MAX_TYPE_CHARS} characters.")

    name = item.get("name")
    if not isinstance(name, str) or not name.strip():
        raise PneValidationError("Telemetry item 'name' must be a non-empty string.")
    if len(name) > MAX_NAME_CHARS:
        raise PneValidationError(f"Telemetry item 'name' must be at most {MAX_NAME_CHARS} characters.")

    if "value" not in item or item["value"] is None:
        raise PneValidationError(f"Telemetry item '{name}' must include a non-None 'value'.")

    raw_val = item["value"]

    if val_type == "number":
        if isinstance(raw_val, bool) or not isinstance(raw_val, (int, float)):
            raise PneValidationError(
                f"Telemetry item '{name}' with type 'number' requires an int or float value."
            )
        if not math.isfinite(float(raw_val)):
            raise PneValidationError(
                f"Telemetry item '{name}' with type 'number' must be finite (not NaN/Inf)."
            )
        if "unit" in item and item["unit"] is not None and not isinstance(item["unit"], str):
            raise PneValidationError(f"Telemetry item '{name}' field 'unit' must be a string.")
        if "color" in item and item["color"] is not None and not isinstance(item["color"], str):
            raise PneValidationError(f"Telemetry item '{name}' field 'color' must be a string.")
    elif val_type == "string":
        if not isinstance(raw_val, str):
            raise PneValidationError(
                f"Telemetry item '{name}' with type 'string' requires a str value."
            )
        if "color" in item and item["color"] is not None and not isinstance(item["color"], str):
            raise PneValidationError(f"Telemetry item '{name}' field 'color' must be a string.")

    cleaned = copy.deepcopy(item)
    _assert_json_serializable(cleaned, f"Telemetry item '{name}'")
    return cleaned


def _validate_metric_descriptor(item: Dict[str, Any]) -> Dict[str, Any]:
    """Validate host index metric metadata (either full value item or schema descriptor)."""
    if not isinstance(item, dict):
        raise PneValidationError("Each host metric descriptor must be a dict.")
    if "value" in item and item["value"] is not None:
        return validate_value_item(item)

    val_type = item.get("type")
    name = item.get("name")
    if not isinstance(val_type, str) or not val_type.strip() or len(val_type) > MAX_TYPE_CHARS:
        raise PneValidationError("Metric descriptor 'type' must be 1..40 characters.")
    if not isinstance(name, str) or not name.strip() or len(name) > MAX_NAME_CHARS:
        raise PneValidationError("Metric descriptor 'name' must be 1..120 characters.")
    cleaned = copy.deepcopy(item)
    _assert_json_serializable(cleaned, f"Metric descriptor '{name}'")
    return cleaned


def make_number(
    name: str,
    value: Union[int, float],
    *,
    unit: Optional[str] = None,
    color: Optional[str] = None,
    **extra: Any,
) -> Dict[str, Any]:
    """Construct and validate a numeric telemetry value item."""
    item: Dict[str, Any] = dict(extra)
    item["type"] = "number"
    item["name"] = name
    item["value"] = value
    if unit is not None:
        item["unit"] = unit
    if color is not None:
        item["color"] = color
    return validate_value_item(item)


def make_string(
    name: str,
    value: str,
    *,
    color: Optional[str] = None,
    **extra: Any,
) -> Dict[str, Any]:
    """Construct and validate a string telemetry value item."""
    item: Dict[str, Any] = dict(extra)
    item["type"] = "string"
    item["name"] = name
    item["value"] = value
    if color is not None:
        item["color"] = color
    return validate_value_item(item)


def _open_http_connection(
    parsed_url: urllib.parse.SplitResult,
    timeout: float,
) -> http.client.HTTPConnection:
    """Open an HTTP or HTTPS connection for a parsed URL."""
    if not parsed_url.hostname:
        raise PneValidationError("Invalid URL: missing hostname.")
    if parsed_url.scheme == "https":
        return http.client.HTTPSConnection(
            parsed_url.hostname,
            parsed_url.port,
            timeout=timeout,
        )
    if parsed_url.scheme == "http":
        return http.client.HTTPConnection(
            parsed_url.hostname,
            parsed_url.port,
            timeout=timeout,
        )
    raise PneValidationError(f"Unsupported URL scheme '{parsed_url.scheme}'.")


def _build_url_path(base_path: str, rel_path: str, query_params: Optional[Dict[str, str]] = None) -> str:
    """Join a URL base path, relative path, and optional query parameters."""
    clean_base = base_path.rstrip("/")
    clean_rel = rel_path if rel_path.startswith("/") else f"/{rel_path}"
    full_path = f"{clean_base}{clean_rel}" if clean_base else clean_rel
    if query_params:
        full_path = f"{full_path}?{urllib.parse.urlencode(query_params)}"
    return full_path


class RtdbSseStream:
    """Zero-polling W3C Server-Sent Events (SSE) stream reader for Firebase RTDB."""

    def __init__(
        self,
        database_url: str,
        rtdb_path: str,
        id_token: str,
        *,
        socket_timeout: float = DEFAULT_SSE_SOCKET_TIMEOUT_SEC,
        secret_to_redact: str = "",
    ) -> None:
        self.database_url = database_url.rstrip("/")
        self.rtdb_path = rtdb_path if rtdb_path.startswith("/") else f"/{rtdb_path}"
        self.id_token = id_token
        self.socket_timeout = socket_timeout
        self._secret_to_redact = secret_to_redact
        self._conn: Optional[http.client.HTTPConnection] = None
        self._resp: Optional[http.client.HTTPResponse] = None
        self._sock: Optional[socket.socket] = None
        self._closed = False
        self._lock = threading.Lock()

    def connect(self) -> None:
        """Open the HTTP/HTTPS SSE connection and validate a 200 OK response."""
        parsed = urllib.parse.urlsplit(self.database_url)
        full_path = _build_url_path(
            parsed.path,
            f"{self.rtdb_path}.json",
            {"auth": self.id_token},
        )
        conn = _open_http_connection(parsed, timeout=self.socket_timeout)
        sock: Optional[socket.socket] = None
        try:
            conn.request(
                "GET",
                full_path,
                headers={
                    "Accept": "text/event-stream",
                    "Cache-Control": "no-cache",
                },
            )
            sock = conn.sock
            resp = conn.getresponse()
            if resp.status in (401, 403):
                body = resp.read().decode("utf-8", errors="replace").strip()
                raise PneAuthError(
                    redact_secret(
                        f"RTDB SSE auth failed with HTTP {resp.status}: {body or 'unauthorized'}",
                        self._secret_to_redact,
                    )
                )
            if resp.status != 200:
                body = resp.read().decode("utf-8", errors="replace").strip()
                raise PneValuesError(
                    redact_secret(
                        f"RTDB SSE failed with HTTP {resp.status}: {body or 'unexpected status'}",
                        self._secret_to_redact,
                    )
                )
            with self._lock:
                if self._closed:
                    resp.close()
                    conn.close()
                    return
                self._conn = conn
                self._resp = resp
                self._sock = sock
        except Exception:
            conn.close()
            raise

    def set_timeout(self, timeout: Optional[float]) -> None:
        """Update the underlying socket timeout before reading the next SSE event."""
        with self._lock:
            sock = self._sock or (self._conn.sock if self._conn is not None else None)
        if sock is not None:
            sock.settimeout(timeout)

    def read_event(self) -> Optional[Tuple[str, Any]]:
        """Read and parse the next SSE event, or return None on EOF/close."""
        resp = self._resp
        if resp is None or self._closed:
            return None

        event_type: Optional[str] = None
        data_lines: List[str] = []

        while True:
            if self._closed:
                return None
            raw_line = resp.readline()
            if not raw_line:
                # EOF reached; dispatch any buffered event before signaling EOF
                if data_lines or event_type is not None:
                    return self._finalize_event(event_type, data_lines)
                return None

            line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
            if line == "":
                if data_lines or event_type is not None:
                    return self._finalize_event(event_type, data_lines)
                continue

            if line.startswith(":"):
                continue

            if ":" in line:
                field, value = line.split(":", 1)
                if value.startswith(" "):
                    value = value[1:]
            else:
                field, value = line, ""

            if field == "event":
                event_type = value
            elif field == "data":
                data_lines.append(value)

    @staticmethod
    def _finalize_event(event_type: Optional[str], data_lines: List[str]) -> Tuple[str, Any]:
        evt = event_type or "message"
        raw_data = "\n".join(data_lines)
        if raw_data == "" or raw_data == "null":
            return evt, None
        try:
            return evt, json.loads(raw_data)
        except json.JSONDecodeError:
            return evt, raw_data

    def abort(self) -> None:
        """Signal stream shutdown and unblock any pending socket read from another thread."""
        with self._lock:
            self._closed = True
            sock = self._sock
        if sock is not None:
            try:
                socket.socket.shutdown(sock, socket.SHUT_RDWR)
            except OSError:
                pass

    def close(self) -> None:
        """Close the SSE stream and unblock any pending socket read immediately."""
        self.abort()
        with self._lock:
            conn = self._conn
            resp = self._resp
            sock = self._sock
            self._conn = None
            self._resp = None
            self._sock = None
        if resp is not None:
            try:
                resp.close()
            except Exception:  # noqa: BLE001
                pass
        if conn is not None:
            try:
                conn.close()
            except Exception:  # noqa: BLE001
                pass
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass


class PneRtdbSession:
    """Authenticates with PNE /api/v1/values/session and Firebase Identity Toolkit."""

    def __init__(
        self,
        api_url: Optional[str] = None,
        api_key: Optional[str] = None,
        *,
        firebase_api_key: Optional[str] = None,
        identity_toolkit_url: Optional[str] = None,
        request_timeout: float = 15.0,
    ) -> None:
        self.api_url, self.api_key = resolve_credentials(api_url, api_key)
        self._firebase_api_key_override = (
            firebase_api_key
            if firebase_api_key is not None
            else os.environ.get("PNE_FIREBASE_API_KEY", "").strip()
        ) or None
        self.identity_toolkit_url = (
            identity_toolkit_url
            or os.environ.get("PNE_IDENTITY_TOOLKIT_URL", "").strip()
            or DEFAULT_IDENTITY_TOOLKIT_URL
        )
        self.request_timeout = request_timeout

        self._lock = threading.Lock()
        self.firebase_api_key: Optional[str] = self._firebase_api_key_override
        self.init_database_url: Optional[str] = None
        self.project_id: Optional[str] = None

        self.database_url: str = ""
        self.owner_uid: str = ""
        self.host_id: str = ""
        self.key_label: str = ""
        self.id_token: str = ""
        self.token_obtained_at: Optional[float] = None
        self.refresh_after_sec: float = MAX_TOKEN_AGE_SEC

    def _http_json(
        self,
        method: str,
        full_url: str,
        *,
        headers: Optional[Dict[str, str]] = None,
        body: Any = None,
        timeout: Optional[float] = None,
    ) -> Tuple[int, Any, str]:
        parsed = urllib.parse.urlsplit(full_url)
        target = parsed.path or "/"
        if parsed.query:
            target = f"{target}?{parsed.query}"

        req_headers: Dict[str, str] = {"Accept": "application/json"}
        if headers:
            req_headers.update(headers)

        payload_bytes: Optional[bytes] = None
        if body is not None:
            payload_bytes = json.dumps(body, ensure_ascii=False, allow_nan=False).encode("utf-8")
            req_headers.setdefault("Content-Type", "application/json; charset=utf-8")
            req_headers["Content-Length"] = str(len(payload_bytes))
        elif method in ("POST", "PUT", "PATCH"):
            req_headers["Content-Length"] = "0"

        conn = _open_http_connection(parsed, timeout=timeout or self.request_timeout)
        try:
            conn.request(method, target, body=payload_bytes, headers=req_headers)
            resp = conn.getresponse()
            raw_text = resp.read().decode("utf-8", errors="replace")
            parsed_body: Any = None
            if raw_text.strip():
                try:
                    parsed_body = json.loads(raw_text)
                except json.JSONDecodeError:
                    parsed_body = None
            return resp.status, parsed_body, raw_text
        except PneValuesError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise PneValuesError(
                redact_secret(f"HTTP {method} {parsed.path} failed: {exc}", self.api_key)
            ) from exc
        finally:
            conn.close()

    def _fetch_firebase_init(self) -> None:
        init_url = f"{self.api_url}/__/firebase/init.json"
        status, parsed_body, raw_text = self._http_json("GET", init_url)
        if status != 200 or not isinstance(parsed_body, dict):
            if self._firebase_api_key_override:
                return
            raise PneValuesError(
                redact_secret(
                    f"Failed to load Firebase init config ({init_url}): HTTP {status} {raw_text.strip()}",
                    self.api_key,
                )
            )
        api_key_val = parsed_body.get("apiKey")
        if isinstance(api_key_val, str) and api_key_val.strip():
            self.firebase_api_key = self._firebase_api_key_override or api_key_val.strip()
        db_url = parsed_body.get("databaseURL")
        if isinstance(db_url, str) and db_url.strip():
            self.init_database_url = db_url.strip().rstrip("/")
        proj_id = parsed_body.get("projectId")
        if isinstance(proj_id, str) and proj_id.strip():
            self.project_id = proj_id.strip()

    def _mint_session_and_id_token(self) -> None:
        if not self.firebase_api_key:
            self._fetch_firebase_init()
        if not self.firebase_api_key:
            raise PneValuesError("Firebase Web apiKey is missing from /__/firebase/init.json.")

        # Step B: Exchange PNE_API_KEY for Firebase customToken + owner/host metadata
        session_url = f"{self.api_url}/api/v1/values/session"
        status, sess_data, raw_text = self._http_json(
            "POST",
            session_url,
            headers={"Authorization": f"Bearer {self.api_key}"},
            body={},
        )
        if status in (401, 403):
            raise PneAuthError(
                redact_secret(
                    f"PNE session authentication rejected (HTTP {status}): {raw_text.strip() or 'unauthorized'}",
                    self.api_key,
                )
            )
        if status != 200 or not isinstance(sess_data, dict) or not sess_data.get("ok"):
            raise PneValuesError(
                redact_secret(
                    f"Failed to create values session (HTTP {status}): {raw_text.strip()}",
                    self.api_key,
                )
            )

        custom_token = sess_data.get("customToken")
        owner_uid = sess_data.get("ownerUid")
        host_id = sess_data.get("hostId")
        if not isinstance(custom_token, str) or not custom_token:
            raise PneAuthError("Values session response is missing customToken.")
        if not isinstance(owner_uid, str) or not owner_uid:
            raise PneAuthError("Values session response is missing ownerUid.")
        if not isinstance(host_id, str) or not host_id:
            raise PneAuthError("Values session response is missing hostId.")

        db_url = (
            (sess_data.get("databaseURL") or "")
            or (self.init_database_url or "")
            or (f"https://{self.project_id}-default-rtdb.firebaseio.com" if self.project_id else "")
        ).strip().rstrip("/")
        if not db_url:
            raise PneValuesError("Unable to determine Firebase RTDB databaseURL.")

        # Step C: Exchange customToken for Firebase idToken
        itk_sep = "&" if "?" in self.identity_toolkit_url else "?"
        exchange_url = (
            f"{self.identity_toolkit_url}{itk_sep}"
            f"{urllib.parse.urlencode({'key': self.firebase_api_key})}"
        )
        ex_status, ex_data, ex_raw = self._http_json(
            "POST",
            exchange_url,
            body={"token": custom_token, "returnSecureToken": True},
        )
        if ex_status in (400, 401, 403):
            raise PneAuthError(
                redact_secret(
                    f"Firebase customToken exchange failed (HTTP {ex_status}): {ex_raw.strip()}",
                    self.api_key,
                )
            )
        if ex_status != 200 or not isinstance(ex_data, dict) or not ex_data.get("idToken"):
            raise PneValuesError(
                redact_secret(
                    f"Unexpected Firebase token exchange response (HTTP {ex_status}): {ex_raw.strip()}",
                    self.api_key,
                )
            )

        expires_raw = ex_data.get("expiresIn", 3600)
        try:
            expires_sec = float(expires_raw)
        except (TypeError, ValueError):
            expires_sec = 3600.0

        self.database_url = db_url
        self.owner_uid = owner_uid
        self.host_id = host_id
        self.key_label = str(sess_data.get("keyLabel") or "")
        self.id_token = str(ex_data["idToken"])
        self.token_obtained_at = time.monotonic()
        self.refresh_after_sec = (
            min(MAX_TOKEN_AGE_SEC, max(1.0, expires_sec - 300.0))
            if expires_sec > 600.0
            else max(1.0, expires_sec * 0.8)
        )

    def needs_refresh(self) -> bool:
        """Return True if no idToken is held or it is approaching expiration."""
        if not self.id_token or self.token_obtained_at is None:
            return True
        return (time.monotonic() - self.token_obtained_at) >= self.refresh_after_sec

    def ensure_authenticated(self, force_refresh: bool = False) -> str:
        """Return a valid Firebase idToken, refreshing via Step B + Step C when needed."""
        with self._lock:
            if force_refresh or self.needs_refresh():
                self._mint_session_and_id_token()
            return self.id_token

    def request_rtdb(
        self,
        method: str,
        path: str,
        body: Any = None,
        *,
        timeout: Optional[float] = None,
    ) -> Any:
        """Send an authenticated JSON request to Firebase RTDB, refreshing once on 401."""
        clean_path = path if path.startswith("/") else f"/{path}"
        for attempt in range(2):
            id_token = self.ensure_authenticated(force_refresh=(attempt == 1))
            parsed_db = urllib.parse.urlsplit(self.database_url)
            req_path = _build_url_path(parsed_db.path, f"{clean_path}.json", {"auth": id_token})
            target_url = urllib.parse.urlunsplit(
                (parsed_db.scheme, parsed_db.netloc, req_path.split("?", 1)[0], req_path.split("?", 1)[1], "")
            )
            status, parsed_body, raw_text = self._http_json(
                method,
                target_url,
                body=body,
                timeout=timeout,
            )
            if status == 401 and attempt == 0:
                continue
            if status in (401, 403):
                raise PneAuthError(
                    redact_secret(
                        f"RTDB {method} {clean_path} denied (HTTP {status}): {raw_text.strip()}",
                        self.api_key,
                    )
                )
            if status < 200 or status >= 300:
                raise PneValuesError(
                    redact_secret(
                        f"RTDB {method} {clean_path} failed (HTTP {status}): {raw_text.strip()}",
                        self.api_key,
                    )
                )
            return parsed_body
        raise PneAuthError("RTDB request failed after token refresh.")

    def open_sse_stream(
        self,
        path: str,
        *,
        socket_timeout: float = DEFAULT_SSE_SOCKET_TIMEOUT_SEC,
    ) -> RtdbSseStream:
        """Open an authenticated SSE stream on an RTDB path, refreshing once on 401."""
        for attempt in range(2):
            id_token = self.ensure_authenticated(force_refresh=(attempt == 1))
            stream = RtdbSseStream(
                self.database_url,
                path,
                id_token,
                socket_timeout=socket_timeout,
                secret_to_redact=self.api_key,
            )
            try:
                stream.connect()
                return stream
            except PneAuthError:
                stream.close()
                if attempt == 0:
                    continue
                raise
        raise PneAuthError("Unable to open RTDB SSE stream.")


def _set_nested_value(root: Dict[str, Any], parts: List[str], value: Any) -> None:
    """Set or delete a nested key inside a dict tree."""
    if not parts:
        return
    curr: Dict[str, Any] = root
    for segment in parts[:-1]:
        child = curr.get(segment)
        if not isinstance(child, dict):
            if value is None:
                return
            child = {}
            curr[segment] = child
        curr = child
    last = parts[-1]
    if value is None:
        curr.pop(last, None)
    else:
        curr[last] = copy.deepcopy(value)


def _apply_rtdb_sse_event(
    state: Dict[str, Any],
    event_type: str,
    payload: Any,
) -> Dict[str, Any]:
    """Apply a Firebase RTDB SSE put/patch event to an in-memory state dictionary."""
    if not isinstance(payload, dict):
        return state
    path = str(payload.get("path") or "/")
    data = payload.get("data")
    base_parts = [p for p in path.split("/") if p]

    if event_type == "put":
        if not base_parts:
            return copy.deepcopy(data) if isinstance(data, dict) else {}
        _set_nested_value(state, base_parts, data)
        return state

    if event_type == "patch":
        if isinstance(data, dict):
            for rel_key, val in data.items():
                rel_parts = [p for p in str(rel_key).split("/") if p]
                sub_parts = base_parts + rel_parts
                if not sub_parts:
                    if isinstance(val, dict):
                        state = copy.deepcopy(val)
                else:
                    _set_nested_value(state, sub_parts, val)
        return state

    return state


class PneHostProvider:
    """Zero-polling RTDB telemetry host responder with local-RAM delta sync."""

    def __init__(
        self,
        name: str,
        *,
        response_time: str = "relaxed",
        metrics: Optional[List[Dict[str, Any]]] = None,
        session: Optional[PneRtdbSession] = None,
        api_url: Optional[str] = None,
        api_key: Optional[str] = None,
        firebase_api_key: Optional[str] = None,
        identity_toolkit_url: Optional[str] = None,
        min_interval_sec: Optional[float] = None,
    ) -> None:
        if not isinstance(name, str) or not name.strip() or len(name.strip()) > MAX_NAME_CHARS:
            raise PneValidationError(f"Host name must be 1..{MAX_NAME_CHARS} characters.")
        if response_time not in RESPONSE_TIME_INTERVALS:
            allowed = ", ".join(RESPONSE_TIME_INTERVALS.keys())
            raise PneValidationError(f"response_time must be one of: {allowed}")

        self.name = name.strip()
        self.response_time = response_time
        self._min_interval_override = min_interval_sec
        self.metrics: List[Dict[str, Any]] = (
            [_validate_metric_descriptor(m) for m in metrics] if metrics is not None else []
        )
        self.session = session or PneRtdbSession(
            api_url=api_url,
            api_key=api_key,
            firebase_api_key=firebase_api_key,
            identity_toolkit_url=identity_toolkit_url,
        )

        self.registered = False
        self.session_nonce = ""
        self._last_sent: Dict[str, Dict[str, Any]] = {}
        self._has_pushed_initial = False
        self._last_send_monotonic: Optional[float] = None
        self._last_handled_request_id: Optional[str] = None

    def _effective_interval(self) -> float:
        if self._min_interval_override is not None:
            return max(0.0, float(self._min_interval_override))
        return RESPONSE_TIME_INTERVALS[self.response_time]

    def register(self, initial_metrics: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
        """Register or refresh this host in /users/{ownerUid}/hostsIndex/{hostId}."""
        self.session.ensure_authenticated()
        self.session_nonce = uuid.uuid4().hex[:16]
        self._last_sent = {}
        self._has_pushed_initial = False
        self._last_send_monotonic = None
        self._last_handled_request_id = None

        if initial_metrics is not None:
            self.metrics = [_validate_metric_descriptor(m) for m in initial_metrics]

        now_ms = int(time.time() * 1000)
        doc: Dict[str, Any] = {
            "hostId": self.session.host_id,
            "name": self.name,
            "responseTime": self.response_time,
            "metrics": copy.deepcopy(self.metrics),
            "sessionNonce": self.session_nonce,
            "registeredAt": now_ms,
            "updatedAt": now_ms,
        }
        self.session.request_rtdb(
            "PUT",
            f"/users/{self.session.owner_uid}/hostsIndex/{self.session.host_id}",
            doc,
        )
        self.registered = True
        return doc

    def respond_to_request(
        self,
        request_id: str,
        read_callback: Callable[[], Iterable[Dict[str, Any]]],
        *,
        force_full: bool = False,
        stop_event: Optional[threading.Event] = None,
    ) -> Dict[str, Any]:
        """Read current values, enforce rate cooldown, and push full PUT or delta PATCH."""
        if not isinstance(request_id, str) or not request_id.strip() or len(request_id) > MAX_REQUEST_ID_CHARS:
            raise PneValidationError(f"request_id must be 1..{MAX_REQUEST_ID_CHARS} characters.")
        if not self.registered:
            self.register()

        min_interval = self._effective_interval()
        if self._last_send_monotonic is not None and min_interval > 0:
            elapsed = time.monotonic() - self._last_send_monotonic
            remaining = min_interval - elapsed
            if remaining > 0:
                if stop_event is not None:
                    if stop_event.wait(remaining):
                        raise PneValuesError("Host stopped during rate-limit cooldown.")
                else:
                    time.sleep(remaining)

        raw_items = read_callback()
        if isinstance(raw_items, (str, bytes, dict)):
            raise PneValidationError("read_callback() must return a sequence of value dicts.")

        current_map: Dict[str, Dict[str, Any]] = {}
        for idx, raw_item in enumerate(list(raw_items)):
            item = validate_value_item(raw_item)
            if "order" not in item:
                item["order"] = idx
            metric_key = encode_metric_key(item["name"])
            if metric_key in current_map:
                raise PneValidationError(
                    f"Duplicate metric name '{item['name']}' in the same reading."
                )
            current_map[metric_key] = item

        now_ms = int(time.time() * 1000)
        state_path = f"/users/{self.session.owner_uid}/hostStates/{self.session.host_id}"

        if not self._has_pushed_initial or force_full:
            response_meta = {
                "requestId": request_id,
                "respondedAt": now_ms,
                "changedCount": len(current_map),
                "totalCount": len(current_map),
                "sessionNonce": self.session_nonce,
            }
            payload = {
                "values": current_map,
                "responseMeta": response_meta,
            }
            self.session.request_rtdb("PUT", state_path, payload)
            self._has_pushed_initial = True
            self._last_sent = copy.deepcopy(current_map)
        else:
            changed_keys = [k for k, v in current_map.items() if self._last_sent.get(k) != v]
            removed_keys = [k for k in self._last_sent if k not in current_map]
            patch_body: Dict[str, Any] = {}
            for k in changed_keys:
                patch_body[f"values/{k}"] = current_map[k]
            for k in removed_keys:
                patch_body[f"values/{k}"] = None
            response_meta = {
                "requestId": request_id,
                "respondedAt": now_ms,
                "changedCount": len(changed_keys) + len(removed_keys),
                "totalCount": len(current_map),
                "sessionNonce": self.session_nonce,
            }
            patch_body["responseMeta"] = response_meta
            self.session.request_rtdb("PATCH", state_path, patch_body)
            self._last_sent = copy.deepcopy(current_map)

        self._last_send_monotonic = time.monotonic()
        self._last_handled_request_id = request_id
        return response_meta

    def serve_forever(
        self,
        read_callback: Callable[[], Iterable[Dict[str, Any]]],
        *,
        stop_event: Optional[threading.Event] = None,
        max_requests: Optional[int] = None,
    ) -> None:
        """Listen on hostRequests SSE stream and answer requests with local-RAM delta sync."""
        if not self.registered:
            self.register()

        internal_stop = threading.Event()
        cond = threading.Condition()
        pending_request: Optional[Tuple[str, bool]] = None
        handled_count = 0
        worker_error: List[BaseException] = []
        active_stream_lock = threading.Lock()
        active_stream: List[Optional[RtdbSseStream]] = [None]

        def should_stop() -> bool:
            return internal_stop.is_set() or (stop_event is not None and stop_event.is_set())

        def close_active_stream() -> None:
            with active_stream_lock:
                st = active_stream[0]
            if st is not None:
                st.abort()

        def stop_watcher() -> None:
            if stop_event is None:
                return
            while not internal_stop.is_set():
                if stop_event.wait(0.1):
                    internal_stop.set()
                    with cond:
                        cond.notify_all()
                    close_active_stream()
                    return

        def worker_loop() -> None:
            nonlocal pending_request, handled_count
            try:
                while not should_stop():
                    with cond:
                        while pending_request is None and not should_stop():
                            cond.wait(timeout=0.5)
                        if should_stop():
                            return

                        # Coalesce multiple requests arriving during cooldown
                        while not should_stop():
                            if self._last_send_monotonic is None:
                                break
                            min_interval = self._effective_interval()
                            remaining = min_interval - (time.monotonic() - self._last_send_monotonic)
                            if remaining <= 0:
                                break
                            cond.wait(timeout=remaining)
                        if should_stop() or pending_request is None:
                            return
                        req_id, force_full = pending_request
                        pending_request = None

                    if req_id == self._last_handled_request_id:
                        continue

                    self.respond_to_request(
                        req_id,
                        read_callback,
                        force_full=force_full,
                        stop_event=stop_event,
                    )
                    handled_count += 1
                    if max_requests is not None and handled_count >= max_requests:
                        internal_stop.set()
                        close_active_stream()
                        return
            except BaseException as exc:  # noqa: BLE001
                if not should_stop():
                    worker_error.append(exc)
                    internal_stop.set()
                    close_active_stream()

        watcher_thread: Optional[threading.Thread] = None
        if stop_event is not None:
            watcher_thread = threading.Thread(target=stop_watcher, daemon=True)
            watcher_thread.start()

        worker_thread = threading.Thread(target=worker_loop, daemon=True)
        worker_thread.start()

        req_path = f"/users/{self.session.owner_uid}/hostRequests/{self.session.host_id}"

        try:
            while not should_stop():
                force_refresh = self.session.needs_refresh()
                if force_refresh:
                    self.session.ensure_authenticated(force_refresh=True)

                stream = self.session.open_sse_stream(
                    req_path,
                    socket_timeout=DEFAULT_SSE_SOCKET_TIMEOUT_SEC,
                )
                with active_stream_lock:
                    active_stream[0] = stream

                req_state: Dict[str, Any] = {}
                is_first_event = True

                try:
                    while not should_stop():
                        try:
                            event = stream.read_event()
                        except (TimeoutError, socket.timeout, OSError):
                            break

                        if event is None:
                            break

                        evt_type, evt_data = event
                        if evt_type == "keep-alive":
                            if self.session.needs_refresh():
                                break
                            continue
                        if evt_type == "auth_revoked":
                            self.session.ensure_authenticated(force_refresh=True)
                            break
                        if evt_type == "cancel":
                            raise PneAuthError("RTDB SSE stream cancelled by server.")
                        if evt_type not in ("put", "patch"):
                            continue

                        req_state = _apply_rtdb_sse_event(req_state, evt_type, evt_data)
                        req_id = req_state.get("requestId")
                        requested_at = req_state.get("requestedAt")
                        need_full = bool(req_state.get("needFull", False))

                        accept = False
                        if isinstance(req_id, str) and req_id.strip():
                            if is_first_event:
                                now_ms = int(time.time() * 1000)
                                if (
                                    req_id != self._last_handled_request_id
                                    and isinstance(requested_at, (int, float))
                                    and abs(now_ms - requested_at) <= INITIAL_STALE_REQUEST_WINDOW_MS
                                ):
                                    accept = True
                            elif req_id != self._last_handled_request_id:
                                accept = True

                        is_first_event = False
                        if accept:
                            with cond:
                                prev_force = pending_request[1] if pending_request else False
                                pending_request = (req_id, prev_force or need_full)
                                cond.notify_all()
                finally:
                    with active_stream_lock:
                        active_stream[0] = None
                    stream.close()
        finally:
            internal_stop.set()
            with cond:
                cond.notify_all()
            worker_thread.join(timeout=2.0)
            if watcher_thread is not None:
                watcher_thread.join(timeout=1.0)

        if worker_error:
            raise worker_error[0]


class PneValuesClient:
    """Zero-polling client for listing hosts and requesting live telemetry readings."""

    def __init__(
        self,
        session: Optional[PneRtdbSession] = None,
        *,
        api_url: Optional[str] = None,
        api_key: Optional[str] = None,
        firebase_api_key: Optional[str] = None,
        identity_toolkit_url: Optional[str] = None,
    ) -> None:
        self.session = session or PneRtdbSession(
            api_url=api_url,
            api_key=api_key,
            firebase_api_key=firebase_api_key,
            identity_toolkit_url=identity_toolkit_url,
        )

    def list_hosts(self) -> List[Dict[str, Any]]:
        """Return registered hosts from /users/{ownerUid}/hostsIndex without reading hostStates."""
        self.session.ensure_authenticated()
        raw = self.session.request_rtdb(
            "GET",
            f"/users/{self.session.owner_uid}/hostsIndex",
        )
        if not raw or not isinstance(raw, dict):
            return []

        hosts: List[Dict[str, Any]] = []
        for host_key, entry in raw.items():
            if not isinstance(entry, dict):
                continue
            item = copy.deepcopy(entry)
            item.setdefault("hostId", host_key)
            hosts.append(item)

        hosts.sort(key=lambda h: (str(h.get("name", "")).lower(), str(h.get("hostId", ""))))
        return hosts

    def _resolve_host(self, host_id_or_name: str) -> Dict[str, Any]:
        target = (host_id_or_name or "").strip()
        if not target:
            raise PneValidationError("Host identifier or name must be non-empty.")

        hosts = self.list_hosts()
        for host in hosts:
            if host.get("hostId") == target:
                return host

        target_lower = target.lower()
        for host in hosts:
            if str(host.get("name", "")).strip().lower() == target_lower:
                return host

        raise PneHostNotFoundError(f"Host '{host_id_or_name}' not found.")

    def request_values(
        self,
        host_id_or_name: str,
        *,
        timeout_sec: float = DEFAULT_TIMEOUT_SEC,
    ) -> Dict[str, Any]:
        """Send a single hostRequest and wait via SSE for matching hostStates responseMeta."""
        if timeout_sec <= 0 or not math.isfinite(timeout_sec):
            raise PneValidationError("timeout_sec must be a positive finite number.")

        host_meta = self._resolve_host(host_id_or_name)
        host_id = str(host_meta["hostId"])
        request_id = f"req_{uuid.uuid4().hex[:16]}"
        requested_at_ms = int(time.time() * 1000)

        state_path = f"/users/{self.session.owner_uid}/hostStates/{host_id}"
        req_path = f"/users/{self.session.owner_uid}/hostRequests/{host_id}"
        deadline = time.monotonic() + timeout_sec

        stream = self.session.open_sse_stream(state_path, socket_timeout=timeout_sec)
        merged_state: Dict[str, Any] = {}
        try:
            # Send exactly ONE request write after SSE subscription is live
            self.session.request_rtdb(
                "PUT",
                req_path,
                {
                    "requestId": request_id,
                    "requestedAt": requested_at_ms,
                },
                timeout=max(0.5, deadline - time.monotonic()),
            )

            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise PneTimeoutError(
                        f"Host '{host_meta.get('name', host_id)}' ({host_id}) "
                        f"did not respond within {timeout_sec:.1f}s."
                    )

                stream.set_timeout(remaining)
                try:
                    event = stream.read_event()
                except (TimeoutError, socket.timeout) as exc:
                    raise PneTimeoutError(
                        f"Host '{host_meta.get('name', host_id)}' ({host_id}) "
                        f"did not respond within {timeout_sec:.1f}s."
                    ) from exc

                if event is None:
                    raise PneTimeoutError(
                        f"Host '{host_meta.get('name', host_id)}' ({host_id}) "
                        f"did not respond within {timeout_sec:.1f}s."
                    )

                evt_type, evt_data = event
                if evt_type == "keep-alive":
                    continue
                if evt_type == "auth_revoked":
                    self.session.ensure_authenticated(force_refresh=True)
                    stream.close()
                    rem = deadline - time.monotonic()
                    if rem <= 0:
                        raise PneTimeoutError(
                            f"Host '{host_meta.get('name', host_id)}' ({host_id}) "
                            f"did not respond within {timeout_sec:.1f}s."
                        )
                    stream = self.session.open_sse_stream(state_path, socket_timeout=rem)
                    merged_state = {}
                    continue
                if evt_type == "cancel":
                    raise PneAuthError("RTDB SSE stream cancelled by server.")
                if evt_type not in ("put", "patch"):
                    continue

                merged_state = _apply_rtdb_sse_event(merged_state, evt_type, evt_data)
                response_meta = merged_state.get("responseMeta")
                if isinstance(response_meta, dict) and response_meta.get("requestId") == request_id:
                    raw_values = merged_state.get("values")
                    items: List[Dict[str, Any]] = []
                    if isinstance(raw_values, dict):
                        items = [v for v in raw_values.values() if isinstance(v, dict)]

                    items.sort(
                        key=lambda it: (
                            it.get("order", 999999)
                            if isinstance(it.get("order"), (int, float))
                            else 999999,
                            str(it.get("name", "")),
                        )
                    )
                    ordered_values: List[Dict[str, Any]] = []
                    for item in items:
                        clean_item = copy.deepcopy(item)
                        clean_item.pop("order", None)
                        ordered_values.append(clean_item)

                    return {
                        "ok": True,
                        "host": host_meta,
                        "responseMeta": copy.deepcopy(response_meta),
                        "values": ordered_values,
                    }
        finally:
            stream.close()
