# -*- coding: utf-8 -*-
"""
Epson firmware-level maintenance core (multi-model).

Clean-room Python port of the protocol stack used by EWR
(RxNaison/Epson-Waste-Reset, Apache-2.0):

  * Model database: EWR's database.json (schema 4) with spec inheritance,
    aliases and IEEE 1284 device-ID matching.
  * Windows USB transport: SetupAPI enumeration of Epson (VID_04B8) device
    interfaces + overlapped ReadFile/WriteFile on usbprint.sys.
  * IEEE 1284.4 (D4) session: EJL enter, Init, GetSocketID("EPSON-CTRL"),
    OpenChannel with negotiated MTU and bidirectional credit accounting.
  * EPSON-CTRL payloads: 'st' status query ('@BDC ST2' reply), factory
    command 0x84 (head cleaning, payload byte(s) per the model's database
    entry), EEPROM reads 0x41 and writes 0x42.
  * ESC/P2 remote-mode print-data jobs: nozzle check (NC), head clean (CH),
    ink charge / power clean (CH with the 0x10 flag).
  * Waste-pad reset lifecycle (port of EWR Session::Reset): preflight read,
    gates, backup, verified EEPROM write session with key retries, commit
    step, read-back verification and alternate-key retry.
  * Status watch loop used after a maintenance command.
"""

from __future__ import annotations

import ctypes
import json
import os
import struct
import sys
import threading
import time
from collections import deque
from ctypes import wintypes
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Tuple

if sys.platform != "win32":
    raise RuntimeError("epson_core requires Windows (usbprint.sys I/O)")

_setupapi = ctypes.WinDLL("setupapi", use_last_error=True)
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

if getattr(sys, "frozen", False):
    # PyInstaller: bundled resources live in _MEIPASS, user files sit next to the exe.
    BASE_DIR = os.path.dirname(os.path.abspath(sys.executable))
    _RESOURCE_DIR = getattr(sys, "_MEIPASS", BASE_DIR)
else:
    BASE_DIR = os.path.dirname(os.path.abspath(__file__))
    _RESOURCE_DIR = BASE_DIR
DATABASE_PATH = os.path.join(_RESOURCE_DIR, "database.json")
if not os.path.exists(DATABASE_PATH):
    DATABASE_PATH = os.path.join(BASE_DIR, "database.json")
BACKUP_DIR = os.path.join(BASE_DIR, "backups")

# ---------------------------------------------------------------------------
# Model database (EWR database.json, schema 4)
# ---------------------------------------------------------------------------


@dataclass
class CounterByte:
    address: int
    mask: int = 0xFF
    weight: int = 1

    def contribution(self, raw: int) -> int:
        m = self.mask
        shift = 0
        while m and not (m & 1):
            m >>= 1
            shift += 1
        return ((raw & self.mask) >> shift) * self.weight


@dataclass
class CounterReading:
    description: str = ""
    value: int = 0
    max_value: int = 0
    complete: bool = False

    @property
    def percent(self) -> Optional[float]:
        if not self.complete or not self.max_value:
            return None
        return self.value * 100.0 / self.max_value


@dataclass
class CounterSpec:
    description: str = ""
    max_value: int = 0
    parts: List[CounterByte] = field(default_factory=list)
    kind: str = ""

    def evaluate(self, values: dict) -> CounterReading:
        total = 0
        complete = bool(self.parts)
        for part in self.parts:
            raw = values.get(part.address)
            if raw is None or raw < 0:
                complete = False
                continue
            total += part.contribution(raw & 0xFF)
        return CounterReading(self.description, total, self.max_value, complete)


@dataclass
class PadGroup:
    description: str = ""
    kind: str = ""
    addresses: List[int] = field(default_factory=list)
    reset_values: List[int] = field(default_factory=list)
    counters: List[CounterSpec] = field(default_factory=list)


@dataclass
class CloseOp:
    address: int
    and_mask: int = 0xFF
    or_mask: int = 0x00

    def apply(self, raw: int) -> int:
        return ((raw & self.and_mask) | self.or_mask) & 0xFF


@dataclass
class InkGroup:
    color: str = ""
    addresses: List[int] = field(default_factory=list)
    reset_values: List[int] = field(default_factory=list)


def pad_kind_from_description(desc: str) -> str:
    if "Platen" in desc or "platen" in desc:
        return "platen"
    if "Main" in desc or "main" in desc or desc == "Waste counter":
        return "main"
    return ""


@dataclass
class PrinterModel:
    name: str
    rkey: int = 0
    rlen: int = 2
    wlen: int = 2
    mem_high: int = 0x7FF
    wkey: bytes = b""
    wkey1: bytes = b""
    pad_groups: List[PadGroup] = field(default_factory=list)
    close_ops: List[CloseOp] = field(default_factory=list)
    ink_groups: List[InkGroup] = field(default_factory=list)
    cleaning: dict = field(default_factory=lambda: {"clean": {}, "black": {}, "color": {}, "charge": {}})
    aliases: List[str] = field(default_factory=list)
    conflict: bool = False
    jig: bool = False

    def read_address_length(self) -> int:
        return 1 if self.rlen == 1 else 2

    def write_address_length(self) -> int:
        return 1 if self.wlen == 1 else 2

    def can_encode_write_address(self, address: int) -> bool:
        return self.write_address_length() == 2 or address <= 0xFF

    def has_resettable_counters(self) -> bool:
        return any(g.addresses for g in self.pad_groups)

    def all_addresses(self) -> List[int]:
        out: List[int] = []
        for g in self.pad_groups:
            out.extend(g.addresses)
        return out

    def all_reset_values(self) -> List[int]:
        out: List[int] = []
        for g in self.pad_groups:
            out.extend(g.reset_values)
        return out

    def writable_reset_pairs(self) -> List[Tuple[int, int]]:
        """(address, reset value) actually written, same order and guards as
        EWR's ctrl::ResetSequence (mem_high + address field width)."""
        addrs = self.all_addresses()
        values = self.all_reset_values()
        pairs: List[Tuple[int, int]] = []
        for i, addr in enumerate(addrs):
            if addr <= self.mem_high and self.can_encode_write_address(addr) and i < len(values):
                pairs.append((addr, values[i]))
        return pairs

    def has_close_ops(self) -> bool:
        return bool(self.close_ops)

    def all_counters(self) -> List[CounterSpec]:
        specs: List[CounterSpec] = []
        for g in self.pad_groups:
            for spec in g.counters:
                if not spec.kind:
                    spec.kind = pad_kind_from_description(spec.description)
                specs.append(spec)
        return specs

    def get_read_addresses(self) -> List[int]:
        """Bytes worth reading: the written ones plus any extra byte a counter
        needs (a nibble shared by two pads is never written on its own)."""
        out: List[int] = []

        def add(addr: int):
            if addr not in out:
                out.append(addr)

        for g in self.pad_groups:
            for addr in g.addresses:
                add(addr)
            for spec in g.counters:
                for part in spec.parts:
                    add(part.address)
        return out

    def has_ink_reset(self) -> bool:
        return any(g.addresses for g in self.ink_groups)

    def ink_addresses(self) -> List[int]:
        out: List[int] = []
        for g in self.ink_groups:
            out.extend(g.addresses)
        return out

    def ink_reset_values(self) -> List[int]:
        out: List[int] = []
        for g in self.ink_groups:
            out.extend(g.reset_values)
        return out


def write_key_from_json(text) -> Optional[bytes]:
    """database.json spells a write keyword one code point per byte
    ("\\u0097&..."): code points above U+00FF are invalid."""
    if not isinstance(text, str):
        return None
    out = bytearray()
    for ch in text:
        cp = ord(ch)
        if cp > 0xFF:
            return None
        out.append(cp)
    return bytes(out)


def _pair_reset_values(owner: dict) -> Tuple[List[int], List[int]]:
    addresses: List[int] = []
    values: List[int] = []
    raw_addrs = owner.get("addresses")
    if isinstance(raw_addrs, list):
        for a in raw_addrs:
            if not isinstance(a, int) or isinstance(a, bool) or not (0 <= a <= 0xFFFF):
                raise ValueError("address out of range")
            addresses.append(a)
    raw_reset = owner.get("reset")
    if isinstance(raw_reset, list):
        for r in raw_reset:
            if not isinstance(r, int) or isinstance(r, bool) or not (0 <= r <= 0xFF):
                raise ValueError("reset value out of range")
            values.append(r)
    if len(values) > len(addresses):
        raise ValueError("more reset values than addresses")
    while len(values) < len(addresses):
        values.append(0)
    return addresses, values


def _level_map(value) -> Dict[str, bytes]:
    out: Dict[str, bytes] = {}
    if not isinstance(value, dict):
        return out
    for key, arr in value.items():
        if not isinstance(arr, list):
            continue
        payload = bytes(b for b in arr if isinstance(b, int) and not isinstance(b, bool) and 0 <= b <= 0xFF)
        if payload:
            out[str(key)] = payload
    return out


def _parse_model(name: str, val: dict) -> Optional[PrinterModel]:
    wkey = write_key_from_json(val.get("wkey", ""))
    wkey1 = write_key_from_json(val.get("wkey1", ""))
    if wkey is None or wkey1 is None:
        return None

    model = PrinterModel(name=name)
    model.rkey = int(val.get("rkey", 0))
    model.rlen = int(val.get("rlen", 2))
    model.wlen = int(val.get("wlen", 2))
    model.mem_high = int(val.get("mem_high", 0x7FF))
    model.conflict = bool(val.get("conflict", False))
    model.jig = val.get("access") == "jig"
    model.wkey = wkey
    model.wkey1 = wkey1

    aliases = val.get("aliases")
    if isinstance(aliases, list):
        model.aliases = [a for a in aliases if isinstance(a, str)]

    pad_groups = val.get("pad_groups")
    if isinstance(pad_groups, list):
        for pg in pad_groups:
            if not isinstance(pg, dict):
                continue
            addresses, resets = _pair_reset_values(pg)
            group = PadGroup(description=str(pg.get("desc", "")), kind=str(pg.get("kind", "")),
                             addresses=addresses, reset_values=resets)
            counters = pg.get("counters")
            if isinstance(counters, list):
                for c in counters:
                    if not isinstance(c, dict):
                        continue
                    spec = CounterSpec(description=str(c.get("desc", group.description)),
                                       max_value=int(c.get("max", 0)))
                    raw_bytes = c.get("bytes")
                    if isinstance(raw_bytes, list):
                        plain_index = 0
                        for b in raw_bytes:
                            if isinstance(b, int) and not isinstance(b, bool):
                                if plain_index > 3:
                                    continue
                                spec.parts.append(CounterByte(b, 0xFF, 1 << (8 * plain_index)))
                                plain_index += 1
                            elif isinstance(b, dict):
                                addr = int(b.get("addr", 0)) & 0xFFFF
                                mask = int(b.get("mask", 255)) & 0xFF
                                weight = int(b.get("weight", 1))
                                if mask != 0:
                                    spec.parts.append(CounterByte(addr, mask, weight))
                    if spec.parts:
                        group.counters.append(spec)
            model.pad_groups.append(group)
    elif isinstance(val.get("addresses"), list):
        addresses, resets = _pair_reset_values(val)
        if addresses:
            model.pad_groups.append(PadGroup(description="Waste counters", kind="",
                                             addresses=addresses, reset_values=resets))

    close = val.get("close")
    if isinstance(close, list):
        for c in close:
            if not isinstance(c, dict):
                continue
            if "addr" not in c:
                raise ValueError("commit step without an address")
            op = CloseOp(int(c["addr"]) & 0xFFFF, int(c.get("and", 255)) & 0xFF, int(c.get("or", 0)) & 0xFF)
            if op.and_mask != 0xFF or op.or_mask != 0x00:
                model.close_ops.append(op)

    ink_groups = val.get("ink_groups")
    if isinstance(ink_groups, list):
        for ig in ink_groups:
            if not isinstance(ig, dict):
                continue
            addresses, resets = _pair_reset_values(ig)
            if addresses:
                model.ink_groups.append(InkGroup(str(ig.get("color", "")), addresses, resets))

    cleaning = val.get("cleaning")
    if isinstance(cleaning, dict):
        for key in ("clean", "black", "color", "charge"):
            if key in cleaning:
                model.cleaning[key] = _level_map(cleaning[key])

    return model


def _ascii_alnum(ch: str) -> bool:
    return ("A" <= ch <= "Z") or ("a" <= ch <= "z") or ("0" <= ch <= "9")


def normalize_model_name(name: str) -> str:
    """Uppercase, collapse punctuation into single spaces, drop the marketing
    noise ("EPSON" prefix, "SERIES" suffix): "EPSON ET-2800 Series" -> "ET 2800"."""
    upper = name.upper()
    collapsed = ""
    last_was_space = True
    for ch in upper:
        if _ascii_alnum(ch):
            collapsed += ch
            last_was_space = False
        elif not last_was_space:
            collapsed += " "
            last_was_space = True
    collapsed = collapsed.strip()
    if collapsed.startswith("EPSON "):
        collapsed = collapsed[len("EPSON "):]
    if len(collapsed) > len(" SERIES") and collapsed.endswith(" SERIES"):
        collapsed = collapsed[:-len(" SERIES")]
    return collapsed.strip()


def _contains_whole_words(haystack: str, needle: str) -> bool:
    return (" " + needle + " ") in (" " + haystack + " ")


def parse_device_id(device_id: str) -> dict:
    info = {"raw": (device_id or "").strip(), "manufacturer": "", "model": "",
            "command_set": "", "description": ""}
    raw = info["raw"]
    pos = 0
    while pos < len(raw):
        sep = raw.find(";", pos)
        if sep == -1:
            sep = len(raw)
        field_text = raw[pos:sep]
        pos = sep + 1
        colon = field_text.find(":")
        if colon == -1:
            continue
        key = field_text[:colon].strip().upper()
        value = field_text[colon + 1:].strip()
        if key in ("MFG", "MANUFACTURER"):
            info["manufacturer"] = value
        elif key in ("MDL", "MODEL"):
            info["model"] = value
        elif key in ("CMD", "COMMAND SET"):
            info["command_set"] = value
        elif key in ("DES", "DESCRIPTION"):
            info["description"] = value
    return info


