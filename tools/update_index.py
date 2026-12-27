#!/usr/bin/env python3
"""Validates every map in index.json against the Barnex firmware's register-map
schema, recomputes each entry's sha256, and bumps updated_at.

    tools/update_index.py            # rewrite index.json in place
    tools/update_index.py --check    # CI mode: fail (exit 1) on any mismatch,
                                      # don't write anything

The schema check mirrors the firmware's own map validator closely enough to catch the mistakes
that actually happen when hand-assembling a map from research notes: bad
data_type/byte_order/access strings, duplicate or missing names, addresses
out of range, and — the one specific to this schema's SunSpec support —
a scale_register too far from its value register to ever share one 64-register
Modbus request (the firmware rejects that outright, not as a warning). It is NOT a substitute for the firmware's
own validator; a map passing this script should still be smoke-tested against
a real or bench inverter before being trusted in production.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import posixpath
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
INDEX_PATH = ROOT / "index.json"
CHARGERS_INDEX_PATH = ROOT / "chargers" / "index.json"
TUYA_INDEX_PATH = ROOT / "tuya" / "index.json"

VALID_DATA_TYPES = {
    "uint16", "u16", "int16", "i16", "s16",
    "uint32", "u32", "int32", "i32", "s32",
    "float", "float32", "f32",
}
VALID_BYTE_ORDERS = {
    "big_endian", "little_endian", "big_endian_word_swap", "little_endian_word_swap",
    "big", "little", "abcd", "dcba", "cdab", "badc", "word_swap", "byte_swap",
}
VALID_ACCESS = {"read", "write", "read_write", "r", "w", "rw", "readwrite"}
VALID_STATUS = {"verified", "unverified"}
MAX_BLOCK_REGS = 64  # must match the firmware's per-request register cap

# char[N] caps in the firmware's map types —
# BRAND_MAX/MODEL_MAX/PROTO_MAX are the array sizes, so the usable string
# length (what the firmware actually enforces) is cap - 1
# for the NUL terminator. A map that trips these gets silently rejected by
# the real firmware with "field: too long (max N chars)" even though this
# script's exit code was 0 — this happened in practice (2026-09-22: 15 of
# 18 maps in this repo had a model/protocol_version over these limits and
# nobody caught it here first).
BRAND_MAX = 20
MODEL_MAX = 28
PROTO_MAX = 20


def words_for(data_type: str) -> int:
    return 1 if data_type in ("uint16", "u16", "int16", "i16", "s16") else 2


def validate_map(path: Path) -> list[str]:
    """Returns a list of error strings; empty means the map is structurally sound."""
    errors: list[str] = []
    try:
        doc = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError) as e:
        return [f"cannot read/parse: {e}"]

    missing = [key for key in ("brand", "model", "transport", "register_map") if key not in doc]
    if missing:
        return [f"missing top-level '{key}'" for key in missing]  # nothing else is safe to check without these

    for field, cap in (("brand", BRAND_MAX), ("model", MODEL_MAX), ("protocol_version", PROTO_MAX)):
        val = doc.get(field)
        if isinstance(val, str) and len(val) > cap - 1:
            errors.append(f"{field} too long ({len(val)} chars, max {cap - 1} — firmware char[{cap}]): {val!r}")

    transport = doc["transport"]
    if transport.get("type") not in ("tcp", "rtu"):
        errors.append(f"transport.type invalid: {transport.get('type')!r}")
    slave_id = transport.get("slave_id", 1)
    if not (1 <= slave_id <= 247):
        errors.append(f"transport.slave_id out of range: {slave_id}")
    byte_order = transport.get("byte_order", "big_endian")
    if byte_order not in VALID_BYTE_ORDERS:
        errors.append(f"transport.byte_order invalid: {byte_order!r}")

    names: set[str] = set()
    readable = 0
    for i, entry in enumerate(doc.get("register_map", [])):
        name = entry.get("name")
        if not name:
            errors.append(f"[{i}] missing name")
        elif name in names:
            errors.append(f"[{i}] duplicate name {name!r}")
        elif len(name) > 39:
            errors.append(f"[{i}] name too long (>39 chars): {name!r}")
        names.add(name)

        address = entry.get("address")
        if address is None or not (0 <= address <= 65535):
            errors.append(f"[{i}] {name}: bad address {address!r}")

        fc = entry.get("function_code")
        if fc not in (3, 4, 6, 16):
            errors.append(f"[{i}] {name}: bad function_code {fc!r}")

        data_type = entry.get("data_type")
        if data_type not in VALID_DATA_TYPES:
            errors.append(f"[{i}] {name}: bad data_type {data_type!r}")

        access = entry.get("access", "read")
        if access not in VALID_ACCESS:
            errors.append(f"[{i}] {name}: bad access {access!r}")
        is_readable = access in ("read", "read_write", "r", "rw", "readwrite")
        if is_readable:
            readable += 1
            if fc not in (3, 4):
                errors.append(f"[{i}] {name}: readable entry needs function_code 3/4, got {fc!r}")

        entry_bo = entry.get("byte_order")
        if entry_bo is not None and entry_bo not in VALID_BYTE_ORDERS:
            errors.append(f"[{i}] {name}: bad byte_order override {entry_bo!r}")

        scale = entry.get("scale", 1.0)
        if scale == 0:
            errors.append(f"[{i}] {name}: scale is zero")

        min_refresh_s = entry.get("min_refresh_s", 0)
        if not (0 <= min_refresh_s <= 3600):
            errors.append(f"[{i}] {name}: min_refresh_s out of range: {min_refresh_s}")

        sf_addr = entry.get("scale_register")
        if sf_addr is not None and address is not None and data_type in VALID_DATA_TYPES:
            words = words_for(data_type)
            if address <= sf_addr <= address + words - 1:
                errors.append(f"[{i}] {name}: scale_register {sf_addr} overlaps its own address range")
            lo = min(address, sf_addr)
            hi = max(address + words - 1, sf_addr)
            span = hi - lo + 1
            if span > MAX_BLOCK_REGS:
                errors.append(
                    f"[{i}] {name}: scale_register {sf_addr} is {span} registers from address "
                    f"{address} — cannot share one {MAX_BLOCK_REGS}-register Modbus request "
                    f"(the firmware would reject this map at load time)"
                )

    if readable == 0:
        errors.append("no readable entries (every entry is access=\"write\")")

    return errors


def sha256_of(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


# ---------------------------------------------------------------------------
# Charger protocol maps (chargers/index.json, chargers/maps/*.json).
# Mirrors the firmware's charger-map validator and parser closely
# enough to catch hand-authoring mistakes before CI does — NOT a substitute
# for the firmware's own validator, which is the actual security boundary
# (this script has no signature-checking capability at all; see
# tools/sign_map.py for that half).
# ---------------------------------------------------------------------------

# Same blocklist the firmware's charger-map validator uses — keep in sync by
# hand; a mismatch here only means CI catches a bad map later than it could,
# never that the firmware would accept something this script rejects (the
# firmware's own C++ validator is authoritative and re-checks everything
# this script does, independently, at apply time).
CHARGER_BLOCKED_SUBSTRINGS = [
    "kc", "kv", "kcl",
    "evsetype", "typerelay", "groundctrl", "curdesign", "mincurrent", "cmax",
    "suspenderrors", "factoryreset", "systemtime", "timezone",
    "/config", "/configap", "/confighttp", "/init", "/ocppevent",
    # schema 2 additions; the firmware applies the whole list to every path
    # and every body (probe, poll and cmd) regardless of the map's schema
    "disabled", "ground", "ocpp", "designedcurrent", "ssid", "password",
    "firmware", "rfid",
]

CHARGER_SCHEMAS = {1, 2}
CHARGER_CONTENT_TYPES = {"form", "json"}
# char[N] caps in the firmware's map types; usable length is cap - 1
CHARGER_JSON_KEY_MAX = 48     # a JSON key or dotted path
CHARGER_READ_ROOT_MAX = 48    # read_root
CHARGER_BODY_TMPL_MAX = 160   # cmd.* body template (was 64 before schema 2)
CHARGER_READ_BODY_MAX = 384   # detect.probe.body and poll.body


def _blocklisted(text: str) -> str | None:
    low = text.lower()
    for term in CHARGER_BLOCKED_SUBSTRINGS:
        if term in low:
            return term
    return None


def charger_path_allowed(path, read: bool = False) -> str | None:
    """Returns an error string, or None if `path` passes every check
    the firmware's charger-map path check applies. `read=True` for
    detect.probe / auth_check / poll paths, which additionally may not
    mention `mutation`."""
    if not isinstance(path, str) or not path.startswith("/"):
        return f"path must start with '/': {path!r}"
    if "://" in path:
        return f"path must not contain a scheme/host: {path!r}"
    if "\r" in path or "\n" in path:
        return "path must not contain CR/LF"
    if "%" in path:
        return "path must not contain '%' (a percent-escape would decode past the blocklist)"
    if "?" in path or "#" in path:
        return "path must not contain a query string or fragment ('?', '#')"
    term = _blocklisted(path)
    if term:
        return f"path contains blocklisted term {term!r}: {path!r}"
    if read and "mutation" in path.lower():
        return f"read path must not mention 'mutation': {path!r}"
    return None


def _numeric_neighbour(c: str) -> bool:
    return c.isdigit() or c in ".+-eE"


def charger_body_template_ok(body, content_type: str = "form") -> str | None:
    """Mirrors the firmware's cmd body-template check (form and json)."""
    if not isinstance(body, str) or not body:
        return "body template missing/empty"
    if len(body.encode()) > CHARGER_BODY_TMPL_MAX - 1:
        return f"body template over {CHARGER_BODY_TMPL_MAX - 1} bytes"
    if "\r" in body or "\n" in body:
        return "body template must not contain CR/LF"
    term = _blocklisted(body)
    if term:
        return f"body template contains blocklisted term {term!r}"
    count = body.count("{v}")
    if count != 1:
        return f"body template must contain exactly one '{{v}}' (found {count})"
    pos = body.index("{v}")
    if (pos > 0 and _numeric_neighbour(body[pos - 1])) or \
       (pos + 3 < len(body) and _numeric_neighbour(body[pos + 3])):
        return ("'{v}' must not touch a digit, '.', '+', '-', 'e' or 'E' "
                "('1{v}', '{v}0', '-{v}', '{v}e3' would change the number the firmware sends)")
    if content_type == "json":
        try:
            json.loads(body.replace("{v}", "12345", 1))
        except json.JSONDecodeError as e:
            return f"json body template is not valid JSON once {{v}} is substituted: {e}"
    else:
        # No other "{...}" placeholder besides the one {v}.
        rest = body.replace("{v}", "", 1)
        if "{" in rest:
            return "body template must not contain any placeholder other than {v}"
    return None


