#!/usr/bin/env python3
"""Live contract & preset discovery for synapsDSP .synapsdsp modules."""

from __future__ import annotations

import ctypes
import re
from pathlib import Path
from typing import Any

DSP_ROOTS = [
    Path("/opt/synapsDSP/modules"),
    Path("/opt/synapsDSP/build"),
    Path("/opt/synapsDSP"),
]

_CACHE: dict[str, Any] = {"sig": None, "modules": []}


class ParamInfo(ctypes.Structure):
    _fields_ = [
        ("name", ctypes.c_char * 64),
        ("label", ctypes.c_char * 64),
        ("unit", ctypes.c_char * 16),
        ("group", ctypes.c_char * 64),
        ("min_val", ctypes.c_float),
        ("max_val", ctypes.c_float),
        ("default_val", ctypes.c_float),
        ("step_val", ctypes.c_float),
        ("curve", ctypes.c_uint32),
        ("flags", ctypes.c_uint32),
    ]


class IoSpec(ctypes.Structure):
    _fields_ = [
        ("audio_inputs", ctypes.c_uint32),
        ("audio_outputs", ctypes.c_uint32),
        ("mod_inputs", ctypes.c_uint32),
        ("mod_outputs", ctypes.c_uint32),
        ("max_block_size", ctypes.c_uint32),
    ]


class Api(ctypes.Structure):
    _fields_ = [
        ("abi_major", ctypes.c_uint32),
        ("abi_minor", ctypes.c_uint32),
        ("create", ctypes.c_void_p),
        ("destroy", ctypes.c_void_p),
        ("reset", ctypes.c_void_p),
        ("set_param", ctypes.c_void_p),
        ("get_param", ctypes.c_void_p),
        ("get_param_count", ctypes.c_void_p),
        ("get_param_info", ctypes.c_void_p),
        ("get_io_spec", ctypes.c_void_p),
        ("process", ctypes.c_void_p),
    ]


def _discover_so_files() -> list[Path]:
    found: dict[str, Path] = {}
    for root in DSP_ROOTS:
        if not root.exists():
            continue
        for p in root.rglob("*.so"):
            if not p.is_file():
                continue
            s = str(p)
            if "/bin/" in s and "linux_x86_64" not in s:
                continue
            found[str(p.resolve())] = p
    return sorted(found.values(), key=lambda x: str(x))


def _compute_sig(files: list[Path]) -> tuple:
    return tuple((str(p), p.stat().st_mtime_ns, p.stat().st_size) for p in files)


def _norm_name(text: str) -> str:
    s = Path(text).stem.lower()
    s = re.sub(r"\.synapsdsp$", "", s)
    s = re.sub(r"^(lib|synaps_)", "", s)
    s = re.sub(r"(_mod|_dsp)$", "", s)
    return s


def _inspect_contract(so_path: Path) -> dict[str, Any]:
    bundle_name = ""
    for parent in so_path.parents:
        if parent.name.endswith(".synapsdsp"):
            bundle_name = parent.name[: -len(".synapsdsp")]
            break
    norm = bundle_name or _norm_name(so_path.name)
    info: dict[str, Any] = {
        "id": norm,
        "name": norm,
        "file": so_path.name,
        "path": str(so_path),
        "abi": None,
        "io": {"in": 0, "out": 2, "mod_in": 0, "mod_out": 0},
        "params": [],
        "is_fx": any(k in norm.lower() for k in ("echo", "reverb", "delay", "chorus", "tape", "dub", "filter", "comp", "phaser", "duck", "saturator", "bitcrusher")),
    }
    try:
        lib = ctypes.CDLL(str(so_path))
        if not hasattr(lib, "synaps_dsp_get_api"):
            return info
        lib.synaps_dsp_get_api.restype = ctypes.POINTER(Api)
        api_ptr = lib.synaps_dsp_get_api()
        if not api_ptr:
            return info
        api = api_ptr.contents
        info["abi"] = f"{api.abi_major}.{api.abi_minor}"
        inst = ctypes.c_void_p()
        if api.create and api.destroy:
            create_fn = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_double, ctypes.c_uint32, ctypes.POINTER(ctypes.c_void_p))(api.create)
            destroy_fn = ctypes.CFUNCTYPE(None, ctypes.c_void_p)(api.destroy)
            if create_fn(48000.0, 1024, ctypes.byref(inst)) == 0 and inst.value:
                if api.get_io_spec:
                    io = IoSpec()
                    ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.POINTER(IoSpec))(api.get_io_spec)(inst, ctypes.byref(io))
                    info["io"] = {
                        "in": int(io.audio_inputs),
                        "out": int(io.audio_outputs),
                        "mod_in": int(io.mod_inputs),
                        "mod_out": int(io.mod_outputs),
                    }
                    if int(io.audio_inputs) > 0 and int(io.audio_outputs) > 0:
                        info["is_fx"] = True
                if api.get_param_count and api.get_param_info:
                    cnt = ctypes.CFUNCTYPE(ctypes.c_uint32, ctypes.c_void_p)(api.get_param_count)(inst)
                    info_fn = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32, ctypes.POINTER(ParamInfo))(api.get_param_info)
                    params = []
                    for i in range(min(int(cnt), 128)):
                        pi = ParamInfo()
                        if info_fn(inst, i, ctypes.byref(pi)) == 0:
                            pname = "".join(ch for ch in pi.name.decode("utf-8", errors="ignore") if ch.isprintable()).strip()
                            params.append({
                                "name": pname,
                                "unit": pi.unit.decode("utf-8", errors="ignore").rstrip("\x00"),
                                "min": float(pi.min_val),
                                "max": float(pi.max_val),
                                "default": float(pi.default_val),
                            })
                    info["params"] = params
                destroy_fn(inst)
    except Exception:
        pass
    return info