class ModelDatabase:
    def __init__(self, models: Dict[str, PrinterModel], path: str = ""):
        self.models = models
        self.path = path
        self._by_lower = {name.lower(): name for name in models}

    def __len__(self) -> int:
        return len(self.models)

    def get(self, name: str) -> Optional[PrinterModel]:
        return self.models.get(name)

    def names(self) -> List[str]:
        return sorted(self.models.keys(), key=lambda n: n.lower())

    def match_names(self, mdl_field: str) -> List[str]:
        mdl_norm = normalize_model_name(mdl_field or "")
        if not mdl_norm:
            return []
        ranked = []
        for seq, (name, model) in enumerate(self.models.items()):
            best_tier = 4
            best_len = 0

            def consider(candidate: str, is_alias: bool):
                nonlocal best_tier, best_len
                norm = normalize_model_name(candidate)
                if not norm:
                    return
                if norm == mdl_norm:
                    tier = 1 if is_alias else 0
                elif _contains_whole_words(mdl_norm, norm):
                    tier = 3 if is_alias else 2
                else:
                    return
                if tier < best_tier or (tier == best_tier and len(norm) > best_len):
                    best_tier = tier
                    best_len = len(norm)

            consider(name, False)
            for alias in model.aliases:
                consider(alias, True)
            if best_tier < 4:
                ranked.append((best_tier, -best_len if best_tier >= 2 else 0, seq, name))
        ranked.sort()
        return [r[3] for r in ranked]

    def find(self, text: str) -> Optional[PrinterModel]:
        """Exact name (case-insensitive), then alias / whole-word match."""
        if not text:
            return None
        if text in self.models:
            return self.models[text]
        low = text.strip().lower()
        if low in self._by_lower:
            return self.models[self._by_lower[low]]
        names = self.match_names(text)
        return self.models[names[0]] if names else None


def load_database(path: str = DATABASE_PATH) -> ModelDatabase:
    with open(path, "r", encoding="utf-8") as fh:
        root = json.load(fh)
    if not isinstance(root, dict):
        raise ValueError("database.json root is not an object")
    models_root = root.get("models") if isinstance(root.get("models"), dict) else root
    if models_root is not root and isinstance(root.get("keyless_models"), dict):
        for key, value in root["keyless_models"].items():
            if key not in models_root:
                models_root[key] = value
    specs = root.get("specs") if isinstance(root.get("specs"), dict) else None

    models: Dict[str, PrinterModel] = {}
    for name, raw_val in models_root.items():
        if name in ("specs", "schema_version", "keyless_models"):
            continue
        if not isinstance(raw_val, dict):
            continue
        val = raw_val
        if specs is not None and isinstance(raw_val.get("spec"), str):
            spec = specs.get(raw_val["spec"])
            if isinstance(spec, dict):
                merged = dict(spec)
                merged.update(raw_val)
                merged.pop("spec", None)
                val = merged
        try:
            model = _parse_model(name, val)
        except (ValueError, TypeError):
            model = None
        if model is not None:
            models[name] = model
    return ModelDatabase(models, path)

# ---------------------------------------------------------------------------
# Windows API plumbing
# ---------------------------------------------------------------------------

GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000
FILE_SHARE_READ = 0x00000001
FILE_SHARE_WRITE = 0x00000002
OPEN_EXISTING = 3
FILE_FLAG_OVERLAPPED = 0x40000000
FILE_FLAG_WRITE_THROUGH = 0x80000000
ERROR_IO_PENDING = 997
WAIT_OBJECT_0 = 0
WAIT_TIMEOUT = 258
DIGCF_PRESENT = 0x02
DIGCF_DEVICEINTERFACE = 0x10
IOCTL_USBPRINT_GET_1284_ID = 0x220034
IOCTL_USBPRINT_SOFT_RESET = 0x220040

_INVALID_HANDLE = ctypes.c_void_p(-1).value


class _GUID(ctypes.Structure):
    _fields_ = [("Data1", wintypes.DWORD), ("Data2", wintypes.WORD),
                ("Data3", wintypes.WORD), ("Data4", ctypes.c_ubyte * 8)]

    def __init__(self, d1, d2, d3, d4):
        super().__init__(d1, d2, d3, (ctypes.c_ubyte * 8)(*d4))


class _SP_DEVICE_INTERFACE_DATA(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("InterfaceClassGuid", _GUID),
                ("Flags", wintypes.DWORD), ("Reserved", ctypes.c_void_p)]


class _OVERLAPPED(ctypes.Structure):
    _fields_ = [("Internal", ctypes.c_void_p), ("InternalHigh", ctypes.c_void_p),
                ("Offset", wintypes.DWORD), ("OffsetHigh", wintypes.DWORD),
                ("hEvent", wintypes.HANDLE)]


def _setup_prototypes():
    sa, k32 = _setupapi, _kernel32
    sa.SetupDiGetClassDevsW.argtypes = [ctypes.POINTER(_GUID), wintypes.LPCWSTR, wintypes.HWND, wintypes.DWORD]
    sa.SetupDiGetClassDevsW.restype = ctypes.c_void_p
    sa.SetupDiEnumDeviceInterfaces.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.POINTER(_GUID),
                                               wintypes.DWORD, ctypes.POINTER(_SP_DEVICE_INTERFACE_DATA)]
    sa.SetupDiEnumDeviceInterfaces.restype = wintypes.BOOL
    sa.SetupDiGetDeviceInterfaceDetailW.argtypes = [ctypes.c_void_p, ctypes.POINTER(_SP_DEVICE_INTERFACE_DATA),
                                                    ctypes.c_void_p, wintypes.DWORD,
                                                    ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]
    sa.SetupDiGetDeviceInterfaceDetailW.restype = wintypes.BOOL
    sa.SetupDiDestroyDeviceInfoList.argtypes = [ctypes.c_void_p]
    sa.SetupDiDestroyDeviceInfoList.restype = wintypes.BOOL

    k32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                                wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    k32.CreateFileW.restype = wintypes.HANDLE
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CloseHandle.restype = wintypes.BOOL
    k32.ReadFile.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD,
                             ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(_OVERLAPPED)]
    k32.ReadFile.restype = wintypes.BOOL
    k32.WriteFile.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD,
                              ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(_OVERLAPPED)]
    k32.WriteFile.restype = wintypes.BOOL
    k32.GetOverlappedResult.argtypes = [wintypes.HANDLE, ctypes.POINTER(_OVERLAPPED),
                                        ctypes.POINTER(wintypes.DWORD), wintypes.BOOL]
    k32.GetOverlappedResult.restype = wintypes.BOOL
    k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    k32.WaitForSingleObject.restype = wintypes.DWORD
    k32.CreateEventW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
    k32.CreateEventW.restype = wintypes.HANDLE
    k32.CancelIo.argtypes = [wintypes.HANDLE]
    k32.CancelIo.restype = wintypes.BOOL
    k32.DeviceIoControl.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
                                    ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
                                    ctypes.c_void_p]
    k32.DeviceIoControl.restype = wintypes.BOOL


_setup_prototypes()

# ---------------------------------------------------------------------------
# Device enumeration
# ---------------------------------------------------------------------------

_SCAN_CLASSES = [
    ("USBPRINT", 0, _GUID(0x28d78fad, 0x5a12, 0x11d1, [0xae, 0x5b, 0x00, 0x00, 0xf8, 0x03, 0xa8, 0xc2])),
    ("IMAGE", 10, _GUID(0x6bdd1fc6, 0x810f, 0x11d0, [0xbe, 0xc7, 0x08, 0x00, 0x2b, 0xe2, 0x09, 0x2f])),
    ("USB_DEVICE", 20, _GUID(0xa5cd7fef, 0x35b7, 0x11d0, [0xb4, 0x20, 0x00, 0xc0, 0x4f, 0x79, 0xaa, 0xf1])),
    ("WINUSB", 30, _GUID(0xdee0c8d9, 0xba4e, 0x46c5, [0x9a, 0x2a, 0x7d, 0x35, 0x9e, 0x80, 0xb4, 0xeb])),
]


@dataclass
class Candidate:
    path: str
    class_name: str
    class_priority: int
    mi: int
    pid: str


def enumerate_candidates() -> List[Candidate]:
    out: List[Candidate] = []
    seen = set()
    cb_size = 8 if ctypes.sizeof(ctypes.c_void_p) == 8 else 6
    for name, prio, guid in _SCAN_CLASSES:
        h = _setupapi.SetupDiGetClassDevsW(ctypes.byref(guid), None, None, DIGCF_PRESENT | DIGCF_DEVICEINTERFACE)
        if not h or h == _INVALID_HANDLE:
            continue
        try:
            idx = 0
            while True:
                ifd = _SP_DEVICE_INTERFACE_DATA()
                ifd.cbSize = ctypes.sizeof(_SP_DEVICE_INTERFACE_DATA)
                if not _setupapi.SetupDiEnumDeviceInterfaces(h, None, ctypes.byref(guid), idx, ctypes.byref(ifd)):
                    break
                idx += 1
                required = wintypes.DWORD(0)
                _setupapi.SetupDiGetDeviceInterfaceDetailW(h, ctypes.byref(ifd), None, 0,
                                                           ctypes.byref(required), None)
                if required.value == 0:
                    continue
                buf = ctypes.create_string_buffer(required.value)
                ctypes.cast(buf, ctypes.POINTER(wintypes.DWORD))[0] = cb_size
                if not _setupapi.SetupDiGetDeviceInterfaceDetailW(h, ctypes.byref(ifd), buf,
                                                                  required.value, None, None):
                    continue
                path = ctypes.wstring_at(ctypes.addressof(buf) + 4)
                low = path.lower()
                if "vid_04b8" not in low or path in seen:
                    continue
                seen.add(path)
                mi = -1
                pos = low.find("mi_")
                if pos != -1:
                    try:
                        mi = int(low[pos + 3:pos + 5], 16)
                    except ValueError:
                        mi = -1
                pid = "UNKNOWN"
                pos = low.find("pid_")
                if pos != -1 and pos + 8 <= len(low):
                    pid = low[pos + 4:pos + 8]
                out.append(Candidate(path, name, prio, mi, pid))
        finally:
            _setupapi.SetupDiDestroyDeviceInfoList(h)
    out.sort(key=lambda c: (c.class_priority, c.mi if c.mi >= 0 else 9999))
    return out


def query_device_id(path: str) -> str:
    """IEEE 1284 device ID via IOCTL_USBPRINT_GET_1284_ID (usbprint.sys only)."""
    h = _kernel32.CreateFileW(path, GENERIC_READ | GENERIC_WRITE, FILE_SHARE_READ | FILE_SHARE_WRITE,
                              None, OPEN_EXISTING, 0, None)
    if not h or h == _INVALID_HANDLE:
        return ""
    try:
        buf = ctypes.create_string_buffer(2048)
        n = wintypes.DWORD(0)
        ok = _kernel32.DeviceIoControl(h, IOCTL_USBPRINT_GET_1284_ID, None, 0, buf, 2047,
                                       ctypes.byref(n), None)
        if not ok or n.value == 0:
            return ""
        raw = buf.raw[:n.value]
        # Two-byte big-endian length prefix when the reply still carries it;
        # then printable ASCII only, up to the first NUL (deviceid::ExtractString).
        start = 2 if (len(raw) >= 2 and raw[0] < 0x20) else 0
        out = bytearray()
        for byte in raw[start:]:
            if byte == 0:
                break
            if 0x20 <= byte < 0x7F:
                out.append(byte)
        return out.decode("ascii").strip()
    finally:
        _kernel32.CloseHandle(h)


def usb_soft_reset(timeout_ms: int = 1000) -> bool:
    """USB printer-class SOFT_RESET via usbprint.sys. Re-runs the printer's
    initialization: it leaves plain-status mode and answers D4 again without
    a power cycle."""
    cand = next((c for c in enumerate_candidates() if c.class_name == "USBPRINT"), None)
    if cand is None:
        return False
    h = _kernel32.CreateFileW(cand.path, GENERIC_READ | GENERIC_WRITE,
                              FILE_SHARE_READ | FILE_SHARE_WRITE, None, OPEN_EXISTING, 0, None)
    if not h or h == _INVALID_HANDLE:
        return False
    try:
        buf = ctypes.create_string_buffer(1024)
        n = wintypes.DWORD(0)
        ov = _OVERLAPPED()
        ev = _kernel32.CreateEventW(None, True, False, None)
        ov.hEvent = ev
        ok = bool(_kernel32.DeviceIoControl(h, IOCTL_USBPRINT_SOFT_RESET, None, 0, buf, 1024,
                                            ctypes.byref(n), ctypes.byref(ov)))
        if not ok and ctypes.get_last_error() == ERROR_IO_PENDING:
            if _kernel32.WaitForSingleObject(ev, max(0, timeout_ms)) == WAIT_OBJECT_0:
                ok = bool(_kernel32.GetOverlappedResult(h, ctypes.byref(ov), ctypes.byref(n), False))
            else:
                _kernel32.CancelIo(h)
                rec = wintypes.DWORD(0)
                _kernel32.GetOverlappedResult(h, ctypes.byref(ov), ctypes.byref(rec), True)
                ok = False
        _kernel32.CloseHandle(ev)
        return ok
    finally:
        _kernel32.CloseHandle(h)


# ---------------------------------------------------------------------------
# USB transport (overlapped usbprint.sys I/O)
# ---------------------------------------------------------------------------