def charger_read_body_ok(body, content_type: str) -> str | None:
    """Mirrors the firmware's rule for detect.probe.body / poll.body: a static,
    unsigned request that must never be able to carry a write."""
    if not isinstance(body, str):
        return "body must be a string"
    if not body:
        return None
    if content_type != "json":
        return "a probe/poll body is only allowed with content_type \"json\""
    if len(body.encode()) > CHARGER_READ_BODY_MAX - 1:
        return f"body over {CHARGER_READ_BODY_MAX - 1} bytes"
    if "\r" in body or "\n" in body:
        return "body must not contain CR/LF"
    if "{v}" in body:
        return "probe/poll body must be static (no {v})"
    if "\\" in body or "%" in body:
        return "body must not contain '\\' or '%' (escapes would decode past the blocklist)"
    if "mutation" in body.lower():
        return "probe/poll body must not mention 'mutation'"
    term = _blocklisted(body)
    if term:
        return f"body contains blocklisted term {term!r}"
    try:
        json.loads(body)
    except json.JSONDecodeError as e:
        return f"body is not valid JSON: {e}"
    return None


def _json_path_ok(value, where: str, errors: list[str]) -> None:
    if not isinstance(value, str) or not value:
        errors.append(f"{where}: must be a non-empty key or dotted path")
    elif len(value) > CHARGER_JSON_KEY_MAX - 1:
        errors.append(f"{where}: over {CHARGER_JSON_KEY_MAX - 1} chars: {value!r}")


def _content_type(spec: dict, where: str, schema: int, errors: list[str]) -> str:
    ct = spec.get("content_type", "form")
    if ct not in CHARGER_CONTENT_TYPES:
        errors.append(f"{where}.content_type: must be one of {sorted(CHARGER_CONTENT_TYPES)}, got {ct!r}")
    if schema == 1 and "content_type" in spec:
        errors.append(f"{where}.content_type: schema 2 field in a schema 1 map")
    return ct


CHARGER_READ_SLOTS = {"state", "set_a", "meas_a", "volt", "power_w", "session_kwh", "enabled", "temp_c"}
MAX_CHARGER_READ_FIELDS = 32  # firmware cap on read fields
MAX_CHARGER_FILE_BYTES = 8192  # firmware cap on charger map size


# quirks.ramp_down (charger maps and Tuya charger profiles): how a client lowers the set current while
# the car draws. Mirrors the firmware's parseRampDown (RampDown.h); the client alone decides whether a
# cut under the load limit may be stepped at all.
RAMP_STEP_A = (1, 16)
RAMP_GAP_MS = (1000, 60000)
RAMP_URGENT_GAP_MS = (1000, 15000)
RAMP_URGENT_MAX_MS = (1000, 60000)


