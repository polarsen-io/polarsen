from typing import TextIO

import msgspec

from polarsen_cli.client import PolarsenClient

__all__ = ("run_stdio_bridge",)

_JSONRPC_PARSE_ERROR = -32700
_JSONRPC_TRANSPORT_ERROR = -32000


def _write_line(stdout: TextIO, payload: bytes) -> None:
    stdout.write(payload.decode("utf-8"))
    stdout.write("\n")
    stdout.flush()


def _error_frame(req_id: str | int | None, code: int, message: str) -> bytes:
    return msgspec.json.encode({"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}})


def _extract_id(raw_line: bytes) -> tuple[bool, str | int | None]:
    decoded = msgspec.json.decode(raw_line)
    if not isinstance(decoded, dict) or "id" not in decoded:
        return False, None
    raw_id = decoded["id"]
    if isinstance(raw_id, bool) or not isinstance(raw_id, (str, int, type(None))):
        return True, None
    return True, raw_id


def run_stdio_bridge(client: PolarsenClient, stdin: TextIO, stdout: TextIO) -> None:
    """Bridge newline-delimited JSON-RPC over stdio to Polarsen's stateless Streamable HTTP /mcp endpoint."""
    negotiated_version: str | None = None
    for raw_text in stdin:
        stripped = raw_text.strip()
        if not stripped:
            continue
        raw_bytes = stripped.encode("utf-8")
        try:
            has_id, req_id = _extract_id(raw_bytes)
        except msgspec.DecodeError:
            _write_line(stdout, _error_frame(None, _JSONRPC_PARSE_ERROR, "Invalid JSON-RPC line on stdin"))
            continue

        try:
            status_code, body = client.mcp_post(raw_bytes, protocol_version=negotiated_version)
        except Exception as exc:
            if has_id:
                _write_line(stdout, _error_frame(req_id, _JSONRPC_TRANSPORT_ERROR, f"MCP transport error: {exc}"))
            continue

        if status_code >= 400:
            # Check error status BEFORE empty-body check so empty 503/502 never hangs a pending request.
            try:
                parsed = msgspec.json.decode(body) if body.strip() else None
            except msgspec.DecodeError:
                parsed = None
            if isinstance(parsed, dict) and parsed.get("jsonrpc") == "2.0" and "error" in parsed:
                # Never strand a pending request with id:null when the caller sent a concrete request id.
                if has_id and req_id is not None and parsed.get("id") is None:
                    parsed = {**parsed, "id": req_id}
                _write_line(stdout, msgspec.json.encode(parsed))
            elif has_id:
                detail = body.decode("utf-8", errors="replace").strip() or f"HTTP {status_code}"
                _write_line(stdout, _error_frame(req_id, _JSONRPC_TRANSPORT_ERROR, f"HTTP {status_code}: {detail}"))
            continue

        if status_code == 202 or not body.strip():
            continue

        try:
            parsed = msgspec.json.decode(body)
        except msgspec.DecodeError:
            if has_id:
                _write_line(stdout, _error_frame(req_id, _JSONRPC_TRANSPORT_ERROR, "Invalid JSON response from /mcp"))
            continue
        if isinstance(parsed, dict):
            result_obj = parsed.get("result")
            if isinstance(result_obj, dict) and isinstance(result_obj.get("protocolVersion"), str):
                negotiated_version = result_obj["protocolVersion"]
        _write_line(stdout, msgspec.json.encode(parsed))