class UsbTransport:
    WRITE_TIMEOUT_MS = 2000
    FOLLOW_UP_MS = 250
    POLL_INTERVAL_MS = 10
    MAX_DRAIN_BYTES = 64 * 1024
    MAX_DRAIN_READS = 64
    READ_CHUNK = 256

    SYNC_DATA, SYNC_EMPTY, PENDING_DATA, PENDING_EMPTY, PENDING_TIMEOUT, HARD_FAIL = range(6)

    def __init__(self, handle, log: Optional[Callable[[str], None]] = None):
        self.handle = handle
        self.log = log or (lambda m: None)

    @classmethod
    def open(cls, path: str, log: Optional[Callable[[str], None]] = None) -> Optional["UsbTransport"]:
        h = _kernel32.CreateFileW(path, GENERIC_READ | GENERIC_WRITE, FILE_SHARE_READ | FILE_SHARE_WRITE,
                                  None, OPEN_EXISTING, FILE_FLAG_OVERLAPPED | FILE_FLAG_WRITE_THROUGH, None)
        if not h or h == _INVALID_HANDLE:
            err = ctypes.get_last_error()
            (log or (lambda m: None))("[!] CreateFile failed (error %d): %s" % (err, path))
            return None
        return cls(h, log)

    def close(self):
        if self.handle:
            _kernel32.CloseHandle(self.handle)
            self.handle = None

    def send(self, data: bytes) -> bool:
        if not self.handle:
            return False
        data = bytes(data)
        buf = ctypes.create_string_buffer(data, len(data))
        written = wintypes.DWORD(0)
        ov = _OVERLAPPED()
        ev = _kernel32.CreateEventW(None, True, False, None)
        if not ev:
            return False
        ov.hEvent = ev
        success = bool(_kernel32.WriteFile(self.handle, buf, len(data), ctypes.byref(written), ctypes.byref(ov)))
        if not success:
            err = ctypes.get_last_error()
            if err == ERROR_IO_PENDING:
                w = _kernel32.WaitForSingleObject(ev, self.WRITE_TIMEOUT_MS)
                if w == WAIT_OBJECT_0:
                    success = bool(_kernel32.GetOverlappedResult(self.handle, ctypes.byref(ov),
                                                                 ctypes.byref(written), False))
                else:
                    _kernel32.CancelIo(self.handle)
                    rec = wintypes.DWORD(0)
                    _kernel32.GetOverlappedResult(self.handle, ctypes.byref(ov), ctypes.byref(rec), True)
                    written.value = rec.value
                    success = False
                    self.log("[io] OUT stalled: %d/%d bytes accepted" % (rec.value, len(data)))
            else:
                self.log("[!] WriteFile failed immediately (error %d)" % err)
        _kernel32.CloseHandle(ev)
        if success and written.value != len(data):
            self.log("[!] Write reported success but wrote %d of %d bytes" % (written.value, len(data)))
            return False
        return success

    def _read_chunk(self, deadline: float) -> Tuple[int, bytes]:
        buf = ctypes.create_string_buffer(self.READ_CHUNK)
        n = wintypes.DWORD(0)
        ov = _OVERLAPPED()
        ev = _kernel32.CreateEventW(None, True, False, None)
        if not ev:
            return self.HARD_FAIL, b""
        ov.hEvent = ev
        ok = _kernel32.ReadFile(self.handle, buf, self.READ_CHUNK, ctypes.byref(n), ctypes.byref(ov))
        outcome, data = self.HARD_FAIL, b""
        if ok:
            data = buf.raw[:n.value]
            outcome = self.SYNC_DATA if n.value else self.SYNC_EMPTY
        else:
            err = ctypes.get_last_error()
            if err == ERROR_IO_PENDING:
                wait_ms = int((deadline - time.monotonic()) * 1000)
                if wait_ms < 0:
                    wait_ms = 0
                w = _kernel32.WaitForSingleObject(ev, wait_ms)
                if w == WAIT_OBJECT_0:
                    if _kernel32.GetOverlappedResult(self.handle, ctypes.byref(ov), ctypes.byref(n), False):
                        data = buf.raw[:n.value]
                        outcome = self.PENDING_DATA if n.value else self.PENDING_EMPTY
                    else:
                        outcome = self.HARD_FAIL
                else:
                    _kernel32.CancelIo(self.handle)
                    rec = wintypes.DWORD(0)
                    if _kernel32.GetOverlappedResult(self.handle, ctypes.byref(ov), ctypes.byref(rec), True):
                        n.value = rec.value
                    else:
                        n.value = 0
                    data = buf.raw[:n.value]
                    outcome = self.PENDING_DATA if n.value else self.PENDING_TIMEOUT
            else:
                self.log("[!] ReadFile failed immediately (error %d)" % err)
        _kernel32.CloseHandle(ev)
        return outcome, data

    def drain(self, first_timeout_ms: int, complete: Optional[Callable[[bytes], bool]] = None) -> bytes:
        """Read until a complete burst sits in the pipe.

        The first byte may take up to first_timeout_ms. Once data flows, a
        pause of FOLLOW_UP_MS ends the burst. `complete` cuts the drain short
        as soon as a whole D4 packet is buffered.
        """
        total = bytearray()
        deadline = time.monotonic() + max(0, first_timeout_ms) / 1000.0
        data_reads = 0
        while len(total) < self.MAX_DRAIN_BYTES and data_reads < self.MAX_DRAIN_READS:
            outcome, chunk = self._read_chunk(deadline)
            if outcome == self.HARD_FAIL:
                break
            if chunk:
                total += chunk
                data_reads += 1
                if complete is not None and complete(bytes(total)):
                    break
                deadline = time.monotonic() + self.FOLLOW_UP_MS / 1000.0
                continue
            if time.monotonic() >= deadline:
                break
            time.sleep(self.POLL_INTERVAL_MS / 1000.0)
        return bytes(total)


# ---------------------------------------------------------------------------
# IEEE 1284.4 (D4) session
# ---------------------------------------------------------------------------

CMD_INIT = 0x00
CMD_OPEN_CHANNEL = 0x01
CMD_CLOSE_CHANNEL = 0x02
CMD_CREDIT = 0x03
CMD_CREDIT_REQUEST = 0x04
CMD_EXIT = 0x08
CMD_GET_SOCKET_ID = 0x09
CMD_EJL_ENTER = 0x45
CMD_ERROR = 0x7F
REPLY_BIT = 0x80
INIT_REVISION = 0x10
SOCKET_EPSON_CTRL = 0x02

# EJL enter into IEEE 1284.4 mode (d4::Handshake's ejl_init, 27 bytes). The
# leading NULs flush the hardware parser state.
EJL_INIT = (b"\x00\x00\x00\x1b\x01@EJL 1284.4\n@EJL\n@EJL\n")


def describe_result(code: int) -> str:
    names = {0x01: "malformed or unsupported packet", 0x02: "channel not open",
             0x03: "no credit available", 0x04: "resources unavailable"}
    text = "0x%02X" % code
    if code in names:
        text += " (%s)" % names[code]
    return text


def _remaining_ms(deadline: float) -> int:
    ms = int((deadline - time.monotonic()) * 1000)
    return ms if ms > 0 else 0


def find_packet_start(buffer: bytearray) -> int:
    n = len(buffer)
    for i in range(0, n - 3):
        if buffer[i] != buffer[i + 1]:
            continue
        if (buffer[i + 2] << 8) | buffer[i + 3] >= 6:
            return i
    return n - 3 if n > 3 else 0


def _holds_whole_packet(buffered: bytearray, more: bytes) -> bool:
    allb = bytes(buffered) + bytes(more)
    buf = bytearray(allb)
    start = find_packet_start(buf)
    if len(allb) < start + 4:
        return False
    total = (allb[start + 2] << 8) | allb[start + 3]
    return len(allb) - start >= total


def _looks_like_http(data: bytes) -> bool:
    return data[:5] == b"HTTP/"


def frame_reply(socket: int, payload: bytes) -> bytes:
    """Frame a payload as a D4 data packet so downstream parsers see raw bytes."""
    total = len(payload) + 6
    return bytes([socket, socket, (total >> 8) & 0xFF, total & 0xFF, 0x00, 0x01]) + bytes(payload)


@dataclass
class Packet:
    psid: int = 0
    ssid: int = 0
    credit: int = 0
    control: int = 0
    payload: bytes = b""

    @property
    def is_transaction(self) -> bool:
        return self.psid == 0x00 and self.ssid == 0x00

    @property
    def is_end_of_message(self) -> bool:
        return (self.control & 0x01) != 0


class Framer:
    """Length-framed D4 packet reader with a persistent receive buffer."""

    def __init__(self, transport: UsbTransport):
        self.transport = transport
        self.buffer = bytearray()
        self.received = bytearray()
        self.saw_http_reply = False

    def discard_buffered(self):
        self.buffer.clear()

    def read_packet(self, timeout_ms: int) -> Optional[Packet]:
        deadline = time.monotonic() + max(0, timeout_ms) / 1000.0
        while True:
            start = find_packet_start(self.buffer)
            if start > 0:
                del self.buffer[:start]
            if len(self.buffer) >= 4:
                total = (self.buffer[2] << 8) | self.buffer[3]
                if total < 6:
                    self.buffer.clear()
                    return None
                if len(self.buffer) >= total:
                    pkt = Packet(self.buffer[0], self.buffer[1], self.buffer[4], self.buffer[5],
                                 bytes(self.buffer[6:total]))
                    del self.buffer[:total]
                    return pkt
            remaining = _remaining_ms(deadline)
            if remaining == 0:
                self.buffer.clear()
                return None
            chunk = self.transport.drain(remaining, lambda more: _holds_whole_packet(self.buffer, more))
            if chunk:
                if not self.saw_http_reply and _looks_like_http(chunk):
                    self.saw_http_reply = True
                self.buffer += chunk
                self.received += chunk
                if len(self.received) > 4096:
                    del self.received[:-4096]
            elif time.monotonic() >= deadline:
                continue
            else:
                time.sleep(0.001)


@dataclass
class SessionOptions:
    reply_timeout_ms: int = 2000
    data_timeout_ms: int = 500
    inter_packet_delay_ms: int = 0
    fragment_timeout_ms: int = 250
    max_reply_fragments: int = 16
    held_reply_window_ms: int = 250
    service_name: bytes = b"EPSON-CTRL"


