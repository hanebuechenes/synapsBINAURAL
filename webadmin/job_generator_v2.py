#!/usr/bin/env python3
"""Multi-pass deterministic job generator for synaps_binaural_render."""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class MoodSpec:
    base_range: tuple[float, float]
    beat_range: tuple[float, float]
    drift_range: tuple[float, float]
    target_lufs: float
    true_peak: float
    bin_gain_db: float
    duck_binaural: bool
    dc_block: bool
    atmos_bias_db: float


MOOD_SPECS: dict[str, MoodSpec] = {
    "delta_tiefenstrom": MoodSpec((65.0, 130.0), (0.8, 3.8), (1.5, 4.5), -16.0, -1.0, -19.5, True, True, 1.5),
    "theta_drift": MoodSpec((95.0, 185.0), (4.0, 8.5), (2.5, 6.5), -16.0, -1.0, -20.5, True, True, 1.0),
    "biorhythm_focus": MoodSpec((120.0, 240.0), (5.0, 16.0), (3.0, 8.0), -15.5, -1.0, -19.0, True, True, 0.5),
    "gamma_focus": MoodSpec((140.0, 260.0), (14.0, 40.0), (4.0, 10.0), -15.0, -1.0, -18.2, False, True, -0.5),
    "night_decompression": MoodSpec((70.0, 140.0), (1.2, 6.0), (1.5, 5.0), -17.0, -1.5, -21.0, True, True, 2.0),
}


def _rng_unit(seed: int, salt: str, index: int = 0) -> float:
    digest = hashlib.blake2b(f"{seed}:{salt}:{index}".encode("utf-8"), digest_size=8).digest()
    val = int.from_bytes(digest, "big") / float((1 << 64) - 1)
    return max(0.0, min(1.0, val))


def _lerp(a: float, b: float, t: float) -> float:
    return a + (b - a) * t


def _smoothstep(edge0: float, edge1: float, x: float) -> float:
    if edge1 <= edge0:
        return 1.0 if x >= edge1 else 0.0
    t = max(0.0, min(1.0, (x - edge0) / (edge1 - edge0)))
    return t * t * (3.0 - 2.0 * t)


def _db_to_power(db: float) -> float:
    return 10.0 ** (db / 10.0)


def _power_to_db(power: float) -> float:
    return 10.0 * math.log10(max(power, 1e-12))


def _classify_module_role(name: str) -> str:
    low = name.lower()
    if any(k in low for k in ("echo", "reverb", "delay", "chorus", "tape", "dub", "filter", "comp")):
        return "fx"
    if any(k in low for k in ("sub", "drone", "pad", "tiefen", "anchor", "base", "magnetband")):
        return "anchor"
    if any(k in low for k in ("biorhythm", "pulse", "lfo", "arp", "clock")):
        return "motion"
    return "texture"


def resolve_mood_key(mood: str) -> str:
    key = (mood or "").strip().lower().replace(" ", "_").replace("-", "_")
    if "delta" in key:
        return "delta_tiefenstrom"
    if "theta" in key:
        return "theta_drift"
    if "gamma" in key:
        return "gamma_focus"
    if "night" in key or "sleep" in key:
        return "night_decompression"
    return "biorhythm_focus"


