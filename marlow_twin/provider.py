"""Stateless, text-only Responses transport for a single authorized Twin proposal."""

from __future__ import annotations

import json
import re
import threading
import time

import httpx


_URL = "https://api.openai.com/v1/responses"
_MODEL = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,191}")
_REQUEST_LIMIT = 192 * 1024
_RESPONSE_LIMIT = 512 * 1024


class ProviderError(RuntimeError):
    """Only fixed local codes may cross the transport boundary."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def _check_schema(node: dict) -> None:
    """Closed subset used by Twin. Never silently drop a schema constraint."""
    if not isinstance(node, dict) or any(
        not isinstance(node.get(key, ""), str) for key in ("title", "description")
    ):
        raise ProviderError("schema")
    kind = node.get("type")
    extra = node.keys() - {"type", "title", "description"}
    if kind == "object":
        props, required = node.get("properties"), node.get("required")
        if (
            extra != {"properties", "required", "additionalProperties"}
            or node["additionalProperties"] is not False
            or not isinstance(props, dict)
            or not isinstance(required, list)
            or not all(isinstance(k, str) for k in required)
            or len(required) != len(props)
            or set(required) != props.keys()
        ):
            raise ProviderError("schema")
        for child in props.values():
            _check_schema(child)
    elif kind == "array" and extra == {"items"}:
        _check_schema(node["items"])
    elif kind == "string" and extra == {"enum"}:
        values = node["enum"]
        if (
            not isinstance(values, list)
            or not values
            or not all(isinstance(v, str) for v in values)
            or len(set(values)) != len(values)
        ):
            raise ProviderError("schema")
    elif kind not in ("string", "boolean") or extra:
        raise ProviderError("schema")


def _matches(node: dict, value: object) -> bool:
    kind = node["type"]
    if kind == "object":
        props = node["properties"]
        return (
            isinstance(value, dict)
            and props.keys() == value.keys()
            and all(_matches(child, value[name]) for name, child in props.items())
        )
    if kind == "array":
        return isinstance(value, list) and all(_matches(node["items"], v) for v in value)
    if kind == "boolean":
        return isinstance(value, bool)
    return isinstance(value, str) and ("enum" not in node or value in node["enum"])


def _unique(pairs: list) -> dict:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError
    return result


def _invalid_constant(_: str) -> None:
    raise ValueError


def _parse(text: str) -> dict:
    try:
        value = json.loads(text, object_pairs_hook=_unique, parse_constant=_invalid_constant)
        if isinstance(value, dict):
            return value
    except (ValueError, RecursionError):
        pass
    raise ProviderError("malformed")


def _encode(data: dict) -> bytes:
    return json.dumps(data, allow_nan=False, ensure_ascii=False, separators=(",", ":")).encode()


def _usage(response: dict) -> dict | None:
    model, usage = response.get("model"), response.get("usage")
    if not isinstance(model, str) or not _MODEL.fullmatch(model) or not isinstance(usage, dict):
        return None
    counts = {k: usage.get(k) for k in ("input_tokens", "output_tokens", "total_tokens")}
    if not all(type(n) is int and 0 <= n < 2**31 for n in counts.values()):
        return None
    return {"model": model, **counts}


def _proposal(response: dict, schema: dict) -> dict:
    if response.get("status") == "incomplete" or response.get("incomplete_details") is not None:
        raise ProviderError("incomplete")
    if response.get("status") != "completed" or response.get("error") is not None:
        raise ProviderError("upstream")

    output = response.get("output")
    if not isinstance(output, list) or not all(isinstance(i, dict) for i in output):
        raise ProviderError("malformed")
    if any(i.get("status", "completed") != "completed" for i in output):
        raise ProviderError("incomplete")
    # Reasoning items may precede the assistant. There are no executable tools.
    items = [i for i in output if i.get("type") != "reasoning"]
    if len(items) != 1 or items[0].get("type") != "message" or items[0].get("role") != "assistant":
        raise ProviderError("malformed")
    if items[0].get("phase") not in (None, "final_answer"):
        raise ProviderError("incomplete")
    parts = items[0].get("content")
    if not isinstance(parts, list) or not all(isinstance(p, dict) for p in parts):
        raise ProviderError("malformed")
    if any(p.get("type") == "refusal" for p in parts):
        raise ProviderError("refusal")
    if (
        len(parts) != 1
        or parts[0].get("type") != "output_text"
        or not isinstance(parts[0].get("text"), str)
    ):
        raise ProviderError("malformed")
    result = _parse(parts[0]["text"])
    if not _matches(schema, result):
        raise ProviderError("output_schema")
    try:
        _encode(result)  # reject lone Unicode surrogates before persistence
    except UnicodeError:
        raise ProviderError("malformed") from None
    return result


class Responses:
    """Run one bounded API-key request per call, with no retries or saved thread."""

    def __init__(
        self,
        model: str,
        api_key: str,
        *,
        timeout: float = 45.0,
        max_output_tokens: int = 4096,
        transport: httpx.BaseTransport | None = None,
    ):
        if (
            not isinstance(model, str)
            or not _MODEL.fullmatch(model)
            or not isinstance(api_key, str)
            or not re.fullmatch(r"[!-~]{1,2048}", api_key)
            or type(timeout) not in (int, float)
            or not 0 < timeout <= 120
            or type(max_output_tokens) is not int
            or not 16 <= max_output_tokens <= 16384
        ):
            raise ProviderError("config")
        self.model = model
        self._api_key = api_key
        self._timeout = timeout
        self._max_output_tokens = max_output_tokens
        self._transport = transport
        self._local = threading.local()

    @property
    def last_usage(self) -> dict | None:
        """Read on the calling thread, including after a refusal or truncation."""
        return getattr(self._local, "usage", None)

    def complete(self, *, instructions: str, payload: dict, schema: dict) -> dict:
        self._local.usage = None
        if not isinstance(instructions, str) or not instructions.strip() or not isinstance(payload, dict):
            raise ProviderError("request")
        if not isinstance(schema, dict) or schema.get("type") != "object":
            raise ProviderError("schema")
        try:
            _check_schema(schema)
            data = _encode({
                "model": self.model,
                "instructions": instructions,
                "input": [{"role": "user", "content": _encode(payload).decode()}],
                "store": False,
                "stream": False,
                "max_output_tokens": self._max_output_tokens,
                "text": {
                    "format": {
                        "type": "json_schema",
                        "name": "twin_proposal",
                        "strict": True,
                        "schema": schema,
                    }
                },
            })
        except (ValueError, TypeError, RecursionError):
            raise ProviderError("request") from None
        if len(data) > _REQUEST_LIMIT:
            raise ProviderError("too_large")
        response = self._post(data)
        self._local.usage = _usage(response)
        return _proposal(response, schema)

    def _post(self, data: bytes) -> dict:
        deadline = time.monotonic() + self._timeout
        # Per-call clients do not forward cookies, inherited proxies or redirects.
        try:
            with (
                httpx.Client(
                    trust_env=False,
                    transport=self._transport,
                    timeout=self._timeout,
                    follow_redirects=False,
                ) as client,
                client.stream(
                    "POST",
                    _URL,
                    content=data,
                    headers={
                        "Authorization": f"Bearer {self._api_key}",
                        "Content-Type": "application/json",
                        "Accept": "application/json",
                        "Accept-Encoding": "identity",
                    },
                ) as response,
            ):
                status = response.status_code
                if status in (401, 403):
                    raise ProviderError("auth")
                if status == 429:
                    raise ProviderError("rate_limit")
                if status != 200:
                    raise ProviderError("upstream" if status >= 500 else "rejected")
                mime = response.headers.get("content-type", "").partition(";")[0].strip().lower()
                encoding = response.headers.get("content-encoding", "identity").strip().lower()
                if mime != "application/json" or encoding != "identity":
                    raise ProviderError("malformed")
                raw = bytearray()
                for chunk in response.iter_bytes():
                    if time.monotonic() > deadline:
                        raise ProviderError("timeout")
                    if len(raw) + len(chunk) > _RESPONSE_LIMIT:
                        raise ProviderError("too_large")
                    raw.extend(chunk)
                if time.monotonic() > deadline:
                    raise ProviderError("timeout")
                return _parse(raw.decode())
        except httpx.TimeoutException:
            code = "timeout"
        except (httpx.HTTPError, httpx.InvalidURL, httpx.StreamError, OSError):
            code = "transport"
        except UnicodeError:
            code = "malformed"
        # No remote bodies, request headers or exception chains in caller logs.
        raise ProviderError(code)