class Session:
    def __init__(self, transport: UsbTransport, options: Optional[SessionOptions] = None,
                 log: Optional[Callable[[str], None]] = None):
        self.transport = transport
        self.options = options or SessionOptions()
        self.log = log or (lambda m: None)
        self.framer = Framer(transport)
        self.pending_data: deque = deque()
        self.started = False
        self.enter_answered = False
        self.closed = False
        self.channel_open = False
        self.socket = SOCKET_EPSON_CTRL
        self.mtu_to_printer = 0x0040
        self.mtu_to_host = 0x0100
        self.send_credit = 0
        self.printer_credit = 0
        self.last_error = ""

    def _fail(self, error: str) -> bool:
        self.last_error = error
        self.log("[FATAL] " + error)
        return False

    def _send_packet(self, psid: int, ssid: int, payload: bytes, credit: int) -> bool:
        payload = bytes(payload)
        total = len(payload) + 6
        raw = bytes([psid, ssid, (total >> 8) & 0xFF, total & 0xFF, credit, 0x00]) + payload
        if not self.transport.send(raw):
            return self._fail("Transport failure while sending a D4 packet")
        if self.options.inter_packet_delay_ms > 0:
            time.sleep(self.options.inter_packet_delay_ms / 1000.0)
        return True

    def _absorb(self, pkt: Packet):
        if not pkt.is_transaction:
            if self.printer_credit > 0:
                self.printer_credit -= 1
            self.send_credit += pkt.credit
            return
        if not pkt.payload:
            return
        cmd = pkt.payload[0]
        if cmd == (CMD_CREDIT_REQUEST | REPLY_BIT) and len(pkt.payload) >= 6:
            granted = (pkt.payload[4] << 8) | pkt.payload[5]
            self.send_credit += granted
            self.log("[i] Credit granted: %d (send credit now %d)" % (granted, self.send_credit))
        elif cmd == CMD_CREDIT and len(pkt.payload) >= 5:
            granted = (pkt.payload[3] << 8) | pkt.payload[4]
            self.send_credit += granted
            self.log("[i] Printer granted unsolicited credit: %d" % granted)
        elif cmd == CMD_ERROR:
            code = pkt.payload[3] if len(pkt.payload) >= 4 else 0xFF
            self.last_error = "Printer sent a D4 error packet: " + describe_result(code)
            self.log("[!] " + self.last_error)

    def _wait_for(self, reply_cmd: int, timeout_ms: int) -> Optional[Packet]:
        deadline = time.monotonic() + max(0, timeout_ms) / 1000.0
        while True:
            incoming = self.framer.read_packet(_remaining_ms(deadline))
            if incoming is None:
                return None
            self._absorb(incoming)
            if incoming.is_transaction and incoming.payload:
                if incoming.payload[0] == reply_cmd:
                    return incoming
                if incoming.payload[0] == CMD_ERROR:
                    return None
            elif (not incoming.is_transaction) and incoming.psid == self.socket:
                self.pending_data.append(incoming)
            if _remaining_ms(deadline) == 0:
                return None

    def _wait_for_data(self, timeout_ms: int) -> Optional[Packet]:
        if self.pending_data:
            return self.pending_data.popleft()
        deadline = time.monotonic() + max(0, timeout_ms) / 1000.0
        while True:
            incoming = self.framer.read_packet(_remaining_ms(deadline))
            if incoming is None:
                return None
            self._absorb(incoming)
            if (not incoming.is_transaction) and incoming.psid == self.socket:
                return incoming
            if _remaining_ms(deadline) == 0:
                return None

    # -- session lifecycle ---------------------------------------------------

    def start(self) -> bool:
        # 1. EJL escape into IEEE 1284.4 mode; some firmware answers with a
        #    short transaction packet (0xC5 = 'E' | reply bit).
        if not self.transport.send(EJL_INIT):
            return self._fail("Transport failure while sending the EJL enter packet")
        ignored = self.framer.read_packet(self.options.reply_timeout_ms)
        if ignored is not None:
            if ignored.is_transaction and ignored.payload and ignored.payload[0] == (CMD_EJL_ENTER | REPLY_BIT):
                self.enter_answered = True
            self._absorb(ignored)

        # 2. D4 Init.
        if not self._send_packet(0, 0, bytes([CMD_INIT, INIT_REVISION]), 0x01):
            return False
        reply = self._wait_for(CMD_INIT | REPLY_BIT, self.options.reply_timeout_ms)
        if reply is None:
            return self._fail(self.last_error or "Printer did not answer the D4 Init transaction")
        if len(reply.payload) >= 2 and reply.payload[1] != 0x00:
            return self._fail("D4 Init rejected: result " + describe_result(reply.payload[1]))

        # 3. GetSocketID("EPSON-CTRL"), fallback to well-known socket 2.
        payload = bytes([CMD_GET_SOCKET_ID]) + self.options.service_name
        if not self._send_packet(0, 0, payload, 0x01):
            return False
        sock = self._wait_for(CMD_GET_SOCKET_ID | REPLY_BIT, self.options.reply_timeout_ms)
        if sock is not None and len(sock.payload) >= 3 and sock.payload[1] == 0x00 and sock.payload[2] != 0x00:
            self.socket = sock.payload[2]
            self.log("[i] GetSocketID -> socket %d" % self.socket)
        else:
            self.socket = SOCKET_EPSON_CTRL
            self.log("[i] GetSocketID not answered; using well-known socket 2")

        # 4. OpenChannel: result, psid, ssid, MTU P->S, MTU S->P, credit.
        open_payload = bytes([CMD_OPEN_CHANNEL, self.socket, self.socket,
                              0x01, 0x00, 0x01, 0x00, 0x00, 0x00, 0x00, 0x00])
        if not self._send_packet(0, 0, open_payload, 0x01):
            return False
        open_reply = self._wait_for(CMD_OPEN_CHANNEL | REPLY_BIT, self.options.reply_timeout_ms)
        if open_reply is None:
            return self._fail(self.last_error or "Printer did not answer OpenChannel (no channel-open reply)")
        if len(open_reply.payload) >= 2 and open_reply.payload[1] != 0x00:
            return self._fail("OpenChannel rejected: result " + describe_result(open_reply.payload[1]))
        p = open_reply.payload
        if len(p) >= 8:
            to_printer = (p[4] << 8) | p[5]
            to_host = (p[6] << 8) | p[7]
            if to_printer >= 7:
                self.mtu_to_printer = to_printer
            if to_host >= 7:
                self.mtu_to_host = to_host
        if len(p) >= 10:
            self.send_credit += (p[8] << 8) | p[9]
        self.channel_open = True
        self.log("[i] Channel open on socket %d: MTU %d to printer / %d to host, initial send credit %d"
                 % (self.socket, self.mtu_to_printer, self.mtu_to_host, self.send_credit))
        self.pending_data.clear()
        self.started = True
        self._discard_held_replies()
        return True

    def _discard_held_replies(self):
        for _ in range(32):
            if not self._ensure_printer_credit():
                self.last_error = ""
                return
            stale = self._wait_for_data(self.options.held_reply_window_ms)
            if stale is None:
                return
            self.log("[!] Discarded a held-over reply (%d bytes)" % len(stale.payload))

    def restart(self) -> bool:
        self.close()
        self.started = False
        self.closed = False
        self.channel_open = False
        self.send_credit = 0
        self.printer_credit = 0
        self.pending_data.clear()
        self.framer.discard_buffered()
        self.last_error = ""
        return self.start()

    def close(self):
        if self.closed or not self.started:
            return
        self.closed = True
        timeout = min(self.options.reply_timeout_ms, 500)
        if self.channel_open:
            if self._send_packet(0, 0, bytes([CMD_CLOSE_CHANNEL, self.socket, self.socket]), 0x01):
                self._wait_for(CMD_CLOSE_CHANNEL | REPLY_BIT, timeout)
            self.channel_open = False
        if self._send_packet(0, 0, bytes([CMD_EXIT]), 0x01):
            self._wait_for(CMD_EXIT | REPLY_BIT, timeout)

    # -- credit accounting ---------------------------------------------------

    def _ensure_printer_credit(self) -> bool:
        if self.printer_credit > 0:
            return True
        if not self._send_packet(0, 0, bytes([CMD_CREDIT, self.socket, self.socket, 0x00, 0x01]), 0x01):
            return False
        reply = self._wait_for(CMD_CREDIT | REPLY_BIT, self.options.reply_timeout_ms)
        if reply is None:
            return self._fail(self.last_error or "Printer did not acknowledge a credit grant")
        if len(reply.payload) >= 2 and reply.payload[1] != 0x00:
            return self._fail("Credit grant rejected: result " + describe_result(reply.payload[1]))
        self.printer_credit += 1
        return True

    def _ensure_send_credit(self, timeout_ms: int) -> bool:
        if self.send_credit > 0:
            return True
        req = bytes([CMD_CREDIT_REQUEST, self.socket, self.socket, 0xFF, 0xFF, 0x00, 0x01])
        if not self._send_packet(0, 0, req, 0x01):
            return False
        reply = self._wait_for(CMD_CREDIT_REQUEST | REPLY_BIT, timeout_ms)
        if reply is None:
            return self._fail(self.last_error or "Printer never granted send credit (flow control stalled)")
        if self.send_credit <= 0:
            return self._fail("Printer answered the credit request but granted zero credit")
        return True

    # -- data exchange -------------------------------------------------------

    def send_data(self, payload: bytes) -> bool:
        if not self.channel_open:
            return self._fail("SendData called before the channel was opened")
        mtu_payload = self.mtu_to_printer - 6 if self.mtu_to_printer > 6 else 1
        offset = 0
        while True:
            chunk = payload[offset:offset + mtu_payload]
            if not self._ensure_send_credit(self.options.reply_timeout_ms):
                return False
            if not self._send_packet(self.socket, self.socket, chunk, 0x00):
                return False
            self.send_credit -= 1
            offset += len(chunk)
            if offset >= len(payload):
                break
        return True

    def exchange(self, payload: bytes) -> Optional[bytes]:
        """Send one EPSON-CTRL payload and return the reassembled reply."""
        if not self._ensure_printer_credit():
            return None
        if not self.send_data(payload):
            return None
        reply = bytearray()
        mtu_payload = self.mtu_to_host - 6 if self.mtu_to_host > 6 else 1
        for fragment in range(self.options.max_reply_fragments):
            timeout = self.options.data_timeout_ms if fragment == 0 else self.options.fragment_timeout_ms
            pkt = self._wait_for_data(timeout)
            if pkt is None:
                if fragment == 0:
                    if not self.last_error:
                        self.last_error = "The printer did not answer on the EPSON-CTRL data channel"
                    return None
                break
            reply += pkt.payload
            if pkt.is_end_of_message or len(pkt.payload) < mtu_payload:
                return bytes(reply)
            if not self._ensure_printer_credit():
                break
        return bytes(reply)


# ---------------------------------------------------------------------------
# EPSON-CTRL payload builders
# ---------------------------------------------------------------------------

CMD_EEPROM_READ = 0x41
CMD_EEPROM_WRITE = 0x42
CMD_EEPROM_READ_RANGE = 0x51
CMD_CLEAN = 0x84


def status_query_payload() -> bytes:
    """'st' + LE len 1 + payload 0x01: ask for the full '@BDC ST2' report."""
    return b"st\x01\x00\x01"


def action_body(rkey: int, action: int, payload: bytes = b"") -> bytes:
    """Read key, action code and its two check bytes, then the payload."""
    check1 = (~action) & 0xFF
    check2 = ((action >> 1) & 0x7F) | ((action << 7) & 0x80)
    return struct.pack("<H", rkey) + bytes([action, check1, check2]) + bytes(payload)


def factory_payload(rkey: int, action: int, payload: bytes = b"") -> bytes:
    """'||' + LE16 length + action body: one EPSON-CTRL factory command."""
    body = action_body(rkey, action, payload)
    return b"||" + struct.pack("<H", len(body)) + body


def read_eeprom_payload(rkey: int, address: int, addr_len: int = 2) -> bytes:
    addr = bytes([address & 0xFF])
    if addr_len != 1:
        addr += bytes([(address >> 8) & 0xFF])
    return factory_payload(rkey, CMD_EEPROM_READ, addr)


def write_eeprom_payload(rkey: int, address: int, value: int, wkey: bytes, addr_len: int = 2) -> bytes:
    """One EEPROM write: '||' + LE16 len + rkey LE + 0x42 + ~0x42 + ror(0x42)
    + address (1-2 bytes LE per the model's 'wlen') + value + write keyword."""
    addr = bytes([address & 0xFF])
    if addr_len != 1:
        addr += bytes([(address >> 8) & 0xFF])
    return factory_payload(rkey, CMD_EEPROM_WRITE, addr + bytes([value & 0xFF]) + bytes(wkey))


def substitute_trailing_write_key(packet: bytes, from_key: bytes, to_key: bytes) -> Optional[bytes]:
    """Replace the write keyword at the tail of a write payload ('wkey' ->
    'wkey1'), only when both are non-empty and of equal length."""
    if not from_key or not to_key or len(from_key) != len(to_key) or len(packet) < len(from_key):
        return None
    if packet[-len(from_key):] != from_key:
        return None
    return packet[:-len(from_key)] + to_key


def is_write_ok(reply: bytes) -> bool:
    return b":42:OK;" in reply


def is_write_ng(reply: bytes) -> bool:
    return b":42:NG;" in reply


def is_write_na(reply: bytes) -> bool:
    return b":42:NA;" in reply


# ---------------------------------------------------------------------------
# ESC/P2 remote-mode print-data jobs
# ---------------------------------------------------------------------------

LEAVE_PACKET_MODE = bytes([
    0x00, 0x00, 0x00, 0x1B, 0x01, 0x40, 0x45, 0x4A, 0x4C, 0x20,
    0x31, 0x32, 0x38, 0x34, 0x2E, 0x34, 0x0A, 0x40, 0x45, 0x4A,
    0x4C, 0x20, 0x20, 0x20, 0x20, 0x20, 0x0A,
])
_ENTER_REMOTE = b"\x1b@\x1b(R\x08\x00\x00REMOTE1"
_LEAVE_REMOTE = b"\x1b\x00\x00\x00"


def remote_command(first: bytes, second: bytes, params: bytes = b"") -> bytes:
    return first + second + struct.pack("<H", len(params)) + params


def nozzle_check_command(variant: int = 0) -> bytes:
    return remote_command(b"NC", bytes([0x00, 0x10 if variant == 1 else 0x00]))


def head_clean_command(group: int = 0, power: bool = False) -> bytes:
    return remote_command(b"CH", bytes([0x00, (group & 0x0F) | (0x10 if power else 0x00)]))


def job_end_command() -> bytes:
    return remote_command(b"JE", b"\x00")


def build_job(commands: List[bytes], prints_page: bool = False) -> bytes:
    job = bytearray(LEAVE_PACKET_MODE)
    job += _ENTER_REMOTE
    for command in commands:
        job += command
    job += _LEAVE_REMOTE
    if prints_page:
        job.append(0x0C)
    job += _ENTER_REMOTE
    job += job_end_command()
    job += _LEAVE_REMOTE
    return bytes(job)


def build_factory_job(factory_body: bytes) -> bytes:
    return LEAVE_PACKET_MODE + b"\x1b@\x1b|\x00" + struct.pack("<H", len(factory_body)) + factory_body


# ---------------------------------------------------------------------------
# Reply parsing ('@BDC ST2', '@BDC PS', d4 payload extraction)
# ---------------------------------------------------------------------------

_STATE_NAMES = {
    0x00: "ERROR", 0x01: "SELF PRINTING", 0x02: "BUSY", 0x03: "WAITING",
    0x04: "IDLE", 0x05: "PAUSE", 0x06: "INK DRYING", 0x07: "CLEANING",
    0x08: "FACTORY SHIPMENT", 0x09: "MOTOR DRIVE OFF", 0x0A: "SHUTDOWN",
    0x0B: "WAIT PAPER INIT", 0x0C: "INIT PAPER", 0x0F: "NOZZLE CHECK",
    0x11: "CHARGING",
}
_ERROR_NAMES = {
    0x00: "FATAL", 0x01: "INTERFACE", 0x04: "PAPER JAM", 0x05: "INK OUT",
    0x06: "PAPER OUT", 0x0A: "PAPER SIZE", 0x0C: "PAPER PATH",
    0x10: "SERVICE REQUEST", 0x12: "DOUBLE FEED", 0x1A: "INK COVER OPEN",
    0x22: "NO MAINTENANCE BOX", 0x25: "COVER OPEN", 0x29: "NO TRAY",
    0x2A: "CARD LOADING", 0x2B: "CD/DVD CONFIG", 0x2C: "CARTRIDGE OVERFLOW",
    0x36: "MAINTENANCE BOX COVER OPEN", 0x37: "SCANNER OPEN",
}
_INK_COLORS = {
    0: "Black", 1: "Cyan", 2: "Magenta", 3: "Yellow", 4: "Light Cyan",
    5: "Light Magenta", 6: "Dark Yellow", 7: "Gray", 8: "Light Black",
    9: "Red", 10: "Blue", 11: "Gloss Optimizer", 12: "Light Gray", 13: "Orange",
}


@dataclass
class InkReading:
    color_code: int = -1
    color_name: str = ""
    level: int = -1
    status_text: str = ""


@dataclass
class PrinterStatus:
    valid: bool = False
    truncated: bool = False
    state_code: int = -1
    state_name: str = ""
    has_error: bool = False
    error_code: int = -1
    error_name: str = ""
    maintenance_box_level: int = -1
    maintenance_box_text: str = ""
    serial: str = ""
    inks: List[InkReading] = field(default_factory=list)
    cleaning_seconds: int = -1

    @property
    def is_idle(self) -> bool:
        return self.state_code == 0x04

    def describe(self) -> str:
        if not self.valid:
            return "status unavailable"
        state = self.state_name or "UNKNOWN STATE"
        if self.has_error:
            text = ""
            if state != "ERROR":
                text += state + " | "
            text += "ERROR: %s (0x%02X)" % (self.error_name, self.error_code)
            return text
        return state


def _decode_consumable(raw: int) -> Tuple[int, str]:
    if raw == 110:
        return -1, "MISSING"
    if raw == 105:
        return -1, "UNKNOWN"
    if raw < 0 or raw > 100:
        return -1, "FAIL"
    if raw == 0:
        return 0, "EMPTY"
    return raw, "OK"


def extract_payload(raw: bytes) -> bytes:
    """Concatenate the payloads of every D4 data packet in `raw`."""
    payload = bytearray()
    i, n = 0, len(raw)
    while i + 6 <= n:
        psid, ssid = raw[i], raw[i + 1]
        length = (raw[i + 2] << 8) | raw[i + 3]
        plausible = length >= 6 and i + length <= n
        if plausible and psid == ssid and psid != 0x00:
            payload += raw[i + 6:i + length]
            i += length
        elif plausible and psid == 0x00 and ssid == 0x00:
            i += length
        else:
            i += 1
    return bytes(payload)