def pass1_build_timeline(spec: MoodSpec, seed: int, duration_s: int) -> dict[str, Any]:
    dur = max(60, int(duration_s))
    fade_in = int(round(_lerp(6.0, 24.0, _smoothstep(120.0, 3600.0, dur))))
    fade_out = int(round(_lerp(10.0, 36.0, _smoothstep(120.0, 3600.0, dur))))

    n_knots = max(4, min(9, 3 + dur // 600))
    b_min, b_max = spec.beat_range
    base_min, base_max = spec.base_range

    anchors = [0.0]
    for i in range(1, n_knots - 1):
        frac = i / float(n_knots - 1)
        jitter = (_rng_unit(seed, "knot_t", i) - 0.5) * (0.35 / n_knots)
        anchors.append(max(0.05, min(0.95, frac + jitter)))
    anchors.append(1.0)

    ramp: list[dict[str, Any]] = []
    for idx, frac in enumerate(anchors):
        t_sec = int(round(frac * dur))
        arch = math.sin(math.pi * frac)
        u = _rng_unit(seed, "beat_u", idx)
        target_u = _lerp(0.15, 0.85, arch) * 0.55 + u * 0.45
        beat_hz = round(_lerp(b_min, b_max, target_u), 2)
        curve = "cosine" if idx % 2 == 0 else "smoothstep"
        ramp.append({"t_sec": t_sec, "beat_hz": beat_hz, "curve": curve})

    base_hz = round(_lerp(base_min, base_max, 0.25 + 0.5 * _rng_unit(seed, "base_hz")), 1)
    drift_period = int(round(_lerp(120.0, 480.0, _rng_unit(seed, "drift_period"))))
    drift_hz = round(_lerp(spec.drift_range[0], spec.drift_range[1], _rng_unit(seed, "drift_hz")), 2)

    return {
        "duration_s": dur,
        "fade_in": fade_in,
        "fade_out": fade_out,
        "base_hz": base_hz,
        "drift_hz": drift_hz,
        "drift_period": drift_period,
        "beat_ramp": ramp,
    }


def pass2_shape_morph(spec: MoodSpec, timeline: dict[str, Any], seed: int) -> dict[str, Any]:
    beats = [pt["beat_hz"] for pt in timeline["beat_ramp"]]
    dur = timeline["duration_s"]
    base_hz = timeline["base_hz"]

    beat_min = round(max(0.5, min(beats) * 0.8), 2)
    beat_max = round(max(beats) * 1.15, 2)
    base_min = round(max(40.0, base_hz * 0.72), 1)
    base_max = round(base_hz * 1.38, 1)

    smooth_s = int(max(30, min(300, round(dur * 0.06))))
    depth = round(_lerp(0.15, 0.45, _rng_unit(seed, "morph_depth")), 2)
    ramp_blend = round(_lerp(0.2, 0.6, _rng_unit(seed, "ramp_blend")), 2)
    drift_max_hz = round(max(timeline["drift_hz"] * 1.35, spec.drift_range[1]), 2)

    return {
        "enabled": True,
        "depth": depth,
        "ramp_blend": ramp_blend,
        "smooth_s": smooth_s,
        "beat_min_hz": beat_min,
        "beat_max_hz": beat_max,
        "base_min_hz": base_min,
        "base_max_hz": base_max,
        "drift_max_hz": drift_max_hz,
        "seed_offset": int(100 + _rng_unit(seed, "seed_off") * 899),
    }


def pass3_balance_gains(
    spec: MoodSpec,
    modules: list[dict[str, Any]],
    duration_s: int,
    seed: int,
) -> tuple[float, list[dict[str, Any]]]:
    role_defaults = {
        "anchor": -13.2,
        "motion": -15.0,
        "texture": -17.4,
        "fx": -18.5,
    }
    length_trim = -1.1 * _smoothstep(900.0, 5400.0, duration_s)

    shaped: list[dict[str, Any]] = []
    total_power = _db_to_power(spec.bin_gain_db)

    for idx, mod in enumerate(modules):
        m = json.loads(json.dumps(mod))
        name = str(m.get("module") or m.get("name") or f"mod_{idx}")
        role = _classify_module_role(name)

        if role == "fx":
            wet = m.get("wet", 0.34)
            wet = max(0.14, min(0.58, float(wet) * (0.85 + 0.3 * _rng_unit(seed, "fx_wet", idx))))
            m["wet"] = round(wet, 2)
            m["smooth_s"] = int(max(45, min(210, duration_s * 0.045)))
            shaped.append(m)
            continue

        base_gain = role_defaults[role] + length_trim + spec.atmos_bias_db * (0.5 if role == "anchor" else 0.25)
        jitter = (_rng_unit(seed, "gain_jit", idx) - 0.5) * 2.2
        gain_db = max(-28.0, min(-8.5, base_gain + jitter))
        m["gain_db"] = round(gain_db, 1)
        m["mod_depth"] = round(_lerp(0.18, 0.45, _rng_unit(seed, "mdepth", idx)), 3)
        m["mod_rate"] = round(_lerp(0.012, 0.075, _rng_unit(seed, "mrate", idx)), 4)
        m["smooth_s"] = int(max(35, min(260, duration_s * 0.038)))
        m["seed_offset"] = int(_rng_unit(seed, "msoff", idx) * 999)
        total_power += _db_to_power(gain_db)
        shaped.append(m)

    budget_ceiling_db = -5.5
    total_db = _power_to_db(total_power)
    bin_gain_db = spec.bin_gain_db
    if total_db > budget_ceiling_db:
        delta_db = budget_ceiling_db - total_db
        bin_gain_db = max(-30.0, round(bin_gain_db + delta_db * 0.45, 1))
        for m in shaped:
            if "gain_db" in m:
                m["gain_db"] = round(max(-32.0, m["gain_db"] + delta_db * 0.55), 1)

    return bin_gain_db, shaped


def pass4_binaural_atmos_coupling(
    spec: MoodSpec,
    timeline: dict[str, Any],
    morph: dict[str, Any],
    bin_gain_db: float,
    modules: list[dict[str, Any]],
) -> tuple[bool, float, dict[str, Any]]:
    base_hz = float(timeline["base_hz"])
    low_band_factor = 1.0 - _smoothstep(75.0, 210.0, base_hz)

    duck_binaural = bool(spec.duck_binaural or low_band_factor > 0.55)
    coupled_bin_gain = round(max(-31.0, bin_gain_db - 1.4 * low_band_factor), 1)

    # Atmos-Module leicht entkoppeln, damit Binaural-Träger & Raum nicht kollidieren
    for m in modules:
        name = str(m.get("module") or m.get("name") or "")
        role = _classify_module_role(name)
        if role == "anchor" and "gain_db" in m:
            m["gain_db"] = round(min(-7.5, m["gain_db"] + 0.8 * low_band_factor), 1)
        elif role == "texture" and "gain_db" in m:
            m["gain_db"] = round(max(-30.0, m["gain_db"] - 0.6 * low_band_factor), 1)

    coupling_meta = {
        "low_band_factor": round(low_band_factor, 3),
        "duck_mode": "dynamic_carrier_duck" if duck_binaural else "open_carrier",
        "bin_trim_db": round(coupled_bin_gain - spec.bin_gain_db, 1),
    }
    morph_out = dict(morph)
    morph_out["atmos_coupling"] = coupling_meta
    return duck_binaural, coupled_bin_gain, morph_out


def pass5_spatial_and_cadence(
    modules: list[dict[str, Any]],
    duration_s: int,
    seed: int,
) -> list[dict[str, Any]]:
    role_pan_spread = {
        "anchor": 0.08,
        "motion": 0.24,
        "texture": 0.52,
        "fx": 0.0,
    }
    out: list[dict[str, Any]] = []
    for idx, mod in enumerate(modules):
        m = dict(mod)
        name = str(m.get("module") or m.get("name") or f"mod_{idx}")
        role = _classify_module_role(name)

        if role != "fx":
            sign = -1.0 if (idx % 2 == 0) else 1.0
            spread = role_pan_spread[role]
            jitter = _rng_unit(seed, "pan_v5", idx)
            m["pan"] = round(sign * spread * (0.35 + 0.65 * jitter), 2)

            # Gestaffelte Modulationsraten verhindern statische Schwebungs-Auslöschung
            base_rate = float(m.get("mod_rate", 0.03))
            rate_scale = 0.72 + 0.16 * (idx % 4)
            m["mod_rate"] = round(max(0.008, min(0.12, base_rate * rate_scale)), 4)

            # Längere Glättung auf Anker/Texturen, etwas straffer auf Motion
            base_smooth = int(m.get("smooth_s", 90))
            if role == "anchor":
                m["smooth_s"] = int(min(360, round(base_smooth * 1.25)))
            elif role == "texture":
                m["smooth_s"] = int(min(320, round(base_smooth * 1.1)))
        else:
            # FX-Wet sanft an Dauer koppeln
            wet = float(m.get("wet", 0.34))
            dur_factor = 0.92 + 0.14 * _smoothstep(600.0, 3600.0, duration_s)
            m["wet"] = round(max(0.12, min(0.62, wet * dur_factor)), 2)

        out.append(m)
    return out



def _pool_modules_by_role() -> tuple[list[str], list[str]]:
    atmo_names: list[str] = []
    fx_names: list[str] = []
    try:
        from synaps_contracts import get_contracts, split_contracts
        contracts = get_contracts(force_refresh=False) or []
        atmo_contracts, fx_contracts = split_contracts(contracts)
        for bucket, target in ((atmo_contracts, atmo_names), (fx_contracts, fx_names)):
            for c in bucket:
                if not isinstance(c, dict):
                    continue
                role = str(c.get("fx_role") or c.get("role") or "").lower()
                stem = Path(str(c.get("path") or c.get("file") or c.get("name") or c.get("id") or "")).stem.lower()
                stem = stem.removeprefix("lib").removesuffix("_mod").removesuffix("_dsp")
                if not stem:
                    continue
                if target is atmo_names:
                    if bool(c.get("is_fx")) or role in ("chain_fx", "fx_synth") or stem.startswith("chain_") or "diffus" in stem or "cloud_reverb" in stem:
                        continue
                    if role == "instrument":
                        continue
                    if stem not in target:
                        target.append(stem)
                else:
                    if role == "fx_synth" or "diffus" in stem:
                        continue
                    if stem not in target:
                        target.append(stem)
    except Exception:
        pass
    if not atmo_names:
        atmo_names = ["biorhythm", "solaris", "spacedrone", "aether", "spektral_streuung", "magnetband"]
    if not fx_names:
        fx_names = ["cloud_reverb", "chain_delay", "chain_filter", "chain_chorus", "tape_dub_echo"]
    return atmo_names, fx_names


def pass4_validate_and_assemble(
    mood: str = "theta_drift",
    duration_s: int = 3600,
    seed: int | None = None,
    base_modules: list[dict[str, Any]] | None = None,
    render_id: str | None = None,
    title: str | None = None,
) -> dict[str, Any]:
    spec_key = resolve_mood_key(mood)
    spec = MOOD_SPECS[spec_key]
    effective_seed = int(seed) if seed is not None else int(datetime.now(timezone.utc).timestamp()) % 100000

    timeline = pass1_build_timeline(spec, effective_seed, duration_s)
    morph = pass2_shape_morph(spec, timeline, effective_seed)

    if base_modules:
        raw_mods_in = list(base_modules)
    else:
        atmo_pool, fx_pool = _pool_modules_by_role()
        count = 3 + (effective_seed % 3)  # 3..5 verschiedene Atmo-Module
        start = effective_seed % max(1, len(atmo_pool))
        picked = []
        for i in range(len(atmo_pool)):
            cand = atmo_pool[(start + i * 7) % len(atmo_pool)]
            if cand not in picked:
                picked.append(cand)
            if len(picked) >= min(count, len(atmo_pool)):
                break
        raw_mods_in = [{"kind": "dsp", "module": name} for name in picked]
        insert_fx = fx_pool[effective_seed % len(fx_pool)]
        raw_mods_in.insert(1 if len(raw_mods_in) > 1 else 0, {"kind": "fx", "module": insert_fx, "wet": 0.32})
    seen_dsp = set()
    mods_in = []
    for entry in raw_mods_in:
        item = dict(entry)
        kind = str(item.get("kind") or "dsp").lower()
        mod_name = str(item.get("module") or item.get("name") or "").strip().lower()
        if kind != "fx" and mod_name:
            if mod_name in seen_dsp:
                continue
            seen_dsp.add(mod_name)
        mods_in.append(item)

    bin_gain_db, modules = pass3_balance_gains(spec, mods_in, timeline["duration_s"], effective_seed)
    duck_binaural, coupled_bin_gain, morph_coupled = pass4_binaural_atmos_coupling(
        spec, timeline, morph, bin_gain_db, modules
    )
    modules_final = pass5_spatial_and_cadence(modules, timeline["duration_s"], effective_seed)

    dsp_count = sum(1 for m in modules_final if str(m.get("kind") or "dsp").lower() != "fx")
    if dsp_count >= 3:
        for idx, m in enumerate(modules_final):
            if str(m.get("kind") or "dsp").lower() != "fx" and "gain_db" in m:
                try:
                    m["gain_db"] = round(min(float(m["gain_db"]), -16.5 - idx * 1.2), 2)
                except Exception:
                    pass

    rid = (render_id or f"bnr_{spec_key}_{effective_seed}").strip()
    return {
        "job_version": 2,
        "generated": datetime.now(timezone.utc).isoformat(),
        "mood": spec_key,
        "seed": effective_seed,
        "render_id": rid,
        "title": (title or f"{spec_key.replace('_', ' ').title()} · {effective_seed}").strip(),
        "master_fx": (lambda _fxp: [{"module": _fxp[(effective_seed + 3) % len(_fxp)], "wet": 0.25, "smart_morph": True, "morph_smooth_sec": 60}])(
            [m for m in _pool_modules_by_role()[1] if "diffus" not in str(m).lower()] or _pool_modules_by_role()[1]
        ),
        "passes": [
            "timeline_duration",
            "morph_curves",
            "gain_budget",
            "binaural_atmos_coupling",
            "spatial_cadence",
            "schema_guard",
        ],
        "sample_rate": 48000,
        "duration_s": timeline["duration_s"],
        "base_hz": timeline["base_hz"],
        "drift_hz": timeline["drift_hz"],
        "drift_period": timeline["drift_period"],
        "bin_gain_db": coupled_bin_gain,
        "target_lufs": spec.target_lufs,
        "true_peak": spec.true_peak,
        "fade_in": timeline["fade_in"],
        "fade_out": timeline["fade_out"],
        "dc_block": spec.dc_block,
        "duck_binaural": duck_binaural,
        "binaural_morph": morph_coupled,
        "beat_ramp": timeline["beat_ramp"],
        "modules": modules_final,
    }


def main() -> None:
    out = pass4_validate_and_assemble("theta_drift", 3600, 42091)
    Path("/tmp/preview_v2.job.json").write_text(json.dumps(out, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print("WROTE /tmp/preview_v2.job.json", "knots:", len(out["beat_ramp"]), "bin_gain_db:", out["bin_gain_db"])


if __name__ == "__main__":
    main()