FX_NAME_TOKENS = (
    "chain_", "cloud_reverb", "stereo_delay", "tape_dub_echo", "diffus_kammer",
    "reverb", "delay", "chorus", "phaser", "comp", "duck", "saturator", "bitcrusher",
)

NON_ATMO_TOKENS = (
    "kick", "snare", "hat", "hihat", "perc", "drum", "analog_bd", "analog_sd",
    "synth_bd", "synth_sd", "ladder_bass", "chord_stab", "stab_chord",
    "dub_siren", "fm_blip", "hypnotic_arp", "lorenz_sub", "octomolar",
    "modal_rim_knock", "metallic_fm_bell", "membran_feld", "kaskaden_impuls",
    "koch_kante", "kryo_glas", "mechanica", "kalimba", "plaits_voice",
    "pulse_seq", "resonator", "resonator_bank", "sub_arp_plucked",
    "tibetan_bowls", "planetensynth", "spark", "rydberg_click", "sub_voice",
    "phasor_field", "chord", "bass", "pluck", "blip", "click", "stab",
    "mi_braids", "mi_plaits", "mi_rings", "mi_grids", "mi_marbles",
    "mi_peaks", "mi_tides", "mi_warps", "mi_elements",
)

ATMO_ALLOWLIST_FILE = Path("/opt/synapsBINAURAL/webadmin/atmo_allowlist.txt")
ATMO_DENYLIST_FILE = Path("/opt/synapsBINAURAL/webadmin/atmo_denylist.txt")


def _load_token_file(p: Path) -> set[str]:
    if not p.is_file():
        return set()
    return {
        line.strip().lower()
        for line in p.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    }

def classify_module(mod: dict[str, Any]) -> str:
    ident = " ".join(str(mod.get(k) or "") for k in ("id", "name", "file", "path")).lower()
    allow = _load_token_file(ATMO_ALLOWLIST_FILE)
    deny = _load_token_file(ATMO_DENYLIST_FILE)
    if any(t in ident for t in deny):
        return "instrument"
    if any(t in ident for t in FX_NAME_TOKENS):
        return "fx"
    if any(t in ident for t in allow):
        return "atmo"
    if any(t in ident for t in NON_ATMO_TOKENS):
        return "instrument"
    return "atmo"


def split_contracts(contracts: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    atmo: list[dict[str, Any]] = []
    fx: list[dict[str, Any]] = []
    for m in contracts:
        cat = classify_module(m)
        item = dict(m)
        if cat == "fx":
            item["is_fx"] = True
            fx.append(item)
        elif cat == "atmo":
            item["is_fx"] = False
            atmo.append(item)
    return atmo, fx


def get_contracts(force_refresh: bool = False) -> list[dict[str, Any]]:
    files = _discover_so_files()
    sig = _compute_sig(files)
    if not force_refresh and _CACHE["sig"] == sig and _CACHE["modules"]:
        return _CACHE["modules"]
    mods = [_inspect_contract(p) for p in files]
    _CACHE["sig"] = sig
    _CACHE["modules"] = mods
    return mods


def resolve_module_contract(name_or_path: str) -> dict[str, Any] | None:
    contracts = get_contracts()
    if not contracts:
        return None
    target = (name_or_path or "").strip()
    t_low = target.lower()
    t_norm = _norm_name(target)

    for c in contracts:
        if c["path"].lower() == t_low or c["file"].lower() == t_low:
            return c
    for c in contracts:
        if c["id"].lower() == t_norm or _norm_name(c["file"]) == t_norm:
            return c
    for c in contracts:
        if t_norm and (t_norm in c["id"].lower() or c["id"].lower() in t_norm):
            return c
    return None


def main() -> None:
    mods = get_contracts(force_refresh=True)
    abi_ok = sum(1 for m in mods if m["abi"])
    print(f"DISCOVERED_SO: {len(mods)} | ABI_OK: {abi_ok}")
    for m in mods[:15]:
        print(f"  {m['id']:24s} fx={str(m['is_fx']):5s} abi={str(m['abi']):4s} params={len(m['params']):2d} -> {m['path']}")


if __name__ == "__main__":
    main()