def find_plain_status(received: bytes) -> bytes:
    """The last whole '@BDC ST2' report sent outside packet mode."""
    prefix = b"@BDC ST2\r\n"
    found = b""
    pos = 0
    while True:
        at = received.find(prefix, pos)
        if at == -1:
            break
        length_at = at + len(prefix)
        if length_at + 2 > len(received):
            break
        end = length_at + 2 + (received[length_at] | (received[length_at + 1] << 8))
        if end > len(received):
            break
        framed = (at >= 6 and received[at - 6] == received[at - 5] != 0
                  and received[at - 1] <= 0x01
                  and ((received[at - 4] << 8) | received[at - 3]) >= 6 + len(prefix) + 2)
        if not framed:
            found = received[at:end]
        pos = at + 1
    return found


def parse_status_reply(raw: bytes) -> PrinterStatus:
    status = PrinterStatus()
    payload = extract_payload(raw)
    prefix = b"@BDC ST2\r\n"
    pos = payload.find(prefix)
    if pos == -1:
        return status
    body_start = pos + len(prefix)
    if body_start + 2 > len(payload):
        return status
    declared = payload[body_start] | (payload[body_start + 1] << 8)
    end = min(body_start + 2 + declared, len(payload))

    fields_decoded = 0
    i = body_start + 2
    while i + 2 <= end:
        header, field_len = payload[i], payload[i + 1]
        i += 2
        if i + field_len > end:
            status.truncated = True
            break
        fld = payload[i:i + field_len]
        recognized = True
        if header == 0x01:
            if field_len >= 1:
                status.state_code = fld[0]
                status.state_name = _STATE_NAMES.get(fld[0], "UNKNOWN STATE")
        elif header == 0x02:
            if field_len >= 1:
                status.has_error = True
                status.error_code = fld[0]
                status.error_name = _ERROR_NAMES.get(fld[0], "UNKNOWN ERROR")
        elif header == 0x0C:
            if field_len >= 2:
                status.cleaning_seconds = fld[0] | (fld[1] << 8)
            else:
                recognized = False
        elif header == 0x0D:
            if field_len >= 1:
                status.maintenance_box_level, status.maintenance_box_text = _decode_consumable(fld[0])
        elif header == 0x0F:
            if field_len >= 1:
                entry_size = fld[0]
                if entry_size >= 3:
                    off = 1
                    while off + entry_size <= field_len:
                        color = fld[off + 1]
                        level, text = _decode_consumable(fld[off + 2])
                        status.inks.append(InkReading(color, _INK_COLORS.get(color, "Ink %d" % color),
                                                      level, text))
                        off += entry_size
        elif header == 0x40:
            status.serial = "".join(chr(b) for b in fld if 32 <= b < 127)
        else:
            recognized = False
        if recognized and field_len >= 1:
            fields_decoded += 1
        i += field_len
    status.valid = fields_decoded > 0
    return status


def parse_read_reply(raw: bytes, expected_address: int = -1) -> Optional[int]:
    """Parse an EEPROM byte read reply ('...:41:HH;' or '...EE:AAVV;')."""
    payload = extract_payload(raw)
    prefix = b"@BDC PS\r\n"
    p = payload.find(prefix)
    if p == -1:
        return None

    def hex_nibble(c):
        if 48 <= c <= 57:
            return c - 48
        if 97 <= c <= 102:
            return c - 97 + 10
        if 65 <= c <= 70:
            return c - 65 + 10
        return -1

    def read_hex_byte(pos):
        if pos + 1 >= len(payload):
            return None
        hi, lo = hex_nibble(payload[pos]), hex_nibble(payload[pos + 1])
        if hi < 0 or lo < 0:
            return None
        return (hi << 4) | lo

    marker = payload.find(b":41:", p)
    if marker != -1:
        return read_hex_byte(marker + 4)

    ee = payload.find(b"EE:", p)
    if ee != -1:
        body = ee + 3
        term = payload.find(b";", body)
        if term == -1:
            return None
        digits = term - body
        if digits not in (4, 6):
            return None
        addr_bytes = (digits - 2) // 2
        addr = 0
        for k in range(addr_bytes):
            b = read_hex_byte(body + k * 2)
            if b is None:
                return None
            addr = (addr << 8) | b
        val = read_hex_byte(body + addr_bytes * 2)
        if val is None:
            return None
        if expected_address >= 0 and (addr_bytes == 2 or expected_address <= 0xFF) \
                and expected_address != addr:
            return None
        return val
    return None


def reply_text(raw: bytes) -> str:
    payload = extract_payload(raw)
    start = payload.find(b"||")
    if start != -1:
        payload = payload[start:]
    end = payload.find(b";")
    if end != -1:
        payload = payload[:end + 1]
    return payload.decode("ascii", "replace")


# ---------------------------------------------------------------------------
# Device gateway: candidate loop, query sessions, print data
# ---------------------------------------------------------------------------

@dataclass
class ExecOptions:
    interface_candidate: int = 0      # 0 = automatic, else 1-based as in `list`
    max_query_attempts: int = 3
    max_write_attempts: int = 3
    retry_delay_ms: int = 200
    session_restart_attempts: int = 4
    session_restart_backoff_ms: int = 2000
    inter_packet_delay_ms: int = 100
    reply_timeout_ms: int = 2000      # handshake drain timeout
    data_timeout_ms: int = 500        # write-ack / reply timeout


@dataclass
class QuerySessionResult:
    handshake_confirmed: bool = False
    handshake_failed: bool = False
    d4_answered: bool = False
    packets_sent: int = 0
    replies: List[bytes] = field(default_factory=list)
    plain_status: bytes = b""
    error: str = ""


@dataclass
class QueryRunResult:
    device_found: bool = False
    candidates_tried: int = 0
    query: QuerySessionResult = field(default_factory=QuerySessionResult)


@dataclass
class CommandResult:
    device_found: bool = False
    sent: bool = False
    reply: bytes = b""
    error: str = ""


@dataclass
class PrintDataResult:
    device_found: bool = False
    sent: bool = False
    error: str = ""


@dataclass
class ExecutionResult:
    success: bool = False
    packets_sent: int = 0
    ack_count: int = 0
    writes_total: int = 0
    writes_verified: int = 0
    writes_rejected: int = 0
    handshake_confirmed: bool = False
    handshake_failed: bool = False
    d4_answered: bool = False
    writes_unverified: bool = False
    alternate_key_used: bool = False
    error: str = ""


@dataclass
class ResetWriteRun:
    device_found: bool = False
    candidates_tried: int = 0
    exec: ExecutionResult = field(default_factory=ExecutionResult)


@dataclass
class StateSnapshot:
    available: bool = False
    device_found: bool = False
    status: PrinterStatus = field(default_factory=PrinterStatus)
    values: dict = field(default_factory=dict)   # address -> byte value


class EpsonDevice:
    def __init__(self, options: Optional[ExecOptions] = None,
                 log: Optional[Callable[[str], None]] = None):
        self.options = options or ExecOptions()
        self.log = log or (lambda m: None)
        self._lock = threading.RLock()

    def _session_options(self) -> SessionOptions:
        o = self.options
        return SessionOptions(reply_timeout_ms=o.reply_timeout_ms,
                              data_timeout_ms=o.data_timeout_ms,
                              inter_packet_delay_ms=o.inter_packet_delay_ms)

    # -- candidate handling ---------------------------------------------------

    def _try_start(self, cand: Candidate) -> dict:
        """Open `cand` and build a D4 session (2 fresh opens, plus backoff
        retries when the printer answered the EJL enter but paused)."""
        out = {"transport": None, "session": None, "started": False, "opened": False,
               "d4_answered": False, "last_error": "", "saw_http": False, "received": b""}
        max_attempts = 2
        wait_ms = self.options.session_restart_backoff_ms
        attempt = 1
        while attempt <= max_attempts:
            if attempt > 2:
                self.log("[!] Printer paused in the handshake; waiting %d ms (attempt %d/%d)..."
                         % (wait_ms, attempt, max_attempts))
                if wait_ms > 0:
                    time.sleep(wait_ms / 1000.0)
                wait_ms *= 2
            transport = UsbTransport.open(cand.path, self.log)
            if transport is None:
                break
            out["opened"] = True
            session = Session(transport, self._session_options(), self.log)
            if session.start():
                out.update(transport=transport, session=session, started=True)
                return out
            out["last_error"] = session.last_error
            out["saw_http"] = out["saw_http"] or session.framer.saw_http_reply
            out["received"] = bytes(session.framer.received)
            out["d4_answered"] = out["d4_answered"] or session.enter_answered
            session.close()
            transport.close()
            if attempt == 2 and out["d4_answered"] and self.options.session_restart_attempts > 2:
                max_attempts = self.options.session_restart_attempts
            attempt += 1
        return out

    def _restart_with_backoff(self, session: Session) -> bool:
        attempts = max(1, self.options.session_restart_attempts)
        wait_ms = max(0, self.options.session_restart_backoff_ms)
        for attempt in range(1, attempts + 1):
            if attempt > 1:
                if attempt == 2:
                    self.log("[!] The printer stopped answering - waiting for it to come back...")
                if wait_ms > 0:
                    time.sleep(wait_ms / 1000.0)
                wait_ms *= 2
            if session.restart():
                return True
        return False

    def _execute_queries(self, session: Session, queries: List[bytes],
                         max_attempts: int) -> QuerySessionResult:
        res = QuerySessionResult(handshake_confirmed=True, d4_answered=session.enter_answered)
        restart_needed = False
        error = ""
        for qi, payload in enumerate(queries):
            reply = None
            for attempt in range(1, max_attempts + 1):
                if attempt > 1:
                    self.log("[RETRY] Query attempt %d/%d" % (attempt, max_attempts))
                    if self.options.retry_delay_ms > 0:
                        time.sleep(self.options.retry_delay_ms / 1000.0)
                if restart_needed:
                    if not self._restart_with_backoff(session):
                        error = ("A query went unanswered and the printer would not open a fresh D4 session (%s)"
                                 % session.last_error)
                        break
                    restart_needed = False
                res.packets_sent += 1
                reply = session.exchange(payload)
                if reply is not None:
                    break
                if "Transport failure" in session.last_error:
                    res.error = session.last_error
                    res.replies = res.replies + [b""] * (len(queries) - len(res.replies))
                    return res
                restart_needed = True
            if reply is None:
                if not error:
                    error = ("The printer stopped answering at query %d of %d (%d attempt(s), each retry on a "
                             "fresh D4 session)." % (qi + 1, len(queries), max_attempts))
                res.error = error
                res.replies = res.replies + [b""] * (len(queries) - len(res.replies))
                return res
            res.replies.append(frame_reply(session.socket, reply))
        res.error = ""
        return res

    def run_query(self, queries: List[bytes], max_attempts: Optional[int] = None,
                  accept_plain_status: bool = False) -> QueryRunResult:
        if max_attempts is None:
            max_attempts = self.options.max_query_attempts
        with self._lock:
            candidates = enumerate_candidates()
            run = QueryRunResult(device_found=bool(candidates))
            if not candidates:
                run.query.error = "No Epson USB interface found."
                return run
            pinned = self.options.interface_candidate
            last_open_error = ""
            for idx, cand in enumerate(candidates):
                if pinned >= 1 and idx + 1 != pinned:
                    continue
                attempt = self._try_start(cand)
                if not attempt["opened"]:
                    last_open_error = attempt["last_error"] or last_open_error
                    continue
                run.candidates_tried += 1
                if not attempt["started"]:
                    # Silence on this interface: record it and fall through.
                    res = QuerySessionResult(handshake_failed=True, d4_answered=attempt["d4_answered"])
                    res.error = ("This interface answered with HTTP (IPP-over-USB), not IEEE 1284.4."
                                 if attempt["saw_http"] else
                                 "Printer is not responding to the IEEE 1284.4 handshake (%s) - wrong USB "
                                 "interface or unsupported model." % attempt["last_error"])
                    if accept_plain_status:
                        report = find_plain_status(attempt["received"])
                        if report:
                            res.plain_status = frame_reply(SOCKET_EPSON_CTRL, report)
                    run.query = res
                    if pinned < 1 and idx + 1 < len(candidates):
                        continue
                    break
                session, transport = attempt["session"], attempt["transport"]
                try:
                    run.query = self._execute_queries(session, queries, max_attempts)
                finally:
                    session.close()
                    transport.close()
                break
            if run.candidates_tried == 0 and not run.query.error:
                run.query.error = last_open_error or "Could not open any Epson USB interface."
            return run

    # -- high level operations ------------------------------------------------

    def run_command(self, payload: bytes) -> CommandResult:
        out = CommandResult()
        run = self.run_query([payload], max_attempts=1)
        out.device_found = run.device_found
        q = run.query
        out.sent = run.device_found and not q.handshake_failed and q.packets_sent > 0
        if q.replies:
            out.reply = q.replies[0]
        out.error = q.error
        return out

    def send_print_data(self, data: bytes) -> PrintDataResult:
        with self._lock:
            out = PrintDataResult()
            candidates = enumerate_candidates()
            out.device_found = bool(candidates)
            if not candidates:
                out.error = "No Epson USB interface found."
                return out
            pinned = self.options.interface_candidate
            opened = False
            for idx, cand in enumerate(candidates):
                if pinned >= 1 and idx + 1 != pinned:
                    continue
                if cand.class_name != "USBPRINT":
                    continue
                transport = UsbTransport.open(cand.path, self.log)
                if transport is None:
                    continue
                opened = True
                try:
                    out.sent = transport.send(data)
                    transport.drain(300)  # swallow the packet-mode exit answer
                finally:
                    transport.close()
                if not out.sent:
                    out.error = "The printer did not accept the print data."
                break
            if not opened:
                out.error = "No printer-class USB interface could be opened for print data."
            return out

    def read_status(self, accept_plain_status: bool = False) -> StateSnapshot:
        run = self.run_query([status_query_payload()], accept_plain_status=accept_plain_status)
        snap = StateSnapshot(device_found=run.device_found)
        q = run.query
        if run.device_found and q.handshake_failed and q.plain_status:
            snap.available = True
            snap.status = parse_status_reply(q.plain_status)
            return snap
        if not run.device_found or q.handshake_failed or not any(q.replies):
            return snap
        snap.available = True
        snap.status = parse_status_reply(q.replies[0])
        return snap

    def list_interfaces(self) -> List[dict]:
        result = []
        for idx, cand in enumerate(enumerate_candidates()):
            info = {"index": idx + 1, "class": cand.class_name, "mi": cand.mi, "pid": cand.pid,
                    "path": cand.path, "device_id": ""}
            if cand.class_name == "USBPRINT":
                info["device_id"] = query_device_id(cand.path)
            result.append(info)
        return result

    def read_state(self, model: PrinterModel, addresses: Optional[List[int]] = None) -> StateSnapshot:
        """Port of EWR's Session::ReadStateFor: status query plus one read per
        address, all in one query session. `values` maps each requested
        address to its byte, or -1 when that byte did not answer."""
        wanted = list(addresses) if addresses is not None else model.get_read_addresses()
        addrs = [a for a in wanted if a <= model.mem_high]
        queries = [status_query_payload()] + [read_eeprom_payload(model.rkey, a, model.read_address_length())
                                              for a in addrs]
        run = self.run_query(queries)
        snap = StateSnapshot(device_found=run.device_found)
        q = run.query
        if not run.device_found or q.handshake_failed or not any(q.replies):
            return snap
        snap.available = True
        snap.status = parse_status_reply(q.replies[0])
        for i, addr in enumerate(addrs):
            value = -1
            if i + 1 < len(q.replies):
                v = parse_read_reply(q.replies[i + 1], addr)
                if v is not None:
                    value = v
            snap.values[addr] = value
        return snap

    # -- EEPROM writes (port of EWR's d4::RunSequence + ctrl::RunCommands) ----

    def run_write_commands(self, model: PrinterModel, writes: List[Tuple[int, int]],
                           alternate_key_first: bool = False) -> ResetWriteRun:
        """Writes (address, value) pairs with EPSON-CTRL 0x42, retrying and
        verifying every ':42:OK;' acknowledgement."""
        with self._lock:
            candidates = enumerate_candidates()
            run = ResetWriteRun(device_found=bool(candidates))
            if not candidates:
                run.exec.error = "No Epson USB interface found."
                return run
            pinned = self.options.interface_candidate
            last_open_error = ""
            for idx, cand in enumerate(candidates):
                if pinned >= 1 and idx + 1 != pinned:
                    continue
                attempt = self._try_start(cand)
                if not attempt["opened"]:
                    last_open_error = attempt["last_error"] or last_open_error
                    continue
                run.candidates_tried += 1
                if not attempt["started"]:
                    res = ExecutionResult(handshake_failed=True, d4_answered=attempt["d4_answered"])
                    res.error = ("This interface answered with HTTP (IPP-over-USB), not IEEE 1284.4."
                                 if attempt["saw_http"] else
                                 "Printer is not responding to the IEEE 1284.4 handshake (%s) - wrong USB "
                                 "interface or unsupported model." % attempt["last_error"])
                    run.exec = res
                    if pinned < 1 and idx + 1 < len(candidates):
                        continue
                    break
                session, transport = attempt["session"], attempt["transport"]
                try:
                    run.exec = self._execute_write_commands(session, model, writes, alternate_key_first)
                finally:
                    session.close()
                    transport.close()
                break
            if run.candidates_tried == 0 and not run.exec.error:
                run.exec.error = last_open_error or "Could not open any Epson USB interface."
            return run

    def _execute_write_commands(self, session: Session, model: PrinterModel,
                                writes: List[Tuple[int, int]],
                                alternate_key_first: bool) -> ExecutionResult:
        res = ExecutionResult(handshake_confirmed=True, d4_answered=session.enter_answered)
        restart_needed = [False]

        def exchange(payload: bytes):
            """(ok, reply, error). An exchange that drew no reply sets
            restart_needed and comes back as an empty reply; the next one runs
            on a fresh D4 session."""
            if restart_needed[0]:
                if not self._restart_with_backoff(session):
                    error = ("A packet went unacknowledged and the printer would not open a fresh D4 session (%s)"
                             % session.last_error)
                    self.log("[FATAL] " + error)
                    return False, b"", error
                restart_needed[0] = False
            reply = session.exchange(payload)
            if reply is not None:
                return True, reply, ""
            if "Transport failure" in session.last_error:
                return False, b"", session.last_error
            restart_needed[0] = True
            return True, b"", ""

        max_attempts = max(1, self.options.max_write_attempts)
        write_key = model.wkey
        alternate_key = model.wkey1
        addr_len = model.write_address_length()
        total = len(writes)

        for i, (address, value) in enumerate(writes):
            res.writes_total += 1
            payload = write_eeprom_payload(model.rkey, address, value, write_key, addr_len)
            confirmed = False
            tried_alternate = False
            if alternate_key_first:
                alt = substitute_trailing_write_key(payload, write_key, alternate_key)
                if alt is not None:
                    payload = alt
                    tried_alternate = True

            for attempt in range(1, max_attempts + 1):
                if attempt > 1:
                    self.log("[RETRY] الكتابة %d/%d: محاولة %d/%d..."
                             % (i + 1, total, attempt, max_attempts))
                    if self.options.retry_delay_ms > 0:
                        time.sleep(self.options.retry_delay_ms / 1000.0)

                ok, reply, fatal = exchange(payload)
                if not ok:
                    res.error = fatal
                    return res

                res.packets_sent += 1
                if reply:
                    res.ack_count += 1

                ng = is_write_ng(reply)
                na = is_write_na(reply)
                if ng or na:
                    token = "':42:NG;'" if ng else "':42:NA;'"
                    alt = None
                    if not tried_alternate:
                        alt = substitute_trailing_write_key(payload, write_key, alternate_key)
                    if alt is not None:
                        tried_alternate = True
                        payload = alt
                        self.log("[!] رُفضت الكلمة المفتاحية (%s) في الأمر %d/%d - إعادة المحاولة بالكلمة البديلة."
                                 % (token, i + 1, total))
                        continue

                    res.writes_rejected += 1
                    res.error = ("%s كتابة EEPROM (الأمر %d/%d، الرد %s). %s"
                                 % ("REJECTED" if ng else "REFUSED", i + 1, total, token,
                                    _write_refusal_advice(reply, tried_alternate)))
                    self.log("[FATAL] " + res.error)
                    return res

                if is_write_ok(reply):
                    res.writes_verified += 1
                    confirmed = True
                    self.log("[i] الكتابة %d/%d (0x%04X ← 0x%02X): تم التأكيد (:42:OK;)"
                             % (i + 1, total, address, value))
                    break

                self.log("[!] الأمر %d/%d: رد بدون ':42:OK;'" % (i + 1, total))

            if confirmed and tried_alternate:
                res.alternate_key_used = True

            if not confirmed:
                res.writes_unverified = True
                if res.ack_count > 0:
                    res.error = ("EEPROM write not confirmed after %d attempts (command %d): the printer replies, "
                                 "but never with ':42:OK;'. Some writes may have been applied without confirmation - "
                                 "power-cycle the printer and check whether the error cleared before retrying."
                                 % (max_attempts, i + 1))
                else:
                    res.error = ("EEPROM write not acknowledged after %d attempts (command %d)"
                                 % (max_attempts, i + 1))
                self.log("[FATAL] " + res.error)
                return res

        if res.writes_total == 0:
            res.error = "The sequence contains no EEPROM write packets - nothing was reset."
            return res

        if res.ack_count == 0:
            res.error = "The printer did not acknowledge any packets. The reset sequence was rejected or ignored."
            return res

        res.success = res.writes_verified == res.writes_total
        if not res.success:
            res.error = ("Incomplete EEPROM write: verified %d of %d write operations."
                         % (res.writes_verified, res.writes_total))
        return res