def ramp_down_errors(rd, where: str) -> list[str]:
    if rd is None:
        return []
    if not isinstance(rd, dict):
        return [f"{where} must be an object"]
    errs: list[str] = []
    bounds = {"step_a": RAMP_STEP_A, "gap_ms": RAMP_GAP_MS, "urgent_step_a": RAMP_STEP_A,
              "urgent_gap_ms": RAMP_URGENT_GAP_MS, "urgent_max_ms": RAMP_URGENT_MAX_MS}
    for k, v in rd.items():
        if k not in bounds:
            errs.append(f"{where}: unknown key {k!r}")
            continue
        lo, hi = bounds[k]
        if isinstance(v, bool) or not isinstance(v, int) or not lo <= v <= hi:
            errs.append(f"{where}.{k} must be an integer {lo}..{hi}")
    if "gap_ms" in rd and "step_a" not in rd:
        errs.append(f"{where}.gap_ms needs step_a")
    if "urgent_step_a" in rd and "urgent_gap_ms" not in rd:
        errs.append(f"{where}.urgent_step_a needs urgent_gap_ms (no default pause under the limit)")
    if ("urgent_gap_ms" in rd or "urgent_max_ms" in rd) and "urgent_step_a" not in rd:
        errs.append(f"{where}.urgent_gap_ms / urgent_max_ms need urgent_step_a")
    return errs


def validate_charger_map(path: Path) -> list[str]:
    """Returns a list of error strings; empty means the map is structurally
    sound per this script's (necessarily partial) mirror of the firmware's
    real C++ validator."""
    errors: list[str] = []
    raw = path.read_bytes()
    if len(raw) == 0 or len(raw) > MAX_CHARGER_FILE_BYTES:
        return [f"file size {len(raw)} bytes out of bounds (1..{MAX_CHARGER_FILE_BYTES})"]
    try:
        doc = json.loads(raw)
    except json.JSONDecodeError as e:
        return [f"cannot parse JSON: {e}"]

    if doc.get("kind") != "charger":
        errors.append(f"'kind' must be \"charger\", got {doc.get('kind')!r}")
    schema = doc.get("schema")
    if schema not in CHARGER_SCHEMAS:
        errors.append(f"unsupported 'schema' {schema!r} (known: {sorted(CHARGER_SCHEMAS)})")
        schema = 1
    for key in ("vendor", "variant"):
        if not doc.get(key):
            errors.append(f"missing/empty top-level '{key}'")

    transport = doc.get("transport") or {}
    if transport.get("type") != "http":
        errors.append(f"transport.type must be \"http\" in v1, got {transport.get('type')!r}")

    # schema 2 fields in a schema 1 map reject the whole map, so one file can
    # never behave differently on firmware that knows only schema 1
    if "read_root" in doc:
        if schema == 1:
            errors.append("read_root: schema 2 field in a schema 1 map")
        root = doc["read_root"]
        if not isinstance(root, str) or not root:
            errors.append("read_root: must be a non-empty dotted path")
        elif len(root) > CHARGER_READ_ROOT_MAX - 1:
            errors.append(f"read_root: over {CHARGER_READ_ROOT_MAX - 1} chars")

    # read requests: detect.probe, auth_check, poll — paths may not mention
    # `mutation`, bodies are static JSON only
    probe = (doc.get("detect") or {}).get("probe") or {}
    if probe.get("path"):
        err = charger_path_allowed(probe["path"], read=True)
        if err:
            errors.append(f"detect.probe.path: {err}")
    if "body" in probe:
        if schema == 1:
            errors.append("detect.probe.body: schema 2 field in a schema 1 map")
        ct = _content_type(probe, "detect.probe", schema, errors)
        err = charger_read_body_ok(probe["body"], ct)
        if err:
            errors.append(f"detect.probe.body: {err}")
    elif "content_type" in probe:
        _content_type(probe, "detect.probe", schema, errors)
    for rule_list in ("all", "none"):
        for i, rule in enumerate((doc.get("detect") or {}).get(rule_list) or []):
            if isinstance(rule, dict) and "json" in rule:
                _json_path_ok(rule["json"], f"detect.{rule_list}[{i}].json", errors)

    auth = doc.get("auth_check") or {}
    if auth.get("path"):
        err = charger_path_allowed(auth["path"], read=True)
        if err:
            errors.append(f"auth_check.path: {err}")

    poll = doc.get("poll") or {}
    if not poll.get("path"):
        errors.append("poll.path is required")
    else:
        err = charger_path_allowed(poll["path"], read=True)
        if err:
            errors.append(f"poll.path: {err}")
    if "body" in poll:
        if schema == 1:
            errors.append("poll.body: schema 2 field in a schema 1 map")
        ct = _content_type(poll, "poll", schema, errors)
        err = charger_read_body_ok(poll["body"], ct)
        if err:
            errors.append(f"poll.body: {err}")
    elif "content_type" in poll:
        _content_type(poll, "poll", schema, errors)

    for group in ("serial", "fw", "model"):
        aliases = (doc.get("ident") or {}).get(group) or []
        for i, alias in enumerate(aliases if isinstance(aliases, list) else [aliases]):
            _json_path_ok(alias, f"ident.{group}[{i}]", errors)

    read = doc.get("read") or {}
    if not read:
        errors.append("'read' must have at least one field")
    field_count = 0
    for slot_name, value in read.items():
        if slot_name not in CHARGER_READ_SLOTS:
            errors.append(f"read.{slot_name}: unknown slot name (expected one of {sorted(CHARGER_READ_SLOTS)})")
            continue
        field_count += 1
        if isinstance(value, dict):
            if not value.get("key"):
                errors.append(f"read.{slot_name}: object form missing 'key'")
            else:
                _json_path_ok(value["key"], f"read.{slot_name}.key", errors)
            scale = value.get("scale", 1.0)
            if scale == 0:
                errors.append(f"read.{slot_name}: scale must not be zero")
        elif isinstance(value, str) and value:
            _json_path_ok(value, f"read.{slot_name}", errors)
        elif isinstance(value, list) and value:
            for i, alias in enumerate(value):
                _json_path_ok(alias, f"read.{slot_name}[{i}]", errors)
        else:
            errors.append(f"read.{slot_name}: must be a string, non-empty array, or object")
    if field_count > MAX_CHARGER_READ_FIELDS:
        errors.append(f"too many read fields ({field_count} > {MAX_CHARGER_READ_FIELDS})")

    cmd = doc.get("cmd") or {}
    for cmd_name in ("set_current", "set_enabled"):
        spec = cmd.get(cmd_name)
        if not spec:
            continue
        if not spec.get("path"):
            errors.append(f"cmd.{cmd_name}.path is required")
        else:
            err = charger_path_allowed(spec["path"])
            if err:
                errors.append(f"cmd.{cmd_name}.path: {err}")
        ct = _content_type(spec, f"cmd.{cmd_name}", schema, errors)
        err = charger_body_template_ok(spec.get("body"), ct)
        if err:
            errors.append(f"cmd.{cmd_name}.body: {err}")
        ok_json = spec.get("ok_json")
        if ok_json is not None:
            if schema == 1:
                errors.append(f"cmd.{cmd_name}.ok_json: schema 2 field in a schema 1 map")
            if not isinstance(ok_json, dict) or "json" not in ok_json \
                    or not ({"exists", "equals"} & set(ok_json)):
                errors.append(f"cmd.{cmd_name}.ok_json: must be "
                              f"{{\"json\": <path>, \"exists\": bool}} or {{\"json\": <path>, \"equals\": v}}")
            else:
                _json_path_ok(ok_json["json"], f"cmd.{cmd_name}.ok_json.json", errors)
        if cmd_name == "set_current":
            rng = spec.get("range")
            if not (isinstance(rng, list) and len(rng) == 2):
                errors.append("cmd.set_current.range must be [min, max]")
            else:
                lo, hi = rng
                if not (isinstance(lo, (int, float)) and isinstance(hi, (int, float))
                        and lo > 0 and hi > 0 and lo <= hi and hi <= 100):
                    errors.append(f"cmd.set_current.range {rng} out of sane bounds (1..100A, min<=max)")
    # Only set_current/set_enabled are ever consumed by the firmware
    # (the firmware knows exactly these two commands) — a stray
    # third key under `cmd` is harmless (never parsed, never acted on) but
    # almost certainly a typo worth flagging here.
    for extra in set(cmd.keys()) - {"set_current", "set_enabled"}:
        errors.append(f"cmd.{extra}: not a recognised action (only set_current/set_enabled exist) — "
                        f"typo? this key will be silently ignored by the firmware")

    quirks = doc.get("quirks")
    if isinstance(quirks, dict):
        # The firmware ignores an invalid ramp_down (every drop at once); reject it here so a map never
        # ships one that silently does nothing.
        errors.extend(ramp_down_errors(quirks.get("ramp_down"), "quirks.ramp_down"))

    return errors


