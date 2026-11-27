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
    else:
        sources = [dict(parse_qsl(body.decode("utf-8", "replace")))]
    return {name: _pick(sources, name) for name in _FIELDS}