def _write_refusal_advice(reply: bytes, both_keys: bool) -> str:
    if is_write_na(reply):
        return (("Both of the database's write keywords for this model were refused, which is how printers answer "
                 "a key that is not their own." if both_keys else
                 "Printers answer this to a write key that is not their own.")
                + " Check that the selected model is this printer. If the printer shows an error, clear it and run again.")
    return ("Neither of the database's write keywords for this model was accepted: the entry may not match this printer."
            if both_keys else "The write key may not match this model.")


# ---------------------------------------------------------------------------
# Maintenance: gates, routes, send, watch
# ---------------------------------------------------------------------------

STATE_IDLE = 0x04
ERR_SERVICE_REQUEST = 0x10
ERR_CARTRIDGE_OVERFLOW = 0x2C
ERR_INK_OUT = 0x05
ERR_PAPER_OUT = 0x06


def evaluate_gate(status: PrinterStatus, action: str) -> Optional[Tuple[str, str]]:
    """Returns (error_name, explanation) when the action must not run."""
    printing = action == "nozzle"
    if not status.valid:
        return ("STATUS UNREADABLE", "الطابعة لم تُبلّغ عن حالتها.")
    if status.has_error:
        if status.error_code in (ERR_SERVICE_REQUEST, ERR_CARTRIDGE_OVERFLOW):
            expl = "لن تنفّذ الطابعة تنظيفاً أو طباعة وعدّاد وسادة الحبر يُعتبر ممتلئاً."
        elif status.error_code == ERR_INK_OUT:
            expl = ("لا تطبع الطابعة بخرطوشة فارغة." if printing else
                    "التنظيف بخرطوشة فارغة يسحب الهواء إلى الرأس بدل الحبر.")
        elif status.error_code == ERR_PAPER_OUT and printing:
            expl = "أدخل ورقاً عادياً ثم أعد فحص الفوهات."
        else:
            expl = "أزل الخطأ من الطابعة أولاً."
        return (status.error_name, expl)
    if status.state_code != STATE_IDLE:
        return ("PRINTER BUSY", "الطابعة مشغولة الآن (الحالة: %s)." % status.state_name)
    if action == "power":
        if status.maintenance_box_level == 0 or status.maintenance_box_text == "EMPTY":
            return ("MAINTENANCE BOX FULL",
                    "صندوق الصيانة بلا مساحة حرة؛ التنظيف العميق سيضخّ الحبر في صندوق ممتلئ.")
        if status.maintenance_box_text == "MISSING":
            return ("NO MAINTENANCE BOX", "لا يوجد صندوق صيانة مركّب.")
    return None


@dataclass
class MaintenanceOutcome:
    action: str = ""
    level: str = ""
    group: str = "all"
    route: str = ""
    fallback_from: str = ""
    phase: str = "not_started"
    success: bool = False
    sent: bool = False
    started: bool = False
    silent_while_working: bool = False
    seconds: int = 0
    expected_seconds: int = 0
    reply: str = ""
    error: str = ""
    before: Optional[StateSnapshot] = None
    after: Optional[StateSnapshot] = None
    last_status: Optional[PrinterStatus] = None


