"""Defensive parsing of Duplicati report payloads (JSON or form-encoded).

Field names vary across Duplicati versions, so keys are matched
case/punctuation-insensitively across the `Extra` and `Data` objects of
real reports and the top level of synthetic ones. Callers always store
the raw body.
"""

import json
import re
from urllib.parse import parse_qsl

_FIELDS = {
    "machine": {"machinename"},
    "job": {"backupname"},
    "operation": {"operationname", "mainoperation", "operation"},
    "result": {"parsedresult"},
    "duration": {"duration"},
    "uploaded": {"sizeofuploadedfiles", "bytesuploaded"},
    "examined": {"sizeofexaminedfiles"},
    "versions": {"backuplistcount", "knownfilesets"},
    "message": {"message", "errormessage"},
}


def _norm(key: str) -> str:
    return re.sub(r"[^a-z0-9]", "", key.lower())


_LOG_LEVELS = {"error", "warning", "fatal"}
_LOG_LINE = re.compile(r"^(?:\S+ \S+ [+-]\d+ - )?\[([A-Za-z]+)-[^\]]*\]:\s*")


def _trim(text: str) -> str:
    """Message lines only: stop at the first stack frame."""
    kept = []
    for line in text.splitlines():
        if line.lstrip().startswith("at "):
            break  # shortcut: stop at first stack frame; inner-exception messages are dropped
        kept.append(line.strip())
    return " — ".join(kept)


def _details(obj: dict) -> str:
    """Flatten what went wrong (LogLines, Data.Errors/Warnings, Exception) into one line."""
    parts = []

    def add(text) -> None:
        trimmed = _trim(str(text))
        if trimmed and not any(trimmed in p for p in parts):  # LogLines repeats Exception
            parts.append(trimmed)

    data = obj.get("Data")
    if isinstance(data, dict):
        for key in ("Errors", "Warnings"):
            items = data.get(key)
            if isinstance(items, list):
                for item in items:
                    msg = item.get("Message") if isinstance(item, dict) else item
                    if msg:
                        add(msg)
    for entry in obj.get("LogLines") or []:
        match = _LOG_LINE.match(entry) if isinstance(entry, str) else None
        if match and match.group(1).lower() in _LOG_LEVELS:
            add(_LOG_LINE.sub(r"\1: ", entry))
    exc = obj.get("Exception")
    if isinstance(exc, dict):
        exc = exc.get("Message") or exc.get("message")
    if exc:
        add(exc)
    return "; ".join(parts)[:2000]


def _pick(sources, name):
    wanted = _FIELDS[name]
    for source in sources:
        for key, value in source.items():
            if _norm(str(key)) in wanted and value not in (None, ""):
                return value
    return None


def parse_payload(content_type: str, body: bytes) -> dict:
    """Extract dashboard fields; never raises on unknown payloads."""
    sources = []
    details = ""
    if "json" in (content_type or "").lower():
        try:
            obj = json.loads(body)
        except ValueError:
            obj = None
        if isinstance(obj, dict):
            # Real reports nest template vars in `Extra` and the result in `Data`;
            # synthetic/older shapes keep the fields at the top level.
            for key in ("Extra", "extra", "metadata"):
                if isinstance(obj.get(key), dict):
                    sources.append(obj[key])
            data = obj.get("Data")
            if isinstance(data, dict):
                sources.append(data)
                if isinstance(data.get("BackendStatistics"), dict):
                    sources.append(data["BackendStatistics"])
            sources.append(obj)
            details = _details(obj)
    else:
        sources = [dict(parse_qsl(body.decode("utf-8", "replace")))]
    fields = {name: _pick(sources, name) for name in _FIELDS}
    fields["details"] = details
    return fields