def process_chargers_index(args, problems: list[str]) -> tuple[bool, int]:
    """Same shape as the inverter-maps loop in main() below, kept separate
    because the two index files have different schemas (`maps` vs
    `chargers`, `status` vs `verified`+`sig`) — see chargers/index.json's
    entry shape (id/vendor/variant/rev/file/sha256/sig/verified/label/
    detect_summary). Returns (changed, entry_count)."""
    if not CHARGERS_INDEX_PATH.exists():
        return False, 0
    index = json.loads(CHARGERS_INDEX_PATH.read_text())
    changed = False

    for entry in index.get("chargers", []):
        rel_path = entry.get("file")
        if not rel_path:
            problems.append(f"chargers/index.json entry missing 'file': {entry}")
            continue
        map_path = ROOT / rel_path
        if not map_path.exists():
            problems.append(f"{rel_path}: referenced in chargers/index.json but does not exist")
            continue

        errors = validate_charger_map(map_path)
        if errors:
            problems.append(f"{rel_path}: FAILED charger-map schema validation:")
            problems.extend(f"    - {e}" for e in errors)
            continue

        computed = sha256_of(map_path)
        declared = entry.get("sha256")
        if computed != declared:
            if args.check:
                problems.append(f"{rel_path}: sha256 mismatch — index says {declared}, "
                                f"actual file is {computed} (run without --check to fix)")
            else:
                entry["sha256"] = computed
                changed = True
                print(f"updated sha256 for {rel_path}")

        # sig is NOT recomputed/validated here — this script has no private
        # key and no Monocypher verify capability; an empty 'sig' is valid
        # (an unsigned, necessarily read-only map — the firmware's own
        # validator refuses to apply a `cmd`-bearing map
        # without one, independent of anything this script checks). Use
        # tools/sign_map.py to actually sign a map before publishing one
        # with `cmd` entries.
        doc = json.loads(map_path.read_text())
        # The firmware reads `schema` from the index entry (default 1) and
        # skips entries it does not understand before downloading the file,
        # so the entry must say the same as the map.
        if entry.get("schema", 1) != doc.get("schema", 1):
            problems.append(f"{rel_path}: index 'schema' {entry.get('schema', 1)} differs from "
                            f"the map's 'schema' {doc.get('schema', 1)}")
        has_cmd = bool((doc.get("cmd") or {}).get("set_current") or (doc.get("cmd") or {}).get("set_enabled"))
        if has_cmd and not entry.get("sig"):
            problems.append(
                f"{rel_path}: has cmd entries but index 'sig' is empty — the firmware will refuse "
                f"to apply this map at all (CHG_MAP_REQUIRE_SIG=1 default); run tools/sign_map.py "
                f"before publishing, or ship it read-only (drop 'cmd') until it's ready to sign")

    if not args.check and changed:
        index["updated_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        CHARGERS_INDEX_PATH.write_text(json.dumps(index, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        print(f"wrote {CHARGERS_INDEX_PATH} (updated_at bumped)")

    return changed, len(index.get("chargers", []))


# ---------------------------------------------------------------------------
# Tuya device profiles (tuya/index.json, tuya/profiles/*.json).
# A profile maps a Tuya device's data point (DP) numbers to roles a controller
# understands. The limits below are exact: client software parses these files
# with a strict parser that must agree with this validator on every input.
# See docs/tuya-profiles.md.
# ---------------------------------------------------------------------------

TUYA_MAX_BYTES = 4096
TUYA_ROLES = ("state", "set_a", "enabled", "power_w", "current_a", "voltage_v",
              "session_kwh", "temp_c", "energy_kwh", "set_c", "set_min_c", "set_max_c")
TUYA_RELAY_ONLY_ROLES = ("energy_kwh", "set_c", "set_min_c", "set_max_c")
TUYA_SET_C_KEYS = {"dp", "type", "scale", "step", "min", "max"}
TUYA_SET_C_LIMIT_MIN = -50   # cmd.set_c min/max bounds, degrees Celsius (inclusive)
TUYA_SET_C_LIMIT_MAX = 120
TUYA_SET_C_STEP_TOL = 1e-6   # how far step/scale may be from a whole number
TUYA_TYPES = ("bool", "int", "enum", "str")
TUYA_STATE_VALUES = ("A", "B", "C", "E")
TUYA_TOP_KEYS = {"schema", "id", "rev", "kind", "verified", "label", "match",
                 "limits", "read", "cmd", "quirks"}
TUYA_SCALE_MIN = 1e-3   # a data point's `scale`: positive, within these bounds (inclusive)
TUYA_SCALE_MAX = 1e3
TUYA_SIG_RE = re.compile(r"[0-9a-fA-F]{128}")
TUYA_ID_RE = re.compile(r"[a-z0-9-]{1,32}")
TUYA_PRODUCT_ID_RE = re.compile(r"[0-9A-Za-z]{1,16}")


def _is_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _is_num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def parse_tuya_profile(raw: bytes):
    """Strict JSON parse: rejects NaN/Infinity and duplicate keys.
    Returns (doc, error); exactly one of them is None."""
    def no_dups(pairs):
        d = {}
        for k, v in pairs:
            if k in d:
                raise ValueError(f"duplicate key {k!r}")
            d[k] = v
        return d

    def no_const(name):
        raise ValueError(f"non-finite number {name}")

    try:
        return json.loads(raw.decode("utf-8"), object_pairs_hook=no_dups,
                          parse_constant=no_const), None
    except (ValueError, UnicodeDecodeError) as e:
        return None, f"not valid JSON: {e}"


def _tuya_dp_spec(spec, where: str, errors: list[str], *, allow_scale: bool,
                  allow_map: bool, types=TUYA_TYPES) -> None:
    if not isinstance(spec, dict):
        errors.append(f"{where}: must be an object")
        return
    allowed = {"dp", "type"} | ({"scale"} if allow_scale else set()) | ({"map"} if allow_map else set())
    for k in spec:
        if k not in allowed:
            errors.append(f"{where}: unknown key {k!r}")
    dp = spec.get("dp")
    if not _is_int(dp) or not 1 <= dp <= 255:
        errors.append(f"{where}.dp: must be an integer 1..255")
    if spec.get("type") not in types:
        errors.append(f"{where}.type: must be one of {list(types)}")
    if "scale" in spec and allow_scale:
        sc = spec["scale"]
        if not _is_num(sc):
            errors.append(f"{where}.scale: must be a finite number")
        elif not TUYA_SCALE_MIN <= sc <= TUYA_SCALE_MAX:
            errors.append(f"{where}.scale: must be within {TUYA_SCALE_MIN:g}..{TUYA_SCALE_MAX:g} "
                          f"(positive)")


def _tuya_word_ok(v) -> bool:
    """Enum map keys and cmd on/off words: printable ASCII (0x20..0x7E), 1..23 bytes."""
    return (isinstance(v, str) and 1 <= len(v) <= 23
            and all(0x20 <= ord(c) <= 0x7E for c in v))


def _tuya_enum_word(v, where: str, errors: list[str]) -> None:
    if not _tuya_word_ok(v):
        errors.append(f"{where}: must be 1..23 printable ASCII chars (0x20..0x7E)")


def _same_type_exact(a, b) -> bool:
    """Equality that does not let True == 1 == 1.0 through."""
    if type(a) is not type(b):
        return False
    if isinstance(a, list):
        return len(a) == len(b) and all(_same_type_exact(x, y) for x, y in zip(a, b))
    return a == b


def _has_surrogate(v) -> bool:
    """True if any string value or object key holds a code point in U+D800..U+DFFF
    (a lone UTF-16 surrogate after JSON decoding; a valid pair decodes to one
    non-surrogate code point and is fine)."""
    if isinstance(v, str):
        return any(0xD800 <= ord(c) <= 0xDFFF for c in v)
    if isinstance(v, dict):
        return any(_has_surrogate(k) or _has_surrogate(x) for k, x in v.items())
    if isinstance(v, list):
        return any(_has_surrogate(x) for x in v)
    return False


# A command's declared type must fit what `read` says about the same data
# point: int <-> int, bool <-> bool, enum <-> enum or str.
_TUYA_CMD_READ_TYPES = {"int": ("int",), "bool": ("bool",), "enum": ("enum", "str")}


def _tuya_cmd_vs_read(cmd, read, errors: list[str]) -> None:
    if not isinstance(cmd, dict) or not isinstance(read, dict):
        return
    for k, spec in cmd.items():
        if k not in ("set_a", "enable", "countdown", "set_c") or not isinstance(spec, dict):
            continue
        dp, ctype = spec.get("dp"), spec.get("type")
        if not _is_int(dp) or ctype not in _TUYA_CMD_READ_TYPES:
            continue  # already reported by the per-field checks
        if k == "enable":
            # read.enabled is the state of this very switch: its type must fit
            # cmd.enable even when the data point numbers differ.
            ren = read.get("enabled")
            rtype = ren.get("type") if isinstance(ren, dict) else None
            if rtype in TUYA_TYPES and rtype not in _TUYA_CMD_READ_TYPES[ctype]:
                errors.append(f"cmd.enable: has type {ctype!r} but read.enabled "
                              f"declares {rtype!r}")
        for role, rspec in read.items():
            if k == "enable" and role == "enabled":
                continue  # compared above
            if not isinstance(rspec, dict) or not _is_int(rspec.get("dp")) or rspec["dp"] != dp:
                continue
            rtype = rspec.get("type")
            if rtype in TUYA_TYPES and rtype not in _TUYA_CMD_READ_TYPES[ctype]:
                errors.append(f"cmd.{k}: dp {dp} has type {ctype!r} but read.{role} "
                              f"declares the same dp as {rtype!r}")


def _tuya_set_c(spec, read, enable, countdown, where: str, errors: list[str]) -> None:
    """cmd.set_c: a thermostat setpoint written as an integer of (degrees C / scale)."""
    if not isinstance(spec, dict):
        errors.append(f"{where}: must be an object")
        return
    for kk in spec:
        if kk not in TUYA_SET_C_KEYS:
            errors.append(f"{where}: unknown key {kk!r}")
    dp = spec.get("dp")
    dp_ok = _is_int(dp) and 1 <= dp <= 255
    if not dp_ok:
        errors.append(f"{where}.dp: must be an integer 1..255")
    if spec.get("type") != "int":
        errors.append(f"{where}.type: must be 'int'")
    scale = 1
    scale_ok = True
    if "scale" in spec:
        sc = spec["scale"]
        if not _is_num(sc) or not TUYA_SCALE_MIN <= sc <= TUYA_SCALE_MAX:
            errors.append(f"{where}.scale: must be a number within "
                          f"{TUYA_SCALE_MIN:g}..{TUYA_SCALE_MAX:g}")
            scale_ok = False
        else:
            scale = sc
    lo, hi = spec.get("min"), spec.get("max")
    lims_ok = True
    for name, v in (("min", lo), ("max", hi)):
        if not _is_num(v) or not TUYA_SET_C_LIMIT_MIN <= v <= TUYA_SET_C_LIMIT_MAX:
            errors.append(f"{where}.{name}: must be a number within "
                          f"{TUYA_SET_C_LIMIT_MIN}..{TUYA_SET_C_LIMIT_MAX}")
            lims_ok = False
    if lims_ok and not lo < hi:
        errors.append(f"{where}: min must be less than max")
        lims_ok = False
    if "step" in spec:
        st = spec["step"]
    else:
        st = scale
    if not _is_num(st) or st <= 0:
        errors.append(f"{where}.step: must be a number greater than 0")
    else:
        if scale_ok and abs(st / scale - round(st / scale)) > TUYA_SET_C_STEP_TOL:
            errors.append(f"{where}.step: must be a multiple of scale")
        if lims_ok and st > hi - lo:
            errors.append(f"{where}.step: must not exceed max - min")
    if dp_ok:
        for other, name in ((enable, "cmd.enable"), (countdown, "cmd.countdown")):
            if isinstance(other, dict) and _is_int(other.get("dp")) and other["dp"] == dp:
                errors.append(f"{where}: dp {dp} is the same as {name}'s dp "
                              f"(one frame would carry the data point twice)")
    rs = read.get("set_c") if isinstance(read, dict) else None
    if not isinstance(rs, dict):
        errors.append("read.set_c is required: cmd.set_c needs the setpoint the device reports")
    else:
        if dp_ok and rs.get("dp") != dp:
            errors.append(f"read.set_c: dp must equal {where}.dp ({dp})")
        rsc = rs.get("scale", 1)
        if scale_ok and _is_num(rsc) and rsc != scale:
            errors.append(f"read.set_c: scale must equal {where}.scale ({scale:g})")


def validate_tuya_profile(doc, raw_len: int, draft: bool = False) -> list[str]:
    """Returns a list of errors (empty = valid). `raw_len` is the file size in bytes.
    `draft`: a draft may have an empty `match.product_ids` (a generic profile that
    names no product yet); every other rule is the same."""
    errors: list[str] = []
    if raw_len > TUYA_MAX_BYTES:
        errors.append(f"file is {raw_len} bytes, limit is {TUYA_MAX_BYTES}")
    if not isinstance(doc, dict):
        return errors + ["top level must be an object"]
    if _has_surrogate(doc):
        errors.append("lone UTF-16 surrogate (U+D800..U+DFFF) in a string or key")
    for k in doc:
        if k not in TUYA_TOP_KEYS:
            errors.append(f"unknown top-level key {k!r}")
    if doc.get("schema") != 1 or not _is_int(doc.get("schema")):
        errors.append("schema must be 1")
    pid = doc.get("id")
    if not isinstance(pid, str) or not TUYA_ID_RE.fullmatch(pid):
        errors.append("id must match [a-z0-9-]{1,32}")
    rev = doc.get("rev")
    if not _is_int(rev) or not 1 <= rev <= 65535:
        errors.append("rev must be an integer 1..65535")
    kind = doc.get("kind")
    if kind not in ("charger", "relay"):
        errors.append("kind must be 'charger' or 'relay'")
    if "verified" in doc and not isinstance(doc["verified"], bool):
        errors.append("verified must be a boolean")
    label = doc.get("label")
    if (not isinstance(label, str) or not 1 <= len(label.encode("utf-8", "replace")) <= 64
            or any(ord(c) < 0x20 or ord(c) == 0x7F for c in label)):
        errors.append("label must be 1..64 bytes of UTF-8 with no control characters")

    match = doc.get("match")
    if not isinstance(match, dict) or set(match) != {"product_ids"}:
        errors.append("match must be an object with exactly 'product_ids'")
    else:
        ids = match["product_ids"]
        lo_ids = 0 if draft else 1
        if not isinstance(ids, list) or not lo_ids <= len(ids) <= 8:
            errors.append("match.product_ids must be a list of 1..8 items")
        else:
            for i in ids:
                if not isinstance(i, str) or not TUYA_PRODUCT_ID_RE.fullmatch(i):
                    errors.append(f"match.product_ids: {i!r} must match [0-9A-Za-z]{{1,16}}")

    limits = doc.get("limits")
    if limits is None:
        if kind == "charger":
            errors.append("limits is required for kind 'charger'")
    elif not isinstance(limits, dict) or set(limits) != {"min_a", "max_a", "phases"}:
        errors.append("limits must be an object with exactly min_a, max_a, phases")
    else:
        lo, hi, ph = limits["min_a"], limits["max_a"], limits["phases"]
        if not _is_int(lo) or not 6 <= lo <= 32:
            errors.append("limits.min_a must be an integer 6..32")
        if not _is_int(hi) or not (_is_int(lo) and lo <= hi <= 80):
            errors.append("limits.max_a must be an integer min_a..80")
        if not _is_int(ph) or ph not in (1, 3):
            errors.append("limits.phases must be 1 or 3")

    read = doc.get("read")
    if not isinstance(read, dict):
        errors.append("read must be an object")
    else:
        for role, spec in read.items():
            where = f"read.{role}"
            if role not in TUYA_ROLES:
                errors.append(f"{where}: unknown role")
                continue
            is_state = role == "state"
            if role in TUYA_RELAY_ONLY_ROLES and kind != "relay":
                errors.append(f"{where}: only a 'relay' profile may declare this role")
            _tuya_dp_spec(spec, where, errors, allow_scale=not is_state, allow_map=is_state)
            if is_state and isinstance(spec, dict):
                if spec.get("type") != "enum":
                    errors.append(f"{where}.type: must be 'enum'")
                m = spec.get("map")
                if not isinstance(m, dict) or not 1 <= len(m) <= 12:
                    errors.append(f"{where}.map: must be an object with 1..12 entries")
                else:
                    for k, v in m.items():
                        if not _tuya_word_ok(k):
                            errors.append(f"{where}.map: key {k!r} must be 1..23 printable ASCII chars")
                        if v not in TUYA_STATE_VALUES:
                            errors.append(f"{where}.map[{k!r}]: must be one of {list(TUYA_STATE_VALUES)}")
        if kind == "charger" and "state" not in read:
            errors.append("read.state is required for kind 'charger'")

    cmd = doc.get("cmd")
    if cmd is not None:
        if not isinstance(cmd, dict) or not cmd:
            errors.append("cmd must be a non-empty object")
        else:
            for k, spec in cmd.items():
                where = f"cmd.{k}"
                if k == "set_a":
                    _tuya_dp_spec(spec, where, errors, allow_scale=False, allow_map=False,
                                  types=("int",))
                elif k == "enable":
                    if isinstance(spec, dict) and spec.get("type") == "enum":
                        for kk in spec:
                            if kk not in ("dp", "type", "on", "off"):
                                errors.append(f"{where}: unknown key {kk!r}")
                        dp = spec.get("dp")
                        if not _is_int(dp) or not 1 <= dp <= 255:
                            errors.append(f"{where}.dp: must be an integer 1..255")
                        _tuya_enum_word(spec.get("on"), f"{where}.on", errors)
                        _tuya_enum_word(spec.get("off"), f"{where}.off", errors)
                    else:
                        _tuya_dp_spec(spec, where, errors, allow_scale=False, allow_map=False,
                                      types=("bool", "enum"))
                elif k == "countdown":
                    if kind != "relay":
                        errors.append(f"{where}: only a 'relay' profile may have a countdown")
                    _tuya_dp_spec(spec, where, errors, allow_scale=False, allow_map=False,
                                  types=("int",))
                elif k == "set_c":
                    if kind != "relay":
                        errors.append(f"{where}: only a 'relay' profile may have a setpoint")
                    _tuya_set_c(spec, read, cmd.get("enable"), cmd.get("countdown"),
                                where, errors)
                else:
                    errors.append(f"{where}: unknown command")
            if kind == "charger":
                for need in ("set_a", "enable"):
                    if need not in cmd:
                        errors.append(f"cmd.{need} is required: a charger with commands needs "
                                      f"both cmd.set_a and cmd.enable")
            cd, ed = cmd.get("countdown"), cmd.get("enable")
            if (isinstance(cd, dict) and isinstance(ed, dict) and _is_int(cd.get("dp"))
                    and _is_int(ed.get("dp")) and cd["dp"] == ed["dp"]):
                errors.append(f"cmd.countdown: dp {cd['dp']} is the same as cmd.enable's dp "
                              f"(one frame would carry the data point twice)")
            if kind == "relay":
                if "enable" not in cmd:
                    errors.append("cmd.enable is required: a relay with commands needs it "
                                  "(cmd.countdown alone cannot switch the relay)")
                if not isinstance(read, dict) or "enabled" not in read:
                    errors.append("read.enabled is required: a relay with commands must "
                                  "report its switch state")

    _tuya_cmd_vs_read(doc.get("cmd"), doc.get("read"), errors)

    quirks = doc.get("quirks")
    if quirks is not None:
        if not isinstance(quirks, dict):
            errors.append("quirks must be an object")
        else:
            for k, v in quirks.items():
                if k == "ramp_down":
                    if kind != "charger":
                        errors.append("quirks.ramp_down is for chargers only")
                    errors.extend(ramp_down_errors(v, "quirks.ramp_down"))
                elif k != "reassert_set_a_on_plug":
                    errors.append(f"quirks: unknown key {k!r}")
                elif not isinstance(v, bool):
                    errors.append("quirks.reassert_set_a_on_plug must be a boolean")
    return errors


def process_tuya_index(args, problems: list[str]) -> tuple[bool, int]:
    """Validates tuya/index.json and every profile it lists; refreshes sha256
    unless --check. A profile with `cmd` needs a non-empty `sig` (made with
    tools/sign_map.py); a read-only profile needs none. Returns
    (changed, entry_count)."""
    if not TUYA_INDEX_PATH.exists():
        return False, 0
    try:
        index = json.loads(TUYA_INDEX_PATH.read_text(encoding="utf-8"))
    except (ValueError, UnicodeDecodeError) as e:
        problems.append(f"tuya/index.json: not valid JSON: {e}")
        return False, 0
    if not isinstance(index, dict):
        problems.append("tuya/index.json: must be a JSON object")
        return False, 0
    entries = index.get("profiles", [])
    if not isinstance(entries, list):
        problems.append("tuya/index.json: 'profiles' must be an array")
        return False, 0
    changed = False
    claimed: dict[tuple[str, int], str] = {}

    for i, entry in enumerate(entries):
        if not isinstance(entry, dict):
            problems.append(f"tuya/index.json: profiles[{i}] must be an object, got {entry!r}")
            continue
        rel_path = entry.get("file")
        if not isinstance(rel_path, str):
            rel_path = None
        if not rel_path:
            problems.append(f"tuya/index.json entry missing 'file': {entry}")
            continue
        if posixpath.normpath(rel_path.replace("\\", "/")).startswith(TUYA_DRAFTS_REL + "/"):
            problems.append(f"{rel_path}: a draft must not be listed in tuya/index.json — "
                            f"drafts are unsigned and unpublished; move the file to tuya/profiles/ first")
            continue
        path = ROOT / rel_path
        if not path.exists():
            problems.append(f"{rel_path}: referenced in tuya/index.json but does not exist")
            continue
        raw = path.read_bytes()
        doc, err = parse_tuya_profile(raw)
        errors = [err] if err else validate_tuya_profile(doc, len(raw))
        if errors:
            problems.append(f"{rel_path}: FAILED Tuya profile validation:")
            problems.extend(f"    - {e}" for e in errors)
            continue

        computed = hashlib.sha256(raw).hexdigest()
        declared = entry.get("sha256")
        if computed != declared:
            if args.check:
                problems.append(f"{rel_path}: sha256 mismatch — index says {declared}, "
                                f"actual file is {computed} (run without --check to fix)")
            else:
                entry["sha256"] = computed
                changed = True
                print(f"updated sha256 for {rel_path}")

        for key, file_val in (("id", doc["id"]), ("rev", doc["rev"]), ("kind", doc["kind"]),
                              ("schema", doc["schema"]),
                              ("product_ids", doc["match"]["product_ids"])):
            if not _same_type_exact(entry.get(key), file_val):
                problems.append(f"{rel_path}: index {key!r} {entry.get(key)!r} differs from "
                                f"the profile's {file_val!r}")

        sig = entry.get("sig", "")
        if not isinstance(sig, str):
            problems.append(f"{rel_path}: index 'sig' must be a string")
        elif sig and not TUYA_SIG_RE.fullmatch(sig):
            problems.append(f"{rel_path}: index 'sig' must be empty or exactly 128 hex characters "
                            f"(got {len(sig)} characters)")
        elif "cmd" in doc and not sig:
            problems.append(f"{rel_path}: has cmd but index 'sig' is empty — a profile that can "
                            f"send commands must be signed; run tools/sign_map.py, or ship it "
                            f"read-only (drop 'cmd')")

        for pid in doc["match"]["product_ids"]:
            other = claimed.get((pid, doc["rev"]))
            if other is not None:
                problems.append(f"{rel_path}: product id {pid} is also claimed by {other} "
                                f"with the same rev {doc['rev']}")
            else:
                claimed[(pid, doc["rev"])] = rel_path

    if not args.check and changed:
        index["updated_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        TUYA_INDEX_PATH.write_text(json.dumps(index, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        print(f"wrote {TUYA_INDEX_PATH} (updated_at bumped)")

    return changed, len(entries)


TUYA_DRAFTS_REL = "tuya/drafts"


def check_tuya_draft(path: Path) -> tuple[list[str], dict | None]:
    """Validates one profile file that is not (yet) in the index. Same rules and
    messages as the index path, except that a `cmd` profile needs no signature.
    Returns (errors, index_entry); the entry is what tuya/index.json must contain
    once the file is moved to tuya/profiles/ and signed."""
    try:
        raw = path.read_bytes()
    except OSError as e:
        return [f"cannot read file: {e}"], None
    doc, err = parse_tuya_profile(raw)
    errors = [err] if err else validate_tuya_profile(doc, len(raw), draft=True)
    if not err and isinstance(doc, dict) and doc.get("verified") is True:
        errors.append("a draft is never verified: set \"verified\" to false "
                      "(verification is recorded only after a bench test of the published profile)")
    if errors:
        return errors, None
    entry = {
        "id": doc["id"], "rev": doc["rev"], "kind": doc["kind"], "schema": doc["schema"],
        "file": f"tuya/profiles/{path.name}",
        "sha256": hashlib.sha256(raw).hexdigest(),
        "sig": "",
        "verified": doc.get("verified", False),
        "product_ids": doc["match"]["product_ids"],
        "label": doc["label"],
    }
    return [], entry


def process_tuya_drafts(problems: list[str]) -> int:
    """Validates every tuya/drafts/*.json with the draft rules. Returns the count."""
    drafts = sorted((ROOT / "tuya" / "drafts").glob("*.json"))
    for path in drafts:
        errors, _ = check_tuya_draft(path)
        if errors:
            problems.append(f"{path.relative_to(ROOT).as_posix()}: FAILED Tuya profile validation:")
            problems.extend(f"    - {e}" for e in errors)
    return len(drafts)


def draft_main(file_arg: str) -> int:
    path = Path(file_arg)
    errors, entry = check_tuya_draft(path)
    if errors:
        print(f"{file_arg}: FAILED Tuya profile validation:", file=sys.stderr)
        print("\n".join(f"    - {e}" for e in errors), file=sys.stderr)
        return 1
    raw = path.read_bytes()
    has_cmd = "cmd" in json.loads(raw)
    print(f"{file_arg}: valid Tuya profile draft (not checked against the index).")
    print("Once moved to tuya/profiles/, its index entry must contain:")
    print(json.dumps(entry, indent=2, ensure_ascii=False))
    if has_cmd:
        print("\nThis profile has cmd: the maintainer must sign the file (see docs/tuya-profiles.md) "
              "and put the 128-hex-character signature in \"sig\" before it is listed; "
              "an unsigned cmd profile fails --check.")
    else:
        print("\nNo cmd: \"sig\" stays empty.")
    return 0


def process_maps_index(index: dict, args, problems: list[str], root: Path) -> bool:
    """Validate every inverter-map entry in `index["maps"]` against its file
    under `root`, keep `sha256` and `protocol_version` in step with the file
    (generated, never hand-edited) and flag two entries sharing one
    `protocol_version`. Returns whether the index was modified."""
    changed = False
    seen_protocol: dict[str, str] = {}

    for entry in index.get("maps", []):
        rel_path = entry.get("file")
        if not rel_path:
            problems.append(f"index entry missing 'file': {entry}")
            continue
        map_path = root / rel_path
        if not map_path.exists():
            problems.append(f"{rel_path}: referenced in index.json but does not exist")
            continue

        errors = validate_map(map_path)
        if errors:
            problems.append(f"{rel_path}: FAILED schema validation:")
            problems.extend(f"    - {e}" for e in errors)
            continue

        status = entry.get("status")
        if status not in VALID_STATUS:
            problems.append(f"{rel_path}: invalid or missing 'status' ({status!r}), "
                            f"must be one of {sorted(VALID_STATUS)}")

        proto = json.loads(map_path.read_text(encoding="utf-8")).get("protocol_version")
        if not isinstance(proto, str) or not proto:
            problems.append(f"{rel_path}: map file has no protocol_version")
            continue
        if proto in seen_protocol:
            problems.append(f"{rel_path}: duplicate protocol_version {proto} "
                            f"(also {seen_protocol[proto]})")
        else:
            seen_protocol[proto] = rel_path
        if entry.get("protocol_version") != proto:
            if args.check:
                problems.append(f"{rel_path}: protocol_version in index is stale "
                                f"(run without --check)")
            else:
                entry["protocol_version"] = proto
                changed = True
                print(f"updated protocol_version for {rel_path}")

        computed = sha256_of(map_path)
        declared = entry.get("sha256")
        if computed != declared:
            if args.check:
                problems.append(f"{rel_path}: sha256 mismatch — index says {declared}, "
                                f"actual file is {computed} (run without --check to fix)")
            else:
                entry["sha256"] = computed
                changed = True
                print(f"updated sha256 for {rel_path}")
    return changed


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true",
                    help="CI mode: fail on any validation/hash mismatch, write nothing")
    ap.add_argument("--draft", metavar="FILE",
                    help="validate one Tuya profile file that is not in the index (a cmd profile "
                         "needs no signature here), print the index entry it will need, and exit")
    args = ap.parse_args()
    if args.draft:
        return draft_main(args.draft)

    index = json.loads(INDEX_PATH.read_text())
    problems: list[str] = []
    changed = process_maps_index(index, args, problems, ROOT)

    chargers_changed, chargers_count = process_chargers_index(args, problems)
    tuya_changed, tuya_count = process_tuya_index(args, problems)
    process_tuya_drafts(problems)

    if problems:
        print("\n".join(problems), file=sys.stderr)
        print(f"\n{len(problems)} problem(s) found.", file=sys.stderr)
        return 1

    if args.check:
        print(f"OK — {len(index.get('maps', []))} inverter maps + {chargers_count} charger maps "
              f"+ {tuya_count} Tuya profiles validated, all hashes current.")
        return 0

    if changed:
        index["updated_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        INDEX_PATH.write_text(json.dumps(index, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        print(f"wrote {INDEX_PATH} (updated_at bumped)")
    if not changed and not chargers_changed and not tuya_changed:
        print(f"OK — {len(index.get('maps', []))} inverter maps + {chargers_count} charger maps "
              f"+ {tuya_count} Tuya profiles validated, all hashes already current.")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