class Maintenance:
    CLEAN_TIMEOUT_S = 600
    NOZZLE_TIMEOUT_S = 180
    CHARGE_TIMEOUT_S = 600
    START_WINDOW_S = 45
    EXPECTED_MARGIN_S = 60
    SILENT_POLLS_ALLOWED = 3
    POLL_INTERVAL_MS = 2000

    def __init__(self, device: EpsonDevice, model: PrinterModel,
                 log: Optional[Callable[[str], None]] = None,
                 on_status: Optional[Callable[[PrinterStatus], None]] = None,
                 on_progress: Optional[Callable[[PrinterStatus, int], None]] = None):
        self.device = device
        self.model = model
        self.log = log or (lambda m: None)
        self.on_status = on_status
        self.on_progress = on_progress

    # -- routing (port of EWR's Maintenance::FactoryPayload / Route) ---------

    def factory_clean_payload(self, action: str, level: str, group: str) -> bytes:
        if action == "nozzle" or self.model.rkey == 0:
            return b""
        cleaning = self.model.cleaning
        if action == "power":
            levels, lvl = cleaning.get("charge", {}), "normal"
        elif group == "black":
            levels, lvl = cleaning.get("black", {}), level
        elif group == "color":
            levels, lvl = cleaning.get("color", {}), level
        else:
            levels, lvl = cleaning.get("clean", {}), level
        payload = levels.get(lvl, b"")
        # One byte is the only payload ever verified; 0xFF is listed for
        # models where it is not known what it does.
        if len(payload) != 1 or payload[0] == 0xFF:
            return b""
        return payload

    def factory_clean_byte(self, action: str, level: str, group: str) -> Optional[int]:
        payload = self.factory_clean_payload(action, level, group)
        return payload[0] if payload else None

    def route_for(self, action: str, level: str, group: str) -> Tuple[str, str]:
        cleaning = action != "nozzle"
        listed = cleaning and bool(self.factory_clean_payload(action, level, group))
        if listed:
            return "factory", ""
        # The print-data form has no levels: it is the printer's own cleaning.
        if action == "clean" and level != "normal":
            alone = group in ("black", "color")
            nozzles = "%s nozzles" % group
            listed_for_all = level in self.model.cleaning.get("clean", {})
            if alone and listed_for_all:
                why = ('تعريف هذه الطابعة يسجّل مستوى "%s" لجميع الفوهات، لكن ليس لفوهات %s وحدها. '
                       'هذه تُرسل فقط كبيانات طباعة بالمستوى الخاص بالطابعة ("normal").' % (level, nozzles))
            else:
                why = ('تعريف هذه الطابعة لا يسجّل مستوى "%s"%s؛ والتنظيف عبر بيانات الطباعة '
                       'له مستوى الطابعة الخاص ("normal") فقط.'
                       % (level, " لفوهات %s" % group if alone else ""))
            return "", why
        return "remote", ""

    # -- main entry ----------------------------------------------------------

    def run(self, action: str, level: str = "normal", group: str = "all") -> MaintenanceOutcome:
        out = MaintenanceOutcome(action=action, level=level, group=group)

        route, why = self.route_for(action, level, group)
        if not route:
            out.phase = "not_supported"
            out.error = why
            self.log("[!] " + why)
            return out
        out.route = route

        self.log("[*] قراءة حالة الطابعة الحالية...")
        if self.model.get_read_addresses():
            before = self.device.read_state(self.model)
        else:
            before = self.device.read_status()
        out.before = before
        if not before.available:
            out.phase = "device_not_found"
            out.error = "الطابعة لم تُجب على استعلام الحالة. لم يُرسل أي شيء."
            self.log("[!] " + out.error)
            return out
        if self.on_status:
            self.on_status(before.status)

        blocker = evaluate_gate(before.status, action)
        if blocker:
            out.phase = "aborted"
            out.error = "أُوقف التنفيذ (%s): %s. لم يتغيّر شيء." % (blocker[0], blocker[1])
            self.log("[!] " + out.error)
            return out

        if action == "power" and before.status.maintenance_box_level > 0:
            self.log("[i] المساحة الحرة في صندوق الصيانة: %d%%. التنظيف العميق يستهلك كمية كبيرة من الحبر."
                     % before.status.maintenance_box_level)

        # ---- Send, once.
        current_route = route
        if current_route == "factory":
            clean_byte = self.factory_clean_byte(action, level, group)
            payload = factory_payload(self.model.rkey, CMD_CLEAN, bytes([clean_byte]))
            self.log("[*] إرسال أمر التنظيف إلى الفيرموير مباشرة (الأمر 0x84، المستوى %d)..." % clean_byte)
            run = self.device.run_command(payload)
            if not run.sent:
                out.phase = "send_failed" if run.device_found else "device_not_found"
                out.error = "تعذّر إرسال الأمر." if not run.error else run.error
                self.log("[!] " + out.error)
                return out
            out.sent = True
            out.reply = reply_text(run.reply)
            self.log("[i] رد الطابعة: %s" % (out.reply or "(لا يوجد)"))
            if out.reply and ":84:OK" not in out.reply:
                declined = ":84:NA" in out.reply
                if not declined:
                    out.phase = "send_failed"
                    out.error = "رفضت الطابعة الأمر (%s)." % out.reply
                    self.log("[!] " + out.error)
                    return out
                printers_own = action == "power" or level == "normal"
                out.fallback_from = "factory"
                current_route = "remote" if printers_own else "factory_print"
                out.route = current_route
                self.log("[!] لم يُنفَّذ شيء (رفض: %s). إعادة المحاولة كبيانات طباعة..." % out.reply)

        if current_route != "factory":
            if current_route == "factory_print":
                clean_byte = self.factory_clean_byte(action, level, group)
                body = action_body(self.model.rkey, CMD_CLEAN, bytes([clean_byte]))
                job = build_factory_job(body)
            elif action == "nozzle":
                job = build_job([nozzle_check_command()], prints_page=True)
            else:
                grp = 1 if group == "black" else 2 if group == "color" else 0
                job = build_job([head_clean_command(grp, action == "power")])
            job_name = {"nozzle": "فحص الفوهات", "power": "التنظيف العميق (شحن الحبر)"}.get(
                action, "تنظيف الرأس")
            self.log("[*] إرسال %s إلى الطابعة عبر بيانات الطباعة (%d بايت)..." % (job_name, len(job)))
            run = self.device.send_print_data(job)
            if not run.sent:
                out.phase = "send_failed" if run.device_found else "device_not_found"
                out.error = "لم تقبل الطابعة بيانات الطباعة." if not run.error else run.error
                self.log("[!] " + out.error)
                return out
            out.sent = True

        self._watch(action, out)

        # What it did to the pads: display only.
        counters = self.model.all_counters()
        if out.started and counters:
            after = self.device.read_state(self.model)
            out.after = after
            for spec in counters:
                was = spec.evaluate(out.before.values) if out.before else None
                now = spec.evaluate(after.values) if after.available else None
                if was is None or now is None or was.percent is None or now.percent is None:
                    continue
                self.log("[i] %s: %.1f%% -> %.1f%% (%d -> %d)"
                         % (spec.description, was.percent, now.percent, was.value, now.value))
        return out

    # -- watch loop ----------------------------------------------------------

    def _watch(self, action: str, out: MaintenanceOutcome):
        timeout = (self.CHARGE_TIMEOUT_S if action == "power"
                   else self.NOZZLE_TIMEOUT_S if action == "nozzle"
                   else self.CLEAN_TIMEOUT_S)
        sent_at = time.monotonic()
        print_data = out.route != "factory"
        self.log("[*] متابعة حالة الطابعة حتى انتهاء العمل...")
        silent = 0
        last_state = None

        while True:
            time.sleep(self.POLL_INTERVAL_MS / 1000.0)
            now = self.device.read_status(accept_plain_status=print_data)
            out.seconds = int(time.monotonic() - sent_at)

            if not now.available or not now.status.valid:
                if print_data and now.device_found:
                    if not out.silent_while_working:
                        self.log("[*] الطابعة لا تُجيب أثناء انشغالها بمهمة الطباعة؛ ما زال الانتظار جارياً...")
                    out.silent_while_working = True
                    out.started = True
                    silent = 0
                    if out.seconds >= timeout:
                        out.phase = "timed_out"
                        out.error = "لم تُجب الطابعة بعد %d ثانية." % timeout
                        self.log("[!] " + out.error)
                        return
                    continue
                silent += 1
                if silent >= self.SILENT_POLLS_ALLOWED:
                    out.phase = "error"
                    out.error = "توقفت الطابعة عن الاستجابة أثناء المتابعة."
                    self.log("[!] " + out.error)
                    return
                continue

            silent = 0
            st = now.status
            out.last_status = st
            if self.on_status:
                self.on_status(st)
            if self.on_progress:
                self.on_progress(st, out.seconds)
            if st.state_code != last_state:
                self.log("[%d ث] %s" % (out.seconds, st.describe()))
                last_state = st.state_code

            if st.has_error:
                out.phase = "error"
                out.error = "الطابعة تُبلّغ عن خطأ: %s." % st.error_name
                self.log("[!] " + out.error)
                return

            if st.state_code != STATE_IDLE:
                if not out.started:
                    self.log("[*] بدأت الطابعة العمل (%s)." % st.state_name)
                out.started = True
                if out.expected_seconds == 0 and st.cleaning_seconds > 0:
                    out.expected_seconds = st.cleaning_seconds
                    timeout = max(timeout, out.seconds + out.expected_seconds + self.EXPECTED_MARGIN_S)
                    self.log("[*] تتوقع الطابعة أن يستغرق ذلك نحو %d ثانية." % out.expected_seconds)
            elif out.started:
                out.phase = "done"
                out.success = True
                self.log("[✓] انتهت الطابعة بعد %d ثانية." % out.seconds)
                return

            if not out.started and out.seconds >= self.START_WINDOW_S:
                out.phase = "never_started"
                out.error = "استقبلت الطابعة الأمر لكنها لم تبدأ العمل (بقيت جاهزة IDLE)."
                self.log("[!] " + out.error)
                return

            if out.started and out.seconds >= timeout:
                out.phase = "timed_out"
                out.error = "ما زالت الطابعة تعمل بعد %d ثانية." % timeout
                self.log("[!] " + out.error)
                return


# ---------------------------------------------------------------------------
# Reset Pad: gates, backup, reset lifecycle (port of EWR's session.cpp)
# ---------------------------------------------------------------------------

RESET_SERVICE_REQUEST = 0x10
RESET_CARTRIDGE_OVERFLOW = 0x2C
STATE_BUSY = 0x02


@dataclass
class Blocker:
    error_name: str
    explanation: str = ""
    error_code: int = -1


@dataclass
class GateOverride:
    gate: str
    detail: str = ""
    error_code: int = -1


@dataclass
class Backup:
    model: str = ""
    target: str = ""
    created: str = ""
    transport: str = "usb"
    serial: str = ""
    address_length: int = 2
    bytes: List[Tuple[int, int]] = field(default_factory=list)   # (address, value); -1 = no reply

    def complete(self) -> bool:
        return all(v >= 0 for _, v in self.bytes)

    def answered(self) -> int:
        return sum(1 for _, v in self.bytes if v >= 0)


@dataclass
class ResetOutcome:
    phase: str = "not_started"     # not_started | aborted | device_not_found | write_failed | done | not_supported
    success: bool = False
    writes_verified: int = 0
    writes_total: int = 0
    alternate_key_used: bool = False
    committed: bool = True
    verification_ran: bool = False
    verify_mismatches: int = 0
    verify_unread: int = 0
    verify_unchanged: int = 0
    before: Optional[StateSnapshot] = None
    after: Optional[StateSnapshot] = None
    overrides: List[GateOverride] = field(default_factory=list)
    backup_taken: bool = False
    backup: Optional[Backup] = None
    backup_location: str = ""
    error: str = ""


def reset_gate(status: PrinterStatus, ink: bool = False) -> Optional[Blocker]:
    """Port of EWR's gates::Evaluate / EvaluateInk."""
    if ink and status.valid and status.has_error and status.error_code == ERR_INK_OUT:
        return None
    # A clean-looking BUSY report is not proof there is no blocker.
    if status.valid and not status.has_error and status.state_code == STATE_BUSY:
        return Blocker(
            "PRINTER BUSY",
            "الطابعة مشغولة الآن (تهيئة أو طباعة أو تنظيف)، والطابعة المشغولة قد تحجب "
            "الأخطاء النشطة (مثل INK OUT) من تقرير حالتها. انتظر حتى تصبح جاهزة ثم أعد المحاولة.")
    if status.valid and status.truncated and not status.has_error:
        return Blocker(
            "INCOMPLETE STATUS REPORT",
            "تقرير حالة الطابعة انقطع في منتصف حقل، وقد يكون الخطأ النشط ضمن ما لم يصل. "
            "أعد المحاولة على واجهة تُجيب بتقرير كامل.")
    if not status.valid or not status.has_error:
        return None
    if status.error_code in (RESET_SERVICE_REQUEST, RESET_CARTRIDGE_OVERFLOW):
        return None
    return Blocker(
        status.error_name or "ERROR",
        "الطابعة تُبلّغ عن خطأ %s (0x%02X)؛ الطابعات التي تعرض خطأً نشطاً عادةً ترفض التصفير. "
        "أزل الخطأ أولًا ثم أعد المحاولة." % (status.error_name, status.error_code),
        status.error_code)


def write_backup_file(backup: Backup, directory: str = BACKUP_DIR) -> str:
    """Saves the preflight bytes as JSON; returns the path, or "" on failure."""
    try:
        os.makedirs(directory, exist_ok=True)
        safe = "".join(ch if (ch.isascii() and (ch.isalnum() or ch in "-_")) else "_" for ch in backup.model)
        name = "backup-%s-%s.json" % (safe or "printer", time.strftime("%Y%m%d-%H%M%S", time.gmtime()))
        path = os.path.join(directory, name)
        data = {
            "model": backup.model,
            "target": backup.target,
            "created": backup.created,
            "transport": backup.transport,
            "serial": backup.serial,
            "address_length": backup.address_length,
            "bytes": [{"address": a, "value": v} for a, v in backup.bytes],
        }
        with open(path, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        return path
    except OSError:
        return ""


@dataclass
class _ResetFlow:
    writes: List[Tuple[int, int]] = field(default_factory=list)
    write_addresses: List[int] = field(default_factory=list)
    target: str = "waste"
    read_addresses: Optional[List[int]] = None
    verify_addresses: List[int] = field(default_factory=list)
    verify_values: List[int] = field(default_factory=list)
    ink: bool = False
    expected_error_note: str = ""
    counter_noun: str = "عدّاد"
    expected_value_noun: str = "قيمة التصفير"
    commit: bool = False
    require_preflight: bool = False


class ResetRunner:
    """The reset lifecycle over one PrinterModel: preflight read, gate
    policy, EEPROM writes, commit step, read-back verification.

    Hooks (all optional): on_blocker(Blocker) -> bool, confirm_write(snapshot)
    -> bool, save_backup(Backup) -> path or "", on_preflight(snapshot),
    on_verify(snapshot). An empty hook set is unattended: any blocker aborts."""

    def __init__(self, device: EpsonDevice, model: PrinterModel,
                 log: Optional[Callable[[str], None]] = None,
                 on_blocker: Optional[Callable[[Blocker], bool]] = None,
                 confirm_write: Optional[Callable[[StateSnapshot], bool]] = None,
                 save_backup: Optional[Callable[[Backup], str]] = None,
                 on_preflight: Optional[Callable[[StateSnapshot], None]] = None,
                 on_verify: Optional[Callable[[StateSnapshot], None]] = None):
        self.device = device
        self.model = model
        self.log = log or (lambda m: None)
        self.on_blocker = on_blocker
        self.confirm_write = confirm_write
        self.save_backup = save_backup if save_backup is not None else write_backup_file
        self.on_preflight = on_preflight
        self.on_verify = on_verify

    # -- waste pads ----------------------------------------------------------

    def reset(self) -> ResetOutcome:
        model = self.model
        if model.jig:
            out = ResetOutcome(phase="not_supported",
                               error="الطراز %s يُكتب في وضع JIG وهذا البرنامج لا يدعمه." % model.name)
            self.log("[!] " + out.error)
            return out
        if not model.has_resettable_counters():
            out = ResetOutcome(phase="not_supported",
                               error="الطراز %s لا يملك عناوين تصفير في قاعدة البيانات. لم يُرسل شيء." % model.name)
            self.log("[!] " + out.error)
            return out

        writes = model.writable_reset_pairs()
        if not writes:
            out = ResetOutcome(phase="not_supported",
                               error="لا يمكن كتابة أي من عناوين التصفير لهذا الطراز: خارج نطاق ذاكرته أو حقل عنوانه.")
            self.log("[!] " + out.error)
            return out

        self.log("[*] تجهيز تسلسل الكتابة الآمن للطراز %s (%d عملية كتابة)..." % (model.name, len(writes)))
        flow = _ResetFlow(
            writes=writes,
            write_addresses=[a for a, _ in writes],
            target="waste",
            verify_addresses=model.all_addresses(),
            verify_values=model.all_reset_values(),
            ink=False,
            expected_error_note=" - هذا هو خطأ امتلاء الوسادة الذي يزيله التصفير. المتابعة.",
            commit=model.has_close_ops(),
        )
        return self._run_lifecycle(flow)

    # -- cartridge ink (chipped models may not hold it) ----------------------

    def reset_ink(self) -> ResetOutcome:
        model = self.model
        if not model.has_ink_reset():
            out = ResetOutcome(phase="not_supported",
                               error="لا توجد خريطة حبر خراطيش لهذا الطراز في قاعدة البيانات.")
            self.log("[!] " + out.error)
            return out

        addresses = model.ink_addresses()
        resets = model.ink_reset_values()
        writes: List[Tuple[int, int]] = []
        for i, addr in enumerate(addresses):
            if i < len(resets) and addr <= model.mem_high and model.can_encode_write_address(addr):
                writes.append((addr, resets[i]))
        if not writes:
            out = ResetOutcome(phase="not_supported",
                               error="عناوين عدّادات الحبر لا يمكن ترميزها للكتابة على هذا الطراز.")
            self.log("[!] " + out.error)
            return out

        write_addresses = [a for a, _ in writes]
        flow = _ResetFlow(
            writes=writes,
            write_addresses=write_addresses,
            target="ink",
            read_addresses=write_addresses,
            verify_addresses=write_addresses,
            verify_values=[v for _, v in writes],
            ink=True,
            expected_error_note=" - الخرطوشة الفارغة هي بالضبط الحالة التي يزيلها هذا التصفير. المتابعة.",
            counter_noun="عدّاد حبر",
            commit=False,
            require_preflight=True,
        )
        out = self._run_lifecycle(flow)
        if out.success:
            self.log("[i] أطفئ الطابعة الآن وانتظر نحو 10 ثوانٍ ثم شغّلها وتحقّق من العدّادات. "
                     "إذا رجعت القيم القديمة فهذا الطراز يزامن الحبر من شرائح الخرطوشة.")
        return out

    # -- the shared lifecycle (EWR Session::RunLifecycle) --------------------

    def _run_lifecycle(self, flow: _ResetFlow) -> ResetOutcome:
        out = ResetOutcome()
        model = self.model
        log = self.log

        log("[*] القراءة الأولية: قراءة حالة الطابعة قبل الكتابة (قراءة فقط)...")
        out.before = self.device.read_state(model, flow.read_addresses)
        preflight_ran = out.before.available

        if preflight_ran:
            if self.on_preflight:
                self.on_preflight(out.before)

            blocker = reset_gate(out.before.status, ink=flow.ink)
            if blocker is not None:
                proceed = bool(self.on_blocker and self.on_blocker(blocker))
                if not proceed:
                    log("[i] أُلغي التنفيذ قبل أي كتابة على EEPROM. لم يتغيّر شيء.")
                    out.phase = "aborted"
                    out.error = "أُلغي التنفيذ بسبب خطأ نشط: %s." % blocker.error_name
                    return out
                out.overrides.append(GateOverride("blocker", blocker.error_name, blocker.error_code))
            elif out.before.status.valid and out.before.status.has_error:
                log("[i] الطابعة تُبلّغ عن %s%s" % (out.before.status.error_name, flow.expected_error_note))
        elif flow.require_preflight:
            log("[!] الطابعة لم تُجب على القراءة الأولية، وهذا التصفير لا يعمل دون قراءة أولية. لم يُرسل شيء.")
            out.phase = "not_started"
            out.error = "القراءة الأولية غير متاحة؛ هذا التصفير لا يعمل بدونها."
            return out
        else:
            log("[i] القراءة الأولية غير متاحة على هذه الطابعة - المتابعة بالتصفير.")

        if model.conflict:
            log("[!] قاعدة البيانات تُعلّم الطراز %s: مصادر مستقلة تختلف حول مسار الكتابة." % model.name)
            conflict = Blocker(
                "DATABASE CONFLICT",
                "المصادر المستقلة تختلف حول مسار كتابة EEPROM لهذا الطراز، وقد تكون القيم "
                "المشحونة خاطئة لبعض الوحدات. إن تابعت ونجح التحقق فالرجاء الإبلاغ عن الطراز.")
            proceed = bool(self.on_blocker and self.on_blocker(conflict))
            if not proceed:
                log("[i] أُلغي التنفيذ قبل أي كتابة على EEPROM. لم يتغيّر شيء.")
                out.phase = "aborted"
                out.error = "أُلغي التنفيذ بسبب تعارض في قاعدة البيانات."
                return out
            out.overrides.append(GateOverride("db_conflict", "", -1))

        if self.confirm_write and not self.confirm_write(out.before):
            log("[i] أُلغي التنفيذ قبل أي كتابة على EEPROM. لم يتغيّر شيء.")
            out.phase = "aborted"
            out.error = "أُلغي التصفير عند التأكيد النهائي."
            return out

        if preflight_ran:
            if not self._keep_backup(flow, out):
                return out
        else:
            log("[i] لا توجد نسخة احتياطية: الطابعة لم تُجب على القراءة الأولية، لا توجد قيم لحفظها.")

        log("[*] إرسال %d عملية كتابة إلى الطابعة..." % len(flow.writes))
        run = self.device.run_write_commands(model, flow.writes)
        if not run.device_found:
            log("[!] لم يُعثر على واجهة إبسون USB تُجيب. هل الطابعة تعمل ومتصلة؟")
            out.phase = "device_not_found"
            out.error = "لم تُجب أي واجهة إبسون USB."
            return out

        ex = run.exec
        out.alternate_key_used = ex.alternate_key_used
        out.writes_verified = ex.writes_verified
        out.writes_total = ex.writes_total

        def report_alternate_key():
            log("[i] الطابعة لم تقبل الكلمة المفتاحية الأساسية في قاعدة البيانات وقبلت البديلة ('wkey1').")

        if ex.alternate_key_used:
            report_alternate_key()

        if not ex.success:
            out.phase = "write_failed"
            out.error = ex.error
            return out

        out.success = True

        # Some firmwares only latch the new counter values once the flag byte
        # is rewritten afterwards.
        if flow.commit:
            out.committed = self._run_commit(flow, alternate_key_first=False)

        if preflight_ran:
            self._verify_readback(flow, out)

        # Acknowledged is not applied: some printers answer ':42:OK;' to any
        # key and keep their old values unless it is their own. When every
        # byte that disagrees still holds what the preflight read, the same
        # writes go once more with the model's second keyword.
        tried_alternate = ex.alternate_key_used
        primary_key_taken = False
        if (out.verify_mismatches > 0 and out.verify_unchanged == out.verify_mismatches
                and not tried_alternate and model.wkey1 and len(model.wkey1) == len(model.wkey)):
            log("[!] الطابعة أكّدت كل عمليات الكتابة، لكن %d %s أبقت على قيمتها القديمة. بعض الطابعات "
                "تردّ بهذه الطريقة على كلمة مفتاحية ليست لها، لذا تُعاد الكتابات بالكلمة البديلة ('wkey1')."
                % (out.verify_unchanged, flow.counter_noun))

            second = self.device.run_write_commands(model, flow.writes, alternate_key_first=True)
            tried_alternate = True

            if second.device_found and second.exec.writes_rejected > 0:
                # A printer that refuses the alternate keyword tells keys
                # apart, so its ':42:OK;' to the primary one was real.
                primary_key_taken = True
                log("[i] الطابعة رفضت الكلمة البديلة، إذن الأساسية كانت كلمتها: العدّادات تختلف لسبب آخر.")
            elif not second.device_found or not second.exec.success:
                out.success = False
                out.phase = "write_failed"
                out.error = (second.exec.error if (second.device_found and second.exec.error)
                             else "توقفت الطابعة عن الاستجابة قبل الكتابة بالكلمة البديلة.")
                return out
            else:
                out.writes_verified = second.exec.writes_verified
                out.writes_total = second.exec.writes_total
                if flow.commit:
                    out.committed = self._run_commit(flow, alternate_key_first=True)
                self._verify_readback(flow, out)
                if out.verification_ran and out.verify_mismatches == 0 and out.verify_unread == 0:
                    out.alternate_key_used = True
                    report_alternate_key()

        if out.verify_mismatches > 0:
            out.success = False
            out.error = ("أكّدت الطابعة الكتابات، لكن %d %s عادت من القراءة بدون %s."
                         % (out.verify_mismatches, flow.counter_noun, flow.expected_value_noun))
            if out.verify_unchanged == out.verify_mismatches and not primary_key_taken:
                if tried_alternate and model.wkey1:
                    out.error += (" أبقت على قيمها القديمة مع كلتا الكلمتين المفتاحيتين في قاعدة البيانات: "
                                  "لا واحدة منهما كلمة هذه الطابعة، أو أن فيرمويرها لا يقبل كتابة EEPROM.")
                else:
                    out.error += (" أبقت على قيمها القديمة، وهذه طريقة بعض الطابعات في الرد على كلمة ليست لها: "
                                  "قد تكون كلمة قاعدة البيانات ليست كلمة هذه الطابعة.")

        out.phase = "done"
        return out

    def _keep_backup(self, flow: _ResetFlow, out: ResetOutcome) -> bool:
        model = self.model
        backup = Backup(
            model=model.name,
            target=flow.target,
            created=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            transport="usb",
            serial=out.before.status.serial if out.before else "",
            address_length=model.write_address_length(),
        )
        seen = set()
        for addr in flow.write_addresses:
            if addr in seen:
                continue
            seen.add(addr)
            backup.bytes.append((addr, out.before.values.get(addr, -1)))
        out.backup = backup
        out.backup_taken = True
        total = len(backup.bytes)

        def ask_to_go_on(name: str, explanation: str, detail: str) -> bool:
            blocker = Blocker(name, explanation)
            if not (self.on_blocker and self.on_blocker(blocker)):
                self.log("[i] أُلغي التنفيذ قبل أي كتابة على EEPROM. لم يتغيّر شيء.")
                out.phase = "aborted"
                out.error = "أُلغي التنفيذ: " + ("النسخة الاحتياطية غير مكتملة." if detail == "incomplete"
                                                 else "تعذّر حفظ النسخة الاحتياطية.")
                return False
            out.overrides.append(GateOverride("backup", detail, -1))
            return True

        if not backup.complete():
            self.log("[!] القراءة الأولية أجابت عن %d من %d بايت التي ستُستبدل، فالنسخة الاحتياطية ناقصة."
                     % (backup.answered(), total))
            if not ask_to_go_on("BACKUP INCOMPLETE",
                                "إعادة المحاولة عادة تقرأ كل البايتات؛ النسخة الناقصة لا تستطيع إعادة ما ينقصها "
                                "إن لزم التراجع عن هذه الكتابة.",
                                "incomplete"):
                return False

        if self.save_backup is None:
            self.log("[*] نسخة احتياطية لـ %d بايت التي ستُستبدل: محفوظة عند المستضيف." % total)
            return True

        location = ""
        try:
            location = self.save_backup(backup) or ""
        except OSError:
            location = ""
        if location:
            out.backup_location = location
            self.log("[*] نسخة احتياطية لـ %d بايت التي ستُستبدل: %s" % (total, location))
            return True

        self.log("[!] تعذّر حفظ نسخة احتياطية لـ %d بايت التي ستُستبدل." % total)
        return ask_to_go_on("BACKUP NOT SAVED",
                            "بدونها لا يمكن التراجع عن هذه الكتابة. أفرغ بعض المساحة على القرص أو شغّل البرنامج "
                            "من مجلد يمكن الكتابة فيه ثم أعد المحاولة.",
                            "not_saved")

    def _run_commit(self, flow: _ResetFlow, alternate_key_first: bool) -> bool:
        model = self.model
        addresses: List[int] = []
        for op in model.close_ops:
            if (op.address not in addresses and op.address <= model.mem_high
                    and model.can_encode_write_address(op.address)):
                addresses.append(op.address)
        if not addresses:
            return True

        self.log("[*] خطوة الإغلاق: تثبيت قيم العدّادات الجديدة...")
        current = self.device.read_state(model, addresses)
        if not current.available:
            self.log("[!] تخطّي خطوة الإغلاق: الطابعة لم تُجب على استعلام القراءة.")
            return False

        writes: List[Tuple[int, int]] = []
        for op in model.close_ops:
            raw = current.values.get(op.address, -1)
            if raw < 0:
                self.log("[!] تخطّي خطوة الإغلاق: EEPROM 0x%04X لم تُجب." % op.address)
                return False
            updated = op.apply(raw)
            if updated != raw:
                writes.append((op.address, updated))

        if not writes:
            self.log("[i] خطوة الإغلاق: بايت العلامة يحمل القيمة المثبّتة أصلًا.")
            return True

        run = self.device.run_write_commands(model, writes, alternate_key_first=alternate_key_first)
        if run.device_found and run.exec.success:
            self.log("[✓] خطوة الإغلاق أكّدتها الطابعة.")
            return True

        self.log("[!] خطوة الإغلاق لم تكتمل (%s). إن رجعت العدّادات بعد إعادة التشغيل فالرجاء الإبلاغ عنها."
                 % (run.exec.error or "لا يوجد تأكيد"))
        return False

    def _verify_readback(self, flow: _ResetFlow, out: ResetOutcome) -> None:
        out.verification_ran = False
        out.verify_mismatches = 0
        out.verify_unread = 0
        out.verify_unchanged = 0

        self.log("[*] التحقق: إعادة قراءة %s من الطابعة..." % flow.counter_noun)
        out.after = self.device.read_state(self.model, flow.read_addresses)
        if not out.after.available or not out.after.values:
            self.log("[i] التحقق بإعادة القراءة غير متاح (الطابعة لم تُجب على استعلامات القراءة).")
            return
        out.verification_ran = True
        if self.on_verify:
            self.on_verify(out.after)

        before = out.before.values if out.before else {}
        for addr, value in out.after.values.items():
            expected = -1
            for k, verify_addr in enumerate(flow.verify_addresses):
                if k >= len(flow.verify_values):
                    break
                if verify_addr == addr:
                    expected = flow.verify_values[k]
                    break

            if value < 0:
                out.verify_unread += 1
            elif expected >= 0 and value != expected:
                out.verify_mismatches += 1
                if before.get(addr) == value:
                    out.verify_unchanged += 1

        if out.verify_mismatches == 0 and out.verify_unread == 0:
            self.log("[✓] التحقق بإعادة القراءة: كل %s يحمل الآن %s."
                     % (flow.counter_noun, flow.expected_value_noun))
        elif out.verify_mismatches > 0:
            self.log("[!] التحقق بإعادة القراءة: %d %s لا يطابق %s. أعد تشغيل الطابعة وافحص الحالة مرة أخرى."
                     % (out.verify_mismatches, flow.counter_noun, flow.expected_value_noun))
        else:
            self.log("[i] التحقق بإعادة القراءة غير مكتمل: %d %s لم تُجب."
                     % (out.verify_unread, flow.counter_noun))
