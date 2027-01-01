import ctypes
import json
import os
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

ROOT = Path("/opt/synapsBINAURAL")
PROFILES = ROOT / "profiles"
WAVES = ROOT / "waves"
JOBS = ROOT / "jobs"
PUBLISH_BIN = ROOT / "bin" / "publish_release.sh"
MAIL_RELEASE_DIR = "/srv/synapslabs/releases"
BIN = ROOT / "build" / "synaps_binaural_render"
DSP_ROOT = Path("/opt/synapsDSP/modules")
LOCK = threading.Lock()
STATE = {"running": False, "last_rc": None, "last_log": ""}


class ParamInfo(ctypes.Structure):
    _fields_ = [
        ("index", ctypes.c_uint32), ("id", ctypes.c_char * 64), ("name", ctypes.c_char * 64),
        ("unit", ctypes.c_char * 16), ("group", ctypes.c_char * 64), ("min_val", ctypes.c_float),
        ("max_val", ctypes.c_float), ("default_val", ctypes.c_float), ("step_val", ctypes.c_float),
        ("curve", ctypes.c_uint32), ("flags", ctypes.c_uint32),
    ]


class IoSpec(ctypes.Structure):
    _fields_ = [
        ("audio_inputs", ctypes.c_uint32), ("audio_outputs", ctypes.c_uint32),
        ("mod_inputs", ctypes.c_uint32), ("mod_outputs", ctypes.c_uint32),
        ("max_block_size", ctypes.c_uint32),
    ]


class Api(ctypes.Structure):
    _fields_ = [
        ("abi_major", ctypes.c_uint32), ("abi_minor", ctypes.c_uint32),
        ("create", ctypes.c_void_p), ("destroy", ctypes.c_void_p), ("reset", ctypes.c_void_p),
        ("set_sample_rate", ctypes.c_void_p), ("get_io_spec", ctypes.c_void_p),
        ("get_param_count", ctypes.c_void_p), ("get_param_info", ctypes.c_void_p),
        ("set_param", ctypes.c_void_p), ("get_param", ctypes.c_void_p), ("process", ctypes.c_void_p),
    ]


def inspect_so(so_path: str) -> dict:
    p = Path(so_path)
    if not p.is_file():
        return {"error": f"Nicht gefunden: {so_path}"}
    try:
        lib = ctypes.CDLL(str(p))
        lib.synaps_dsp_get_api.restype = ctypes.POINTER(Api)
        api = lib.synaps_dsp_get_api().contents
        inst = ctypes.c_void_p()
        create_fn = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_double, ctypes.c_uint32, ctypes.POINTER(ctypes.c_void_p))(api.create)
        destroy_fn = ctypes.CFUNCTYPE(None, ctypes.c_void_p)(api.destroy)
        if create_fn(48000.0, 1024, ctypes.byref(inst)) != 0 or not inst.value:
            return {"error": "create() fehlgeschlagen"}
        io_info = {"in": 0, "out": 2, "mod_in": 0, "mod_out": 0}
        if api.get_io_spec:
            io = IoSpec()
            ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.POINTER(IoSpec))(api.get_io_spec)(inst, ctypes.byref(io))
            io_info = {"in": io.audio_inputs, "out": io.audio_outputs, "mod_in": io.mod_inputs, "mod_out": io.mod_outputs}
        params = []
        if api.get_param_count and api.get_param_info:
            cnt = ctypes.CFUNCTYPE(ctypes.c_uint32, ctypes.c_void_p)(api.get_param_count)(inst)
            info_fn = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32, ctypes.POINTER(ParamInfo))(api.get_param_info)
            for i in range(cnt):
                pi = ParamInfo()
                if info_fn(inst, i, ctypes.byref(pi)) == 0:
                    params.append({
                        "index": i, "id": pi.id.decode(errors="ignore"), "name": pi.name.decode(errors="ignore"),
                        "unit": pi.unit.decode(errors="ignore"), "min": round(float(pi.min_val), 4),
                        "max": round(float(pi.max_val), 4), "default": round(float(pi.default_val), 4),
                        "step": round(float(pi.step_val), 4), "curve": int(pi.curve), "flags": int(pi.flags),
                    })
        destroy_fn(inst)
        return {"path": str(p), "io": io_info, "params": params}
    except Exception as e:
        return {"error": str(e)}


FX_EXCLUDE_TOKENS = (
    "kick", "snare", "hat", "perc", "drum", "rim", "clap", "tom", "cymbal",
    "bd", "sd", "bass", "sub", "synth", "voice", "kalimba", "grids", "marbles",
    "peaks", "plaits", "braids", "tides", "siren", "chord", "stab"
)


FX_SYNTH_MODULES = {"diffus_kammer"}

def classify_fx_role(mod_name: str, is_fx: bool) -> str:
    low = (mod_name or "").lower()
    if low in FX_SYNTH_MODULES or "diffus" in low:
        return "fx_synth"
    return "chain_fx" if is_fx else "synth"

def is_fx_module(mod_name: str, io_info: dict) -> bool:
    low = mod_name.lower()
    if any(tok in low for tok in FX_EXCLUDE_TOKENS):
        return False
    if low.startswith("chain_") or "reverb" in low or "delay" in low or "chorus" in low or "phaser" in low or "filter" in low or "comp" in low or "duck" in low or "saturator" in low or "bitcrusher" in low or "diffus" in low:
        return True
    if low in ("mi_clouds", "mi_warps", "mi_rings"):
        return True
    return io_info.get("in", 0) > 0 and io_info.get("out", 0) > 0

def _filter_binaural_modules(raw_modules: list) -> list:
    drum_or_inst_tokens = (
        "kick", "snare", "hat", "hihat", "perc", "analog_bd", "analog_sd",
        "synth_bd", "synth_sd", "ladder_bass", "chord_stab", "stab_chord",
        "dub_siren", "fm_blip", "hypnotic_arp",
    )
    fx_tokens = (
        "chain_", "cloud_reverb", "stereo_delay", "tape_dub_echo", "diffus_kammer",
    )
    out = []
    for m in raw_modules:
        if isinstance(m, dict):
            ident = " ".join(str(m.get(k) or "") for k in ("id", "name", "module", "file", "path")).lower()
            is_fx = bool(m.get("is_fx")) or any(t in ident for t in fx_tokens)
        else:
            ident = str(m or "").lower()
            is_fx = any(t in ident for t in fx_tokens)
        if is_fx or any(t in ident for t in drum_or_inst_tokens):
            continue
        out.append(m)
    return out

def list_modules() -> list:
    if not DSP_ROOT.exists():
        return []
    out = []
    for so in sorted(DSP_ROOT.glob("*.synapsdsp/bin/linux_x86_64/*.so")):
        mod_name = so.parts[-4].replace(".synapsdsp", "")
        io_info = {"in": 0, "out": 2}
        try:
            lib = ctypes.CDLL(str(so))
            lib.synaps_dsp_get_api.restype = ctypes.POINTER(Api)
            api = lib.synaps_dsp_get_api().contents
            inst = ctypes.c_void_p()
            if api.create and api.destroy and api.get_io_spec:
                rc = ctypes.CFUNCTYPE(ctypes.c_int, ctypes.c_double, ctypes.c_uint32, ctypes.POINTER(ctypes.c_void_p))(api.create)(48000.0, 1024, ctypes.byref(inst))
                if rc == 0 and inst.value:
                    io = IoSpec()
                    ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.POINTER(IoSpec))(api.get_io_spec)(inst, ctypes.byref(io))
                    io_info = {"in": int(io.audio_inputs), "out": int(io.audio_outputs)}
                    ctypes.CFUNCTYPE(None, ctypes.c_void_p)(api.destroy)(inst)
        except Exception:
            pass
        out.append({
            "name": mod_name,
            "file": so.name,
            "path": str(so),
            "is_fx": is_fx_module(mod_name, io_info),
            "fx_role": classify_fx_role(mod_name, is_fx_module(mod_name, io_info)),
            "io": io_info,
        })
    return out


HTML = r"""<!doctype html>
<meta charset="utf-8">
<title>synapsLABS Binaural Admin</title>
<style>
  :root{--bg:#0b0e13;--card:#131922;--card2:#0e131b;--line:#253142;--txt:#e6edf3;--mut:#8b9bb0;--ok:#22c55e}
  *{box-sizing:border-box}
  body{background:var(--bg);color:var(--txt);font:13px/1.45 ui-monospace,SFMono-Regular,Menlo,monospace;margin:18px}
  h2{margin:0 0 14px;font-size:18px}
  h3{margin:0 0 10px;font-size:13px;color:#c7d4e5;text-transform:uppercase;letter-spacing:.6px}
  .row{display:flex;gap:14px;flex-wrap:wrap;margin-bottom:14px}
  .card{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:14px;flex:1;min-width:340px}
  .grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(140px,1fr));gap:8px}
  label{display:flex;flex-direction:column;gap:3px;color:var(--mut);font-size:11px}
  button,select,input{background:#1b2432;color:var(--txt);border:1px solid #334358;border-radius:6px;padding:6px 9px;font:inherit}
  button{cursor:pointer}button:hover{background:#263448}
  button.primary{background:#1d4ed8;border-color:#2563eb}
  button.danger{background:#3f1d24;border-color:#7f1d1d;color:#fecaca}
  pre{background:#080b10;padding:12px;border-radius:6px;overflow:auto;white-space:pre-wrap;word-break:break-word;margin:0;border:1px solid #1d2633}
  #files{max-height:220px}#log{min-height:360px;max-height:60vh;font-size:12.5px}
  .src{background:var(--card2);border:1px solid var(--line);border-radius:6px;padding:10px;margin-bottom:10px}
  .fx{background:#090d14;border:1px dashed #2e3f57;border-radius:6px;padding:8px;margin-top:8px}
  .src-head{display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin-bottom:8px}
  .src-head select.modsel{flex:1;min-width:200px}
  .params-grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(175px,1fr));gap:6px;margin-top:8px;padding:8px;background:#080b10;border:1px solid #1e293b;border-radius:6px}
  .badge{display:inline-block;padding:2px 6px;border-radius:4px;background:#1e293b;color:#93c5fd;font-size:11px}
  .bar{display:flex;gap:8px;flex-wrap:wrap;align-items:center;margin-top:8px}
  .ramp-row{display:flex;gap:8px;align-items:center;margin-bottom:6px;flex-wrap:wrap}.ramp-row input{width:95px}
  svg.morph-svg{width:100%;height:64px;background:#080b10;border:1px solid #1e293b;border-radius:6px;margin-top:8px}

.top-header{grid-column:1/-1;flex:0 0 100%;display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:12px;padding:12px 16px;margin:0 0 14px 0;border:1px solid #2b3548;border-radius:10px;background:linear-gradient(135deg,#111722 0%,#162033 60%,#121a29 100%);width:100%;box-sizing:border-box}
.brand-title{font-size:17px;font-weight:700;color:#eef4ff}
.brand-sub{font-size:12px;color:#8fa3c4}
.status-pills{display:flex;flex-wrap:wrap;gap:8px;align-items:center}
.pill{display:inline-flex;align-items:center;gap:6px;padding:4px 10px;border-radius:999px;font-size:11px;font-weight:600;border:1px solid #2d3b52;background:#0e141f;color:#c7d4ea;text-decoration:none;white-space:nowrap}
.pill.ok{border-color:#1f6f50;color:#7ef0be;background:#0d241c}
.pill.bad{border-color:#7d2935;color:#ff9aa8;background:#280e14}
.sync-bar{display:flex;flex-wrap:wrap;gap:6px;gap:6px;margin-top:8px;padding-top:8px;border-top:1px solid #253044;align-items:center}
.sync-bar input,.sync-bar select{background:#0c111a;color:#e6eefc;border:1px solid #2d3a50;border-radius:6px;padding:6px 8px;font-size:12px;min-width:0}
.btn-sync{background:#185a43;border:1px solid #298a67;color:#eafff5;font-weight:600;cursor:pointer;border-radius:6px;padding:6px 12px;white-space:nowrap}
.out-toolbar{display:flex;flex-wrap:wrap;gap:6px;align-items:center;margin:8px 0}
.out-toolbar input,.out-toolbar select,.out-toolbar button{background:#0c111a;color:#e6eefc;border:1px solid #2d3a50;border-radius:6px;padding:5px 8px;font-size:12px}
.out-list{display:flex;flex-direction:column;gap:5px;max-height:380px;overflow:auto}
.out-name{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;color:#dce7f7;word-break:break-all}
.out-meta{font-size:11px;color:#899bb8;margin-top:2px}


.out-meta-bar{display:flex;flex-wrap:wrap;justify-content:space-between;gap:6px;font-size:11px;color:#8fa3c4;margin:4px 0 8px 0}
.out-group{border:1px solid #253349;border-radius:8px;background:#0c121c;margin-bottom:8px;overflow:hidden}
.out-group-title{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:12px;font-weight:700;color:#e7f0ff}
.out-group-sub{font-size:11px;color:#8da0be}
.out-badge{font-size:10px;padding:2px 6px;border-radius:999px;border:1px solid #334155;font-weight:700;letter-spacing:.02em}
.out-badge.ok{border-color:#2b7a5d;background:#12382b;color:#9cf5cf}
.out-badge.unsync{border-color:#9a6700;background:#332200;color:#ffd27d}
.out-summary-bar{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:6px;margin:6px 0 8px;font-size:11px;color:#9fb0c8}
.badge-zero{color:#ffbe6b;border:1px solid #7a5219;background:#291b08;border-radius:4px;padding:1px 5px;font-size:10px}


.out-tabs{display:flex;gap:6px;margin:6px 0 8px 0}
.out-tab{padding:5px 10px;border-radius:6px;border:1px solid #2d3b52;background:#0e141f;color:#b8c9e3;font-size:12px;font-weight:600;cursor:pointer}
.out-tab.active{background:#18304d;border-color:#4478b8;color:#eef5ff}
.mail-pkg{display:flex;justify-content:space-between;align-items:center;gap:8px;padding:7px 9px;border:1px solid #233247;border-radius:6px;background:#0d1420;font-size:12px}



/* --- synapsMASTER polish --- */
*,*::before,*::after{box-sizing:border-box}
body{font-size:12px;line-height:1.34;letter-spacing:.005em}
.card,.panel,.box{border-radius:8px;padding:10px 12px;min-width:0}
.card input,.card select,.panel input,.panel select{min-width:0;max-width:100%;height:26px;padding:3px 7px;font-size:11.5px}
h1,h2,h3{font-size:12px;letter-spacing:.04em;text-transform:uppercase;font-weight:700;margin:0 0 8px}
button,.btn{height:26px;padding:3px 9px;font-size:11px;border-radius:6px;font-weight:600;white-space:nowrap}
.out-summary-bar{display:flex;align-items:center;justify-content:space-between;gap:8px;margin:4px 0 6px;padding:4px 8px;border-radius:6px;background:#0a0f18;border:1px solid #1e2a3d;font-size:11px;color:#cbd5e1}
.out-group{border:1px solid #1d293b;border-radius:6px;background:#0a0f17;margin-bottom:5px;overflow:hidden}
.out-group-title{font-size:11px;font-weight:600}
.out-group-sub{font-size:10px;color:#8fa3c0}
.mod-card,.dsp-card{border-radius:8px;padding:8px 10px;margin-bottom:8px}




/* --- synapsBINAURAL outputs list canonical layout --- */
.out-group{border:1px solid #1e2a3d;border-radius:6px;background:#0a0f17;margin-bottom:6px;overflow:hidden}
.out-group-hdr{display:flex;align-items:center;justify-content:space-between;gap:8px;padding:6px 10px;background:#101826;border-bottom:1px solid #1d2a3d;min-width:0}
.out-group-hdr>div:first-child{flex:1 1 auto;min-width:0}
.out-group-title,.out-group-sub{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.out-group-files{display:flex;flex-direction:column;gap:4px;padding:6px;min-width:0}
.out-row{display:grid;grid-template-columns:minmax(0,1fr) auto;align-items:center;gap:8px;padding:5px 8px;border:1px solid #232f42;border-radius:6px;background:#0d131d;font-size:12px;min-width:0}
.out-row>div:first-child{min-width:0;overflow:hidden}
.out-name,.out-meta{display:block;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.out-actions{display:flex;align-items:center;justify-content:flex-end;gap:4px;flex-wrap:nowrap;flex-shrink:0}
.out-actions button,.out-actions a{display:inline-flex;align-items:center;justify-content:center;font-family:system-ui,-apple-system,sans-serif;font-size:11px;font-weight:600;padding:3px 8px;border-radius:5px;border:1px solid #32425c;background:#162032;color:#dce7f7;text-decoration:none;cursor:pointer;line-height:1.2;white-space:nowrap;flex-shrink:0}
.out-actions button.pub{border-color:#2b7a5d;background:#12382b;color:#9cf5cf}
.out-actions button.del{border-color:#7a313b;background:#331419;color:#ffadb8}
.out-actions button.warn{border-color:#9a6700;background:#332200;color:#ffd27d}


  .synaps-help-tip{
    position:fixed;z-index:99999;max-width:340px;padding:8px 10px;
    background:#0b1220;color:#e6eefc;border:1px solid #3b82f6;border-radius:6px;
    font:12px/1.4 ui-monospace,SFMono-Regular,Menlo,monospace;
    box-shadow:0 10px 28px rgba(0,0,0,.55);pointer-events:none;display:none;
  }
  .synaps-help-tip strong{color:#93c5fd;display:block;margin-bottom:2px;font-size:11px;text-transform:uppercase;}
  [data-help]{outline-offset:1px;}


  /* synapsDSP-inspiriertes Rack-Theme & resizable Log */
  :root{
    --rack-bg:#080b10;--rack-panel:#0d131c;--rack-panel-2:#121924;
    --rack-line:#223044;--rack-txt:#dce6f2;--rack-mut:#7e93ad;
    --rack-acc:#38bdf8;--rack-ok:#22c55e;--rack-warn:#f59e0b;--rack-err:#ef4444;
  }
  body.rack-mode{background:var(--rack-bg);color:var(--rack-txt);}
  body.rack-mode .card{background:var(--rack-panel);border-color:var(--rack-line);border-radius:6px;padding:10px;}
  .synaps-rack-bar{
    display:grid;grid-template-columns:repeat(auto-fit,minmax(260px,1fr));
    gap:10px;margin:10px 0 14px;
  }
  .synaps-rack-box{
    background:var(--rack-panel);border:1px solid var(--rack-line);border-radius:6px;padding:10px;
  }
  .synaps-rack-box h4{
    margin:0 0 8px;font-size:11px;letter-spacing:.7px;text-transform:uppercase;color:var(--rack-acc);
    display:flex;justify-content:space-between;align-items:center;
  }
  .synaps-kv{display:flex;justify-content:space-between;gap:8px;font-size:11px;padding:3px 0;border-bottom:1px solid rgba(34,48,68,.55);}
  .synaps-kv:last-child{border-bottom:0;}
  .synaps-pill{padding:1px 6px;border-radius:4px;font-size:10px;border:1px solid var(--rack-line);background:var(--rack-panel-2);}
  .synaps-pill.ok{color:var(--rack-ok);border-color:rgba(34,197,94,.45);}
  .synaps-pill.warn{color:var(--rack-warn);border-color:rgba(245,158,11,.45);}
  .synaps-list-scroll{max-height:190px;overflow:auto;font-size:11px;}
  .synaps-list-row{display:flex;justify-content:space-between;align-items:center;gap:6px;padding:4px 2px;border-bottom:1px solid rgba(34,48,68,.45);}
  .synaps-list-row button{padding:2px 6px;font-size:10px;}
  .synaps-log-dock{
    position:fixed;left:0;right:0;bottom:0;z-index:9990;
    background:#070a0f;border-top:1px solid #2b3c54;box-shadow:0 -8px 24px rgba(0,0,0,.6);
  }
  .synaps-log-resizer{
    height:7px;cursor:ns-resize;background:linear-gradient(90deg,#182436,#38bdf8 50%,#182436);
    opacity:.7;
  }
  .synaps-log-resizer:hover{opacity:1;}
  .synaps-log-head{
    display:flex;justify-content:space-between;align-items:center;gap:8px;
    padding:5px 10px;background:#0c121b;border-bottom:1px solid #1e2b3d;font-size:11px;
  }
  .synaps-log-body{
    height:150px;overflow:auto;padding:8px 10px;margin:0;
    font:11px/1.4 ui-monospace,SFMono-Regular,Menlo,monospace;color:#c7d5e6;white-space:pre-wrap;
  }
  body.rack-has-dock{padding-bottom:210px;}


  body.rack-ui{background:#080b10 !important;color:#dce6f2 !important;padding-bottom:220px;}
  .synaps-rack-strip{display:grid;grid-template-columns:repeat(3,minmax(260px,1fr));gap:10px;margin:10px 0 12px;}
  @media (max-width:1100px){.synaps-rack-strip{grid-template-columns:1fr;}}
  .synaps-rack-card{background:#0d131c;border:1px solid #223044;border-radius:6px;padding:9px 10px;}
  .synaps-rack-card h4{margin:0 0 7px;font-size:11px;letter-spacing:.7px;text-transform:uppercase;color:#38bdf8;display:flex;justify-content:space-between;align-items:center;}
  .synaps-rack-kv{display:flex;justify-content:space-between;gap:8px;font-size:11px;padding:3px 0;border-bottom:1px solid rgba(34,48,68,.55);}
  .synaps-rack-kv:last-child{border-bottom:0;}
  .synaps-rack-badge{padding:1px 6px;border-radius:4px;font-size:10px;border:1px solid #2a3b52;background:#121a26;color:#cbd5e1;}
  .synaps-rack-badge.ok{color:#22c55e;border-color:rgba(34,197,94,.45);}
  .synaps-rack-badge.warn{color:#f59e0b;border-color:rgba(245,158,11,.45);}
  .synaps-rack-scroll{max-height:155px;overflow:auto;font-size:11px;margin-top:4px;}
  .synaps-rack-row{display:flex;justify-content:space-between;align-items:center;gap:6px;padding:3px 2px;border-bottom:1px solid rgba(34,48,68,.4);}
  .synaps-rack-row button{padding:1px 6px;font-size:10px;}
  .synaps-dock{position:fixed;left:0;right:0;bottom:0;z-index:9995;background:#070a0f;border-top:1px solid #2b3c54;box-shadow:0 -8px 24px rgba(0,0,0,.65);}
  .synaps-dock-handle{height:7px;cursor:ns-resize;background:linear-gradient(90deg,#162233,#38bdf8 50%,#162233);}
  .synaps-dock-bar{display:flex;justify-content:space-between;align-items:center;gap:8px;padding:4px 10px;background:#0c121b;border-bottom:1px solid #1e2b3d;font-size:11px;}
  .synaps-dock-pre{height:150px;overflow:auto;padding:7px 10px;margin:0;font:11px/1.38 ui-monospace,SFMono-Regular,Menlo,monospace;color:#c7d5e6;white-space:pre-wrap;}
  .synaps-tip{position:fixed;z-index:99999;max-width:340px;padding:7px 10px;background:#0b1220;color:#e6eefc;border:1px solid #38bdf8;border-radius:6px;font:11.5px/1.38 ui-monospace,SFMono-Regular,Menlo,monospace;pointer-events:none;display:none;}


  /* === Echte Rack-Umstellung (Top-Strip -> 2-Spalten-Rack -> Bottom-Dock) === */
  body.rack-ui {
    display:flex !important;
    flex-direction:column !important;
    gap:8px !important;
    background:#06090e !important;
    color:#dce6f2 !important;
    padding:8px 10px 230px 10px !important;
  }
  body.rack-ui > .topbar,
  body.rack-ui > header { order:unset !important; margin:0 !important; }
  body.rack-ui > #synaps_rack_strip, #synaps_rack_strip { width:100% !important; max-width:100% !important; box-sizing:border-box !important; flex:0 0 auto !important; order:unset !important; margin:0 0 8px 0 !important; display:grid !important; visibility:visible !important; opacity:1 !important; min-height:130px !important; overflow-x:auto !important; grid-template-columns:repeat(3,minmax(0,1fr)) !important; gap:8px !important; }
  body.rack-ui > .wrap,
  body.rack-ui > .container,
  body.rack-ui > .grid,
  body.rack-ui > main {
    order:unset !important;
    display:grid !important;
    grid-template-columns:minmax(380px,1fr) minmax(420px,1.25fr) !important;
    gap:10px !important;
    align-items:start !important;
    max-width:none !important;
    width:100% !important;
  }
  @media (max-width:1180px){
    body.rack-ui > .wrap,
    body.rack-ui > .container,
    body.rack-ui > .grid,
    body.rack-ui > main { grid-template-columns:1fr !important; }
  }
  body.rack-ui .card,
  body.rack-ui .panel,
  body.rack-ui .box {
    background:#0b111a !important;
    border:1px solid #1e2d42 !important;
    border-radius:4px !important;
    padding:8px 10px !important;
  }
  body.rack-ui h2, body.rack-ui h3 {
    font-size:11px !important;
    letter-spacing:.07em !important;
    text-transform:uppercase !important;
    color:#38bdf8 !important;
    margin:0 0 6px 0 !important;
  }


  /* === Echtzeit-Parameter Rack-Block === */
  #synaps_rt_rack {
    width:100%; max-width:100%; box-sizing:border-box;
    background:#0c121b; border:1px solid #1f2e42; border-radius:4px;
    padding:8px 10px; margin:0 0 8px 0;
  }
  #synaps_rt_rack h4 {
    margin:0 0 8px 0; font-size:11px; letter-spacing:.06em; text-transform:uppercase;
    color:#38bdf8; display:flex; justify-content:space-between; align-items:center;
    border-bottom:1px solid #182435; padding-bottom:5px; gap:8px; flex-wrap:wrap;
  }
  .rt-controls { display:flex; align-items:center; gap:6px; flex-wrap:wrap; }
  .rt-grid {
    display:grid;
    grid-template-columns:repeat(auto-fill, minmax(190px, 1fr));
    gap:7px;
  }
  .rt-param {
    background:#080d14; border:1px solid #1c2a3e; border-radius:3px;
    padding:5px 7px; display:flex; flex-direction:column; gap:3px;
  }
  .rt-param-top {
    display:flex; justify-content:space-between; align-items:center;
    font-size:10.5px; color:#cbd5e1; gap:6px;
  }
  .rt-param-val { color:#38bdf8; font-weight:600; }
  .rt-param input[type="range"] {
    width:100%; margin:0; accent-color:#38bdf8; cursor:pointer;
  }
  /* Einheitliches Rack-Feeling für die bestehenden Hauptblöcke */
  body.rack-ui .card, body.rack-ui .panel, body.rack-ui .box {
    box-shadow:inset 0 1px 0 rgba(56,189,248,.06);
  }
  body.rack-ui .synaps-rack-card {
    box-shadow:inset 0 1px 0 rgba(56,189,248,.08);
  }


  /* === Untere Blöcke im einheitlichen Rack-Stil === */
  body.rack-ui .card,
  body.rack-ui .panel,
  body.rack-ui .box,
  body.rack-ui section.card,
  body.rack-ui .module-card,
  body.rack-ui .mod-box {
    background:linear-gradient(180deg,#0c131d 0%,#080d14 100%) !important;
    border:1px solid #1e3046 !important;
    border-radius:3px !important;
    box-shadow:inset 0 1px 0 rgba(56,189,248,.09),0 2px 6px rgba(0,0,0,.35) !important;
    padding:8px 10px !important;
  }
  body.rack-ui .card > h2,
  body.rack-ui .card > h3,
  body.rack-ui .panel > h2,
  body.rack-ui .panel > h3,
  body.rack-ui h2,
  body.rack-ui h3 {
    position:relative !important;
    margin:0 0 8px 0 !important;
    padding:0 0 5px 10px !important;
    font-size:10.5px !important;
    font-weight:700 !important;
    letter-spacing:.09em !important;
    text-transform:uppercase !important;
    color:#7dd3fc !important;
    border-bottom:1px solid #18273a !important;
  }
  body.rack-ui h2::before,
  body.rack-ui h3::before {
    content:"" !important;
    position:absolute !important;
    left:0 !important;
    top:2px !important;
    width:4px !important;
    height:10px !important;
    border-radius:1px !important;
    background:#38bdf8 !important;
    box-shadow:0 0 6px rgba(56,189,248,.55) !important;
  }
  body.rack-ui input[type="text"],
  body.rack-ui input[type="number"],
  body.rack-ui input[type="search"],
  body.rack-ui select,
  body.rack-ui textarea {
    background:#060a10 !important;
    color:#e2e8f0 !important;
    border:1px solid #22354d !important;
    border-radius:2px !important;
    padding:3px 6px !important;
    font-size:11px !important;
    box-shadow:inset 0 1px 2px rgba(0,0,0,.55) !important;
  }
  body.rack-ui input:focus,
  body.rack-ui select:focus,
  body.rack-ui textarea:focus {
    outline:none !important;
    border-color:#38bdf8 !important;
    box-shadow:0 0 0 1px rgba(56,189,248,.35) !important;
  }
  body.rack-ui button {
    background:linear-gradient(180deg,#152436 0%,#0d1724 100%) !important;
    color:#dbeafe !important;
    border:1px solid #2a4361 !important;
    border-radius:2px !important;
    font-size:10.5px !important;
    letter-spacing:.03em !important;
    transition:border-color .12s ease,background .12s ease !important;
  }
  body.rack-ui button:hover {
    border-color:#38bdf8 !important;
    background:linear-gradient(180deg,#1c324b 0%,#122133 100%) !important;
  }
  body.rack-ui .synaps-rack-badge {
    border-radius:2px !important;
    letter-spacing:.04em !important;
    font-size:10px !important;
  }


  /* === Profil oben, Rendering + 2-Block-Files (Lokal / Mail) === */
  #synaps_profile_rack,
  #synaps_render_rack,
  #synaps_files_local_rack,
  #synaps_files_mail_rack {
    background:linear-gradient(180deg,#0c131d 0%,#080d14 100%);
    border:1px solid #1e3046;
    border-radius:3px;
    padding:8px 10px;
    margin:0 0 8px 0;
    box-shadow:inset 0 1px 0 rgba(56,189,248,.09),0 2px 6px rgba(0,0,0,.35);
    min-width:0;
  }
  #synaps_profile_rack > h4,
  #synaps_render_rack > h4,
  #synaps_files_local_rack > h4,
  #synaps_files_mail_rack > h4 {
    position:relative;
    margin:0 0 8px 0;
    padding:0 0 5px 10px;
    font-size:10.5px;
    font-weight:700;
    letter-spacing:.09em;
    text-transform:uppercase;
    color:#7dd3fc;
    border-bottom:1px solid #18273a;
    display:flex;
    justify-content:space-between;
    align-items:center;
  }
  #synaps_profile_rack > h4::before,
  #synaps_render_rack > h4::before,
  #synaps_files_local_rack > h4::before,
  #synaps_files_mail_rack > h4::before {
    content:"";
    position:absolute;
    left:0;
    top:2px;
    width:4px;
    height:10px;
    border-radius:1px;
    background:#38bdf8;
    box-shadow:0 0 6px rgba(56,189,248,.55);
  }
  #synaps_files_split_grid {
    display:grid;
    grid-template-columns:repeat(2,minmax(0,1fr));
    gap:8px;
    margin:0 0 8px 0;
  }
  @media (max-width: 1100px) {
    #synaps_files_split_grid { grid-template-columns:1fr; }
  }


  .synaps-subbar {
    display:flex; flex-wrap:wrap; align-items:center; gap:6px;
    padding:6px 8px; margin:0 0 7px 0;
    background:#070c13; border:1px solid #18273a; border-radius:2px;
  }
  .synaps-subbar-label {
    font-size:10px; text-transform:uppercase; letter-spacing:.08em;
    color:#64748b; margin-right:4px;
  }
  .synaps-mail-row {
    display:flex; justify-content:space-between; align-items:center; gap:8px;
    padding:5px 7px; margin-bottom:5px;
    background:#0a1019; border:1px solid #1b2b40; border-radius:2px;
    font-size:11px;
  }
  .synaps-mail-meta { color:#94a3b8; font-size:10px; white-space:nowrap; }


  /* === 50/50 Rack-Reihen oben + Files Lokal/Mail === */
  .synaps-pair-grid {
    display:grid;
    grid-template-columns:repeat(2,minmax(0,1fr));
    gap:8px;
    margin:0 0 8px 0;
    align-items:stretch;
  }
  .synaps-pair-grid > div {
    margin:0 !important;
    min-width:0;
  }
  #synaps_files_split_grid {
    display:grid;
    grid-template-columns:repeat(2,minmax(0,1fr));
    gap:8px;
    margin:0 0 8px 0;
    align-items:start;
  }
  @media (max-width: 1100px) {
    .synaps-pair-grid,
    #synaps_files_split_grid { grid-template-columns:1fr; }
  }


  /* === Lesbarkeit, Wrap & Mail-Rack Fix === */
  .synaps-subbar select,
  .synaps-subbar input[type="text"],
  .synaps-subbar input[type="number"] {
    min-width: 0;
    flex: 1 1 150px;
    max-width: 100%;
  }
  .synaps-subbar button {
    flex: 0 0 auto;
    white-space: nowrap;
  }
  .synaps-mail-row {
    display: flex;
    flex-wrap: wrap;
    justify-content: space-between;
    align-items: center;
    gap: 6px;
    padding: 5px 8px;
    margin-bottom: 5px;
    background: #0a1019;
    border: 1px solid #1b2b40;
    border-radius: 2px;
    font-size: 11px;
  }
  .synaps-mail-name {
    flex: 1 1 220px;
    min-width: 0;
    word-break: break-all;
    color: #e2e8f0;
    font-family: monospace;
  }
  #synaps_files_local_rack .row,
  #synaps_files_local_rack .item,
  #synaps_files_local_rack [class*="file"],
  #synaps_files_local_rack [class*="pkg"] {
    min-width: 0;
    overflow-wrap: anywhere;
  }


  #synaps_job_status_bar {
    display:flex; flex-wrap:wrap; align-items:center; gap:8px;
    padding:5px 8px; margin:6px 0 0 0;
    background:#070c13; border:1px solid #1e3046; border-radius:2px;
    font-size:11px; color:#cbd5e1;
  }
  .synaps-led { width:8px; height:8px; border-radius:50%; background:#475569; flex:0 0 auto; display:inline-block; }
  .synaps-led.run { background:#38bdf8; box-shadow:0 0 8px rgba(56,189,248,.9); animation:synapsPulse 1.1s ease-in-out infinite; }
  .synaps-led.ok { background:#22c55e; box-shadow:0 0 6px rgba(34,197,94,.6); }
  @keyframes synapsPulse { 0%,100% { opacity:1; transform:scale(1); } 50% { opacity:.35; transform:scale(.85); } }

</style>

<header class="top-header" style="grid-column:1/-1;margin-bottom:14px;">
  <div>
    <div class="brand-title">synapsLABS Binaural Admin <span class="badge">audio:8096</span></div>
    <div class="brand-sub">Audio Render &middot; NFS Sync &middot; synapsBRAIN Catalog &amp; Downloads</div>
  </div>
  <div class="status-pills">
    <span id="pill-pg" class="pill ok">PG: synaps_brain OK</span>
    <span id="pill-tun" class="pill ok">Tunnel :18787: UP</span>
    <span id="pill-mail" class="pill ok">Mail Sync: OK</span>
    <a class="pill" href="https://synapslabs.de/audio/" target="_blank" rel="noopener">Shop /audio/</a>
    <a class="pill" href="https://synapslabs.de/downloads/?category=binaural" target="_blank" rel="noopener">Downloads</a>
  </div>
</header>

<div class="row">
  <div class="card">
    <h3>Profil & Render</h3>
    <div class="bar" style="margin-top:0">
      <select id="prof" onchange="loadProfile()" style="min-width:210px;max-width:100%"></select>
      <input id="dur" type="number" value="180" min="10" max="14400" style="width:85px"> s
      <button onclick="runJob(false)">Test/Render FLAC</button>
      <button class="primary" onclick="runJob(true)">Render + 60s MP3 + NFS Sync</button>
    </div>
    <div class="bar" style="margin-top:8px">
      <label style="flex-direction:row;align-items:center;gap:6px;color:var(--mut);font-size:12px">
        Job-File
        <select id="jobfile" style="min-width:210px;max-width:100%"></select>
      </label>
      <button onclick="loadJobFile()">Job laden</button> <button onclick="renderSelectedJob()">Job rendern</button>
      <input id="job_name" placeholder="name.job.json" style="width:185px">
      <button onclick="saveJobFile()">Job speichern</button>
<div class="sync-bar">
  <input id="pub_release_id" placeholder="release_id (z.B. bnr_delta_tiefenstrom_01)">
  <select id="pub_mode"><option value="free">free</option><option value="paid">paid</option><option value="draft">draft</option></select>
  <input id="pub_price_cents" type="number" min="0" value="0" autocomplete="off" placeholder="Cent">
  <input id="pub_title" placeholder="Titel (optional)">
  <button class="btn-sync" type="button" onclick="publishCurrentRelease()">Sync → DB &amp; DL</button>
</div>
<div style="display:flex;flex-wrap:wrap;gap:6px;margin-top:8px;align-items:center;">
  <select id="gen_mood" style="background:#0c111a;color:#e6eefc;border:1px solid #2d3a50;border-radius:6px;padding:6px 8px;font-size:12px;">
    <option value="theta_drift">Theta Drift</option>
    <option value="delta_tiefenstrom">Delta Tiefenstrom</option>
    <option value="deep_sleep">Deep Sleep</option>
    <option value="focus">Focus Flow</option>
    <option value="dub_space">Dub Space</option>
  </select>
  <input id="gen_seed" type="number" step="1" min="0" placeholder="Seed (auto)" style="width:110px;background:#0c111a;color:#e6eefc;border:1px solid #2d3a50;border-radius:6px;padding:6px 8px;font-size:12px;">
  <button type="button" onclick="generateAndLoadJob()" style="background:#1c3b63;color:#eef6ff;border:1px solid #4c82c4;border-radius:6px;padding:6px 10px;font-size:12px;font-weight:600;cursor:pointer;">Job generieren &amp; laden</button>
</div>


      <span id="job_msg" style="color:var(--ok);font-size:12px"></span>
    </div>
    <p id="status" style="margin:10px 0 0;color:var(--mut)">Bereit</p>
  </div>
  <div class="card">
    <h3>Outputs (./waves)</h3>
<div class="out-summary-bar" id="out_summary_bar">
  <span id="out_counts">Lade…</span>
  
</div>
<div class="out-toolbar">
  <input id="out_filter" placeholder="Filter…" onfocus="this.dataset.userTyped='1'" oninput="renderOutputs()">
  <select id="out_ext" onchange="renderOutputs()">
    <option value="">ALLE</option><option value=".flac">FLAC</option><option value=".mp3">MP3</option><option value=".wav">WAV</option><option value=".json">JSON</option>
  </select>
  <select id="out_sort" onchange="renderOutputs()">
    <option value="mtime">Neueste</option><option value="size">Größe</option><option value="name">Name</option>
  </select>
  <button type="button" onclick="refreshOutputs()">Refresh</button>
</div>

<div class="out-meta-bar">
  <span id="out_summary">Lade Outputs…</span>
  <span style="display:flex;gap:6px;">
    <select id="out_view_mode" onchange="renderOutputs()" style="background:#0c111a;color:#e6eefc;border:1px solid #2d3a50;border-radius:5px;padding:2px 6px;font-size:11px;">
      <option value="grouped">Gruppiert</option>
      <option value="flat">Flach</option>
    </select>
    <button type="button" onclick="toggleZeroOnly()" style="background:#0c111a;color:#ffd089;border:1px solid #6b4b1a;border-radius:5px;padding:2px 7px;font-size:11px;cursor:pointer;">0-KB Filter</button>
  </span>
</div>
<div id="out_list" class="out-list"></div>
<script>
(function(){
  const list = document.getElementById("out_list");
  if (!list || !list.parentElement) return;
  for (const el of Array.from(list.parentElement.children)) {
    if (el.classList.contains("out-toolbar") || el.classList.contains("out-meta-bar") || el.id === "out_list" || el.tagName === "H3") continue;
    if (el.tagName === "PRE" || (el.tagName === "DIV" && !el.querySelector("input,select,button"))) {
      el.style.display = "none";
    }
  }
})();
</script>


    
<div class="out-tabs">
  <button id="tab-waves" class="out-tab active" type="button" onclick="switchOutTab('waves')">Waves (./waves)</button>
  <button id="tab-mail" class="out-tab" type="button" onclick="switchOutTab('mail')">Mail Releases (.zip)</button>
</div>
<div id="panel-waves">
  <div id="out_list" class="out-list"></div>
</div>
<div id="panel-mail" style="display:none;">
  <div class="out-meta-bar">
    <span id="mail_summary">Lade Mail-Pakete…</span>
    <button type="button" onclick="refreshMailReleases()" style="background:#0c111a;color:#e6eefc;border:1px solid #2d3a50;border-radius:5px;padding:2px 7px;font-size:11px;cursor:pointer;">Mail prüfen</button>
  </div>
  <div id="mail_list" class="out-list"></div>
</div>

  </div>
</div>

<div class="row">
  <div class="card" style="flex:1.05">
    <h3>Binaural & Master Optionen</h3>
    
<div class="grid">
      <label>Render-ID <input id="p_id"></label>
      <label>Titel <input id="p_title"></label>
      <label>Seed <input id="p_seed" type="number"></label>
      <label>Sample Rate <input id="p_sr" type="number" step="100"></label>
      <label>Duration (s) <input id="p_dur" type="number"></label>
      <label>Base Hz <input id="p_base_hz" type="number" step="0.5"></label>
      <label>Drift Hz <input id="p_drift_hz" type="number" step="0.1"></label>
      <label>Drift Period <input id="p_drift_period" type="number"></label>
      <label>Bin Gain (dB) <input id="p_bin_gain" type="number" step="0.5"></label>
      <label>Target LUFS <input id="p_lufs" type="number" step="0.5"></label>
      <label>True Peak <input id="p_tp" type="number" step="0.1"></label>
      <label>Fade In <input id="p_fi" type="number"></label>
      <label>Fade Out <input id="p_fo" type="number"></label>
    </div>
    <div class="bar">
      <label style="flex-direction:row;align-items:center;gap:6px;color:var(--txt)"><input id="p_dc" type="checkbox"> DC-Block</label>
      <label style="flex-direction:row;align-items:center;gap:6px;color:var(--txt)"><input id="p_duck" type="checkbox"> Duck Binaural</label>
    </div>

        <h3 style="margin-top:14px">Binaural Morph (sinnvolle Korridore)</h3>
    <div class="bar" style="margin-top:4px">
      <label style="flex-direction:row;align-items:center;gap:6px;color:var(--txt)"><input id="bm_en" type="checkbox"> Aktiv</label>
    </div>
    <div class="grid" style="margin-top:6px">
      <label>Depth (0..1) <input id="bm_depth" type="number" step="0.05" min="0" max="1" value="0.25"></label>
      <label>Ramp Blend <input id="bm_blend" type="number" step="0.05" min="0" max="0.75" value="0.25"></label>
      <label>Smooth (s) <input id="bm_smooth" type="number" step="10" min="15" max="1800" value="120"></label>
      <label>Beat Min Hz <input id="bm_bmin" type="number" step="0.5" min="1" max="35" value="2.0"></label>
      <label>Beat Max Hz <input id="bm_bmax" type="number" step="0.5" min="1.5" max="40" value="18.0"></label>
      <label>Base Min Hz <input id="bm_cmin" type="number" step="5" min="80" max="240" value="120"></label>
      <label>Base Max Hz <input id="bm_cmax" type="number" step="5" min="120" max="360" value="240"></label>
      <label>Drift Max Hz <input id="bm_dmax" type="number" step="0.5" min="0" max="15" value="8.0"></label>
      <label>Seed Offset <input id="bm_seed" type="number" step="1" value="777"></label>
    </div>

    <h3 style="margin-top:14px">Beat Ramp <button onclick="addRampPoint()" style="margin-left:8px;padding:3px 8px">+ Punkt</button></h3>
    <div id="ramp_list"></div>

    <h3 style="margin-top:14px">Master FX Chain <button onclick="addMasterFx()" style="margin-left:8px;padding:3px 8px">+ Master FX</button></h3>
    <div id="master_fx_list"></div>

    <div class="bar" style="margin-top:12px">
      <button class="primary" onclick="saveProfile(false)">Profil speichern</button>
      <input id="save_as" placeholder="neuer_name.json" style="width:170px">
      <button onclick="saveProfile(true)">Speichern als...</button>
      <span id="save_msg" style="color:var(--ok)"></span>
    </div>
  </div>

  <div class="card" style="flex:1.65">
    <h3>synapsDSP Module, FX-Inserts & Morphspuren <button onclick="addSource()" style="margin-left:8px;padding:3px 8px">+ Modul hinzufügen</button></h3>
    <div id="sources_list"></div>
  </div>
</div>

<div class="card">
  <h3>Log (Live)</h3>
  <pre id="log">(noch kein Log)</pre>
</div>

<script>
let MODULES = [];
let CURRENT = null;
let INSPECTED = {};

function hash01(seed, k){
  let x = (BigInt(seed) ^ (BigInt(k) * 0x517cc1b727220a95n)) & 0xffffffffffffffffn;
  x = ((x ^ (x >> 30n)) * 0xbf58476d1ce4e5b9n) & 0xffffffffffffffffn;
  x = ((x ^ (x >> 27n)) * 0x94d049bb133111ebn) & 0xffffffffffffffffn;
  x = (x ^ (x >> 31n)) & 0xffffffffn;
  return Number(x) / 4294967296.0;
}

function morphCurveSvg(obj){
  const seed = Number(document.getElementById('p_seed').value || 42091) ^ ((Number(obj.morph_seed_offset || 0) * 2654435761) >>> 0);
  const depth = Number(obj.mod_depth ?? 0.35);
  const dur = Math.max(60, Number(document.getElementById('p_dur').value || 1800));
  const colors = ['#38bdf8', '#a78bfa', '#34d399', '#fbbf24'];
  let paths = [];
  for(let p=0; p<4; p++){
    const pseed = (seed ^ ((p+1)*0x9e3779b9)) >>> 0;
    const a0 = 0.25 + 0.5*hash01(pseed, 3), a1 = 0.20 + 0.55*hash01(pseed, 4), ph = hash01(pseed, 1) * Math.PI * 2;
    let pts = [];
    for(let k=0; k<=36; k++){
      const prog = k/36, t = prog * dur;
      const macro = a0 + (a1 - a0) * (0.5 - 0.5 * Math.cos(Math.PI * prog));
      const lfo = Math.sin(2*Math.PI*(obj.mod_rate_hz||0.035)*(0.5+p*0.25)*t + ph);
      const u = Math.max(0.05, Math.min(0.95, macro + depth * 0.45 * lfo));
      pts.push(`${k===0?'M':'L'}${(prog*560).toFixed(1)},${((1-u)*54+5).toFixed(1)}`);
    }
    paths.push(`<path d="${pts.join(' ')}" fill="none" stroke="${colors[p]}" stroke-width="1.5" opacity="0.88"/>`);
  }
  return `<svg class="morph-svg" viewBox="0 0 560 64">${paths.join('')}</svg>`;
}

function fxSlotHtml(fx, refExpr, keyTag){
  fx.param_overrides = fx.param_overrides || {};
  const _rawFx = (Array.isArray(window.FX_MODULES) && window.FX_MODULES.length) ? window.FX_MODULES : MODULES.filter(m => m.is_fx);
  const fxMods = (typeof tag === 'string' && tag.startsWith('m:')) ? _rawFx.filter(m => (m.fx_role || 'chain_fx') === 'chain_fx') : _rawFx;
  const opts = fxMods.map(m => `<option value="${m.path}" ${fx.path===m.path?'selected':''}>${m.name} (${m.file})</option>`).join('');
  const insp = INSPECTED[fx.path];
  let pHtml = '';
  if(insp && insp.params){
    pHtml = `<div class="params-grid">` + insp.params.map(p => {
      const cur = fx.param_overrides[p.id] ?? p.default;
      return `<label>${p.id} (${p.min}..${p.max} ${p.unit})
        <input type="number" step="${p.step||0.01}" value="${cur}" onchange="${refExpr}.param_overrides['${p.id}']=Number(this.value)">
      </label>`;
    }).join('') + `</div>`;
  }
  return `
  <div class="fx">
    <div class="src-head">
      <span class="badge">FX</span>
      <select class="modsel" onchange="${refExpr}.path=this.value;renderAll()"><option value="">-- FX Modul --</option>${opts}</select>
      <label style="flex-direction:row;align-items:center;gap:4px;color:var(--txt)">
        <input type="checkbox" ${fx.smart_morph!==false?'checked':''} onchange="${refExpr}.smart_morph=this.checked;renderAll()"> Morph
      </label>
      <button onclick="inspectPath('${fx.path}')">Params</button>
      <button class="danger" onclick="removeFx('${keyTag}')">x</button>
    </div>
    <div class="grid">
      <label>Wet (0..1) <input type="number" step="0.05" min="0" max="1" value="${fx.wet??0.65}" onchange="${refExpr}.wet=Number(this.value)"></label>
      <label>Mod Depth <input type="number" step="0.05" min="0" max="1" value="${fx.mod_depth??0.30}" onchange="${refExpr}.mod_depth=Number(this.value);renderAll()"></label>
      <label>Mod Rate <input type="number" step="0.005" value="${fx.mod_rate_hz??0.03}" onchange="${refExpr}.mod_rate_hz=Number(this.value);renderAll()"></label>
      <label>Smooth (s) <input type="number" step="5" value="${fx.morph_smooth_sec??50}" onchange="${refExpr}.morph_smooth_sec=Number(this.value);renderAll()"></label>
      <label>Seed Off <input type="number" value="${fx.morph_seed_offset??0}" onchange="${refExpr}.morph_seed_offset=Number(this.value);renderAll()"></label>
    </div>
    ${fx.smart_morph!==false ? morphCurveSvg(fx) : ''}
    ${pHtml}
  </div>`;
}

function removeFx(tag){
  if(tag.startsWith('m:')){
    CURRENT.master_fx.splice(Number(tag.slice(2)), 1);
  } else {
    const [, si, fi] = tag.split(':').map(Number);
    CURRENT.atmosphere.sources[si].fx_chain.splice(fi, 1);
  }
  renderAll();
}

function addMasterFx(){
  CURRENT.master_fx = CURRENT.master_fx || [];
  const fxMods = (Array.isArray(window.FX_MODULES) && window.FX_MODULES.length) ? window.FX_MODULES : MODULES.filter(m => m.is_fx);
  const defFx = fxMods.find(m => m.name.includes('reverb') || m.name.includes('cloud')) || fxMods[0] || MODULES[0];
  CURRENT.master_fx.push({path: defFx?defFx.path:'', wet:0.35, mod_depth:0.25, mod_rate_hz:0.025, smart_morph:true, morph_smooth_sec:60, morph_seed_offset:0, param_overrides:{}});
  renderAll();
}

function addSourceFx(si){
  const s = CURRENT.atmosphere.sources[si];
  s.fx_chain = s.fx_chain || [];
  const fxMods = (Array.isArray(window.FX_MODULES) && window.FX_MODULES.length) ? window.FX_MODULES : MODULES.filter(m => m.is_fx);
  const defFx = fxMods.find(m => m.name.includes('reverb') || m.name.includes('cloud')) || fxMods[0] || MODULES[0];
  s.fx_chain.push({path: defFx?defFx.path:'', wet:0.65, mod_depth:0.30, mod_rate_hz:0.03, smart_morph:true, morph_smooth_sec:50, morph_seed_offset:0, param_overrides:{}});
  renderAll();
}

function renderAll(){
  renderRamp();
  renderMasterFx();
  renderSources();
}

function renderMasterFx(){
  CURRENT.master_fx = CURRENT.master_fx || [];
  document.getElementById('master_fx_list').innerHTML =
    CURRENT.master_fx.map((fx, fi) => fxSlotHtml(fx, `CURRENT.master_fx[${fi}]`, `m:${fi}`)).join('') ||
    '<p style="color:var(--mut);margin:4px 0">Kein Master-FX.</p>';
}

function renderSources(){
  CURRENT.atmosphere = CURRENT.atmosphere || {};
  const list = (CURRENT.atmosphere.sources = CURRENT.atmosphere.sources || []);
  document.getElementById('sources_list').innerHTML = list.map((s, i) => {
    s.param_overrides = s.param_overrides || {};
    s.fx_chain = s.fx_chain || [];
    const opts = MODULES.map(m => `<option value="${m.path}" ${s.path===m.path?'selected':''}>${m.name} (${m.file})</option>`).join('');
    const insp = INSPECTED[s.path];
    let pHtml = '';
    if(insp && insp.params){
      pHtml = `<div class="params-grid">` + insp.params.map(p => {
        const cur = s.param_overrides[p.id] ?? p.default;
        return `<label>${p.id} (${p.min}..${p.max} ${p.unit})
          <input type="number" step="${p.step||0.01}" value="${cur}" onchange="CURRENT.atmosphere.sources[${i}].param_overrides['${p.id}']=Number(this.value)">
        </label>`;
      }).join('') + `</div>`;
    }
    const fxHtml = s.fx_chain.map((fx, fi) => fxSlotHtml(fx, `CURRENT.atmosphere.sources[${i}].fx_chain[${fi}]`, `s:${i}:${fi}`)).join('');
    return `
    <div class="src">
      <div class="src-head">
        <select onchange="CURRENT.atmosphere.sources[${i}].type=this.value">
          <option value="synaps_dsp" ${(s.type||'synaps_dsp')==='synaps_dsp'?'selected':''}>synaps_dsp</option>
          <option value="wav_loop" ${s.type==='wav_loop'?'selected':''}>wav_loop</option>
        </select>
        <select class="modsel" onchange="CURRENT.atmosphere.sources[${i}].path=this.value;renderAll()"><option value="">-- Modul --</option>${opts}</select>
        <label style="flex-direction:row;align-items:center;gap:5px;color:var(--txt)">
          <input type="checkbox" ${s.smart_morph?'checked':''} onchange="CURRENT.atmosphere.sources[${i}].smart_morph=this.checked;renderAll()"> Smart Morph
        </label>
        <button onclick="inspectPath(CURRENT.atmosphere.sources[${i}].path)">Params</button>
        <button onclick="addSourceFx(${i})">+ FX Insert</button>
        <button class="danger" onclick="CURRENT.atmosphere.sources.splice(${i},1);renderAll()">Löschen</button>
      </div>
      <div class="grid">
        <label>Gain (dB) <input type="number" step="0.5" value="${s.gain_db??-12}" onchange="CURRENT.atmosphere.sources[${i}].gain_db=Number(this.value)"></label>
        <label>Pan <input type="number" step="0.05" value="${s.pan??0}" onchange="CURRENT.atmosphere.sources[${i}].pan=Number(this.value)"></label>
        <label>Mod Depth <input type="number" step="0.05" min="0" max="1" value="${s.mod_depth??0.35}" onchange="CURRENT.atmosphere.sources[${i}].mod_depth=Number(this.value);renderAll()"></label>
        <label>Mod Rate <input type="number" step="0.005" value="${s.mod_rate_hz??0.035}" onchange="CURRENT.atmosphere.sources[${i}].mod_rate_hz=Number(this.value);renderAll()"></label>
        <label>Smooth (s) <input type="number" step="5" value="${s.morph_smooth_sec??45}" onchange="CURRENT.atmosphere.sources[${i}].morph_smooth_sec=Number(this.value);renderAll()"></label>
        <label>Seed Off <input type="number" value="${s.morph_seed_offset??0}" onchange="CURRENT.atmosphere.sources[${i}].morph_seed_offset=Number(this.value);renderAll()"></label>
      </div>
      ${s.smart_morph ? morphCurveSvg(s) : ''}
      ${pHtml}
      ${fxHtml}
    </div>`;
  }).join('') || '<p style="color:var(--mut)">Keine Module im Profil.</p>';
}

function renderRamp(){
  const list = (CURRENT.beat_ramp = CURRENT.beat_ramp || []);
  document.getElementById('ramp_list').innerHTML = list.map((pt, i) => `
    <div class="ramp-row">
      <label>t_sec <input type="number" value="${pt.t_sec}" onchange="CURRENT.beat_ramp[${i}].t_sec=Number(this.value)"></label>
      <label>beat_hz <input type="number" step="0.1" value="${pt.beat_hz}" onchange="CURRENT.beat_ramp[${i}].beat_hz=Number(this.value)"></label>
      <label>curve <select onchange="CURRENT.beat_ramp[${i}].curve=this.value">
        <option value="cosine" ${pt.curve==='cosine'?'selected':''}>cosine</option>
        <option value="linear" ${pt.curve==='linear'?'selected':''}>linear</option>
      </select></label>
      <button class="danger" onclick="CURRENT.beat_ramp.splice(${i},1);renderRamp()">x</button>
    </div>`).join('');
}
function addRampPoint(){ CURRENT.beat_ramp = CURRENT.beat_ramp || []; CURRENT.beat_ramp.push({t_sec:Number(document.getElementById('p_dur').value||1800), beat_hz:6.0, curve:'cosine'}); renderRamp(); }
function addSource(){
  CURRENT.atmosphere = CURRENT.atmosphere || {}; CURRENT.atmosphere.sources = CURRENT.atmosphere.sources || [];
  const defMod = MODULES.find(m => m.name === 'biorhythm') || MODULES[0];
  CURRENT.atmosphere.sources.push({type:'synaps_dsp', path:defMod?defMod.path:'', gain_db:-11, pan:0, mod_depth:0.35, mod_rate_hz:0.035, smart_morph:true, morph_smooth_sec:45, morph_seed_offset:0, param_overrides:{}, fx_chain:[]});
  renderAll();
}
async function inspectPath(path){
  if(!path) return;
  const r = await (await fetch('/api/inspect?path=' + encodeURIComponent(path))).json();
  if(!r.error){ INSPECTED[path] = r; renderAll(); }
}
async function init(){
  const m = await (await fetch('/api/modules')).json();
  if(m && typeof m === 'object'){
    if(Array.isArray(m.modules)) window.MODULES = m.modules;
    if(Array.isArray(m.fx_modules)) window.FX_MODULES = m.fx_modules;
  }
  MODULES = m.modules || [];
  window.FX_MODULES = (Array.isArray(m.fx_modules) && m.fx_modules.length) ? m.fx_modules : MODULES.filter(x => x.is_fx);
  await refresh(true);
  setInterval(() => refresh(false), 1500);
}
async function refresh(loadFirst){
  const r = await (await fetch('/api/status')).json();
  const sel = document.getElementById('prof'); const prev = sel.value;
  sel.innerHTML = r.profiles.map(p=>`<option value="${p}">${p}</option>`).join('');
  if(prev && r.profiles.includes(prev)) sel.value = prev;
  if (typeof refreshOutputs === 'function') { refreshOutputs(); }
  const logEl = document.getElementById('log');
  if(r.log){ logEl.textContent = r.log; logEl.scrollTop = logEl.scrollHeight; }
  const jsel = document.getElementById('jobfile');
  if(jsel && Array.isArray(r.jobs)){
    const jprev = jsel.value;
    jsel.innerHTML = '<option value="">-- Job wählen --</option>' + r.jobs.map(j=>`<option value="${j}">${j}</option>`).join('');
    if(jprev && r.jobs.includes(jprev)) jsel.value = jprev;
  }
  document.getElementById('status').textContent = r.running ? 'Rendert / Synced...' : ('Idle (rc=' + (r.last_rc ?? '-') + ')');
  if(loadFirst && sel.value) await loadProfile();
}
async function loadProfile(){
  const name = document.getElementById('prof').value; if(!name) return;
  CURRENT = await (await fetch('/api/profile?name=' + encodeURIComponent(name))).json();
  for(const [k,id] of [['id','p_id'],['title','p_title'],['seed','p_seed'],['sample_rate','p_sr'],['duration_sec','p_dur'],
    ['base_hz','p_base_hz'],['drift_hz','p_drift_hz'],['drift_period_sec','p_drift_period'],['binaural_gain_db','p_bin_gain'],
    ['target_lufs','p_lufs'],['true_peak_db','p_tp'],['fade_in_sec','p_fi'],['fade_out_sec','p_fo']]){
    document.getElementById(id).value = CURRENT[k] ?? '';
  }
  document.getElementById('p_dc').checked = CURRENT.dc_block !== false;
  document.getElementById('p_duck').checked = CURRENT.duck_binaural_on_peaks !== false;
  const bm = CURRENT.binaural_morph || {};
  document.getElementById('bm_en').checked = !!bm.enabled;
  document.getElementById('bm_depth').value = bm.depth ?? 0.25;
  document.getElementById('bm_blend').value = bm.ramp_blend ?? 0.25;
  document.getElementById('bm_smooth').value = bm.smooth_sec ?? 120;
  document.getElementById('bm_bmin').value = bm.beat_min_hz ?? 2.0;
  document.getElementById('bm_bmax').value = bm.beat_max_hz ?? 18.0;
  document.getElementById('bm_cmin').value = bm.base_min_hz ?? 120;
  document.getElementById('bm_cmax').value = bm.base_max_hz ?? 240;
  document.getElementById('bm_dmax').value = bm.drift_max_hz ?? 8.0;
  document.getElementById('bm_seed').value = bm.seed_offset ?? 777;
  renderAll();
}
async function synapsSyncPathsToNames(obj){
  if(!obj || typeof obj !== "object") return obj;
  const pool = (typeof MODULES !== "undefined" && Array.isArray(MODULES)) ? MODULES : [];
  const fxPool = (Array.isArray(window.FX_MODULES) && window.FX_MODULES.length) ? window.FX_MODULES : pool;
  const byPath = (p, isFx) => (isFx ? fxPool : pool).find(m => m.path === p);
  const atmo = obj.atmosphere;
  if(atmo && Array.isArray(atmo.sources)){
    atmo.sources.forEach(s => {
      const m = byPath(s.path, false);
      if(m){ s.name = m.name || m.id || s.name; s.module = m.name || m.id || s.module; }
      if(Array.isArray(s.fx_chain)){
        s.fx_chain.forEach(fx => {
          const fm = byPath(fx.path, true);
          if(fm){ fx.name = fm.name || fm.id || fx.name; }
        });
      }
    });
    if(Array.isArray(obj.modules)){
      obj.modules = atmo.sources.map((s, i) => Object.assign({}, obj.modules[i] || {}, {
        module: s.name || s.module || "",
        path: s.path || "",
        gain_db: s.gain_db,
        pan: s.pan,
        fx_chain: s.fx_chain || [],
        param_overrides: s.param_overrides || {},
      }));
    }
  }
  return obj;
}

async function saveProfile(saveAs){
  let name = saveAs ? document.getElementById('save_as').value.trim() : document.getElementById('prof').value;
  if(!name) return; if(!name.endsWith('.json')) name += '.json';
  CURRENT.id = document.getElementById('p_id').value.trim();
  CURRENT.title = document.getElementById('p_title').value.trim();
  for(const [k,id] of [['seed','p_seed'],['sample_rate','p_sr'],['duration_sec','p_dur'],
    ['base_hz','p_base_hz'],['drift_hz','p_drift_hz'],['drift_period_sec','p_drift_period'],['binaural_gain_db','p_bin_gain'],
    ['target_lufs','p_lufs'],['true_peak_db','p_tp'],['fade_in_sec','p_fi'],['fade_out_sec','p_fo']]){
    CURRENT[k] = Number(document.getElementById(id).value || 0);
  }
  CURRENT.dc_block = document.getElementById('p_dc').checked;
  CURRENT.duck_binaural_on_peaks = document.getElementById('p_duck').checked;
  CURRENT.binaural_morph = {
    enabled: document.getElementById('bm_en').checked,
    depth: Number(document.getElementById('bm_depth').value || 0.25),
    ramp_blend: Number(document.getElementById('bm_blend').value || 0.25),
    smooth_sec: Number(document.getElementById('bm_smooth').value || 120),
    beat_min_hz: Number(document.getElementById('bm_bmin').value || 2.0),
    beat_max_hz: Number(document.getElementById('bm_bmax').value || 18.0),
    base_min_hz: Number(document.getElementById('bm_cmin').value || 120),
    base_max_hz: Number(document.getElementById('bm_cmax').value || 240),
    drift_max_hz: Number(document.getElementById('bm_dmax').value || 8.0),
    seed_offset: Number(document.getElementById('bm_seed').value || 777)
  };
  CURRENT.master_fx = Array.isArray(CURRENT.master_fx) ? CURRENT.master_fx : [];
  CURRENT.atmosphere = CURRENT.atmosphere || { sources: [] };
  const res = await fetch('/api/profile',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({name,config:CURRENT})});
  const msg = document.getElementById('save_msg');
  if(res.ok){ msg.textContent='Gespeichert: '+name; await refresh(false); document.getElementById('prof').value=name; setTimeout(()=>msg.textContent='',2500); }
}
async function runJob(sync){
  const profile = document.getElementById('prof').value;
  const duration = Number(document.getElementById('dur').value || 180);
  await fetch('/api/render',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({profile,duration,sync})});
  refresh(false);
}

function __normFxList(arr){
  const list = Array.isArray(arr) ? arr : (arr ? [arr] : []);
  return list.map((fx) => {
    const o = Object.assign({}, fx || {});
    const rawPath = String(o.path || '');
    const base = o.name || o.module || o.id || (rawPath ? rawPath.split('/').pop().replace(/^lib/, '').replace(/\.so$/, '') : 'master_fx');
    o.name = o.name || base;
    o.module = o.module || base;
    o.label = o.label || base;
    return o;
  });
}

async function loadJobFile(){
  const name = document.getElementById('jobfile').value;
  const msg = document.getElementById('job_msg');
  if(!name) return;
  const res = await fetch('/api/job?name=' + encodeURIComponent(name));
  if(!res.ok){ if(msg) msg.textContent = 'Job nicht gefunden'; return; }
  const job = await res.json();
  const cfg = (job && typeof job.config === 'object') ? job.config : job;

  const durVal = Number(cfg?.duration_s ?? cfg?.duration_sec ?? job?.duration_sec ?? job?.duration ?? 0);
  if(durVal){
    const durEl = document.getElementById('dur');
    if(durEl) durEl.value = durVal;
  }

  const profName = job?.profile || job?.profile_file || '';
  const sel = document.getElementById('prof');
  if(profName && sel && [...sel.options].some(o => o.value === profName)){
    sel.value = profName;
    if(typeof window.hydrateJobIntoUI !== 'function' && typeof loadProfile === 'function') await loadProfile();
  }

  if(cfg && typeof cfg === 'object'){
    try{
      if(typeof window.hydrateJobIntoUI === 'function'){
        await window.hydrateJobIntoUI(job);
      }
    }catch(e){
      console.error('hydrateJobIntoUI failed:', e);
      if(msg) msg.textContent = 'Hydrate-Fehler: ' + (e && e.message ? e.message : e);
      return;
    }
    const setVal = (id, v) => {
      const el = document.getElementById(id);
      if(el && v !== undefined && v !== null) el.value = String(v);
    };
    setVal('p_id', cfg.render_id ?? cfg.id ?? job?.id ?? '');
    setVal('p_title', cfg.title ?? job?.title ?? '');
    setVal('p_seed', cfg.seed ?? job?.seed ?? '');
    setVal('p_sr', cfg.sample_rate ?? 48000);
    setVal('p_dur', cfg.duration_sec ?? cfg.duration_s ?? 3600);
    setVal('p_base_hz', cfg.base_hz ?? '');
    setVal('p_drift_hz', cfg.drift_hz ?? '');
    setVal('p_drift_period', cfg.drift_period_sec ?? cfg.drift_period_s ?? '');
    setVal('p_bin_gain', cfg.binaural_gain_db ?? cfg.bin_gain_db ?? '');
    setVal('p_lufs', cfg.target_lufs ?? '');
    setVal('p_true_peak', cfg.true_peak ?? cfg.true_peak_db ?? '');
    setVal('p_fade_in', cfg.fade_in_s ?? cfg.fade_in ?? '');
    setVal('p_fade_out', cfg.fade_out_s ?? cfg.fade_out ?? '');

    const m = (cfg && typeof cfg.binaural_morph === 'object') ? cfg.binaural_morph : {};
    const bmEn = document.getElementById('bm_en');
    if (bmEn && m.active !== undefined) {
      bmEn.checked = Boolean(m.active);
      bmEn.dispatchEvent(new Event('change', { bubbles: true }));
    }
    setVal('bm_depth', m.depth ?? '');
    setVal('bm_blend', m.ramp_blend ?? '');
    setVal('bm_smooth', m.smooth_s ?? '');
    setVal('bm_bmin', m.beat_min_hz ?? '');
    setVal('bm_bmax', m.beat_max_hz ?? '');
    setVal('bm_cmin', m.base_min_hz ?? '');
    setVal('bm_cmax', m.base_max_hz ?? '');
    setVal('bm_dmax', m.drift_max_hz ?? '');
    setVal('bm_seed', m.seed_offset ?? '');

    for (const id of [
      'p_id','p_title','p_seed','p_sr','p_dur','p_base_hz','p_drift_hz',
      'p_drift_period','p_bin_gain','p_lufs','p_true_peak','p_fade_in','p_fade_out',
      'bm_depth','bm_blend','bm_smooth','bm_bmin','bm_bmax','bm_cmin','bm_cmax','bm_dmax','bm_seed'
    ]) {
      const el = document.getElementById(id);
      if (el) el.dispatchEvent(new Event('change', { bubbles: true }));
    }

    if (typeof CURRENT === 'object' && CURRENT) {
      Object.assign(CURRENT, cfg);
      if (Array.isArray(cfg.beat_ramp)) CURRENT.beat_ramp = cfg.beat_ramp;
      if (Array.isArray(cfg.master_fx)) {
        CURRENT.master_fx = __normFxList(cfg.master_fx);
      } else if (Array.isArray(cfg.master_fx_chain)) {
        CURRENT.master_fx = __normFxList(cfg.master_fx_chain);
      }
      if (cfg.atmosphere && typeof cfg.atmosphere === 'object') {
        CURRENT.atmosphere = cfg.atmosphere;
      } else if (Array.isArray(cfg.modules)) {
        CURRENT.atmosphere = CURRENT.atmosphere || {};
        CURRENT.atmosphere.sources = cfg.modules.map((mod, idx) => ({
          path: mod.path || '',
          name: mod.module || mod.name || '',
          gain_db: mod.gain_db ?? -12,
          pan: mod.pan ?? 0,
          mod_depth: mod.mod_depth ?? 0.35,
          mod_rate_hz: mod.mod_rate ?? mod.mod_rate_hz ?? 0.035,
          morph_smooth_sec: mod.smooth_s ?? mod.morph_smooth_sec ?? 45,
          morph_seed_offset: mod.seed_offset ?? mod.morph_seed_offset ?? idx,
          smart_morph: mod.smart_morph ?? true,
          fx_chain: mod.fx_chain || [],
          param_overrides: mod.param_overrides || {},
        }));
      }
    }
    if (typeof renderAll === 'function') {
      try { renderAll(); } catch (e) { console.error('renderAll failed:', e); }
    }
    setVal('p_tp', cfg.true_peak_db ?? '');
    setVal('p_fi', cfg.fade_in_sec ?? cfg.fade_in_s ?? '');
    setVal('p_fo', cfg.fade_out_sec ?? cfg.fade_out_s ?? '');
    const dcEl = document.getElementById('p_dc'); if(dcEl) dcEl.checked = cfg.dc_block !== false;
    const dkEl = document.getElementById('p_duck'); if(dkEl) dkEl.checked = (cfg.duck_binaural_on_peaks ?? cfg.duck_binaural) !== false;
    if(typeof renderAll === 'function') renderAll();
    if(typeof renderRamp === 'function') renderRamp();
  }

  if(msg){
    msg.textContent = 'Geladen: ' + name + (job?.sync ? ' (sync=true)' : '');
    setTimeout(()=>{ if(msg.textContent.startsWith('Geladen: ' + name)) msg.textContent = ''; }, 2500);
  }

  if (profName) {
    const profEl = document.getElementById('prof');
    if (profEl && [...profEl.options].some(o => o.value === profName)) {
      profEl.value = profName;
    }
  }

  if (typeof window.applyJobToForm === 'function') {
    window.applyJobToForm(job);
  }
  if (typeof CURRENT === 'object' && CURRENT) {
    const rawMfx = Array.isArray(cfg?.master_fx) ? cfg.master_fx : (Array.isArray(cfg?.master_fx_chain) ? cfg.master_fx_chain : CURRENT.master_fx);
    if (Array.isArray(rawMfx) && rawMfx.length) {
      CURRENT.master_fx = __normFxList(rawMfx);
      window.CURRENT = CURRENT;
    }
    if (typeof renderAll === 'function') { try { renderAll(); } catch (e) { console.error('renderAll:', e); } }
  }

  if (typeof CURRENT === 'object' && CURRENT && cfg && typeof cfg === 'object') {
    Object.assign(CURRENT, cfg);
    if (Array.isArray(cfg.beat_ramp)) CURRENT.beat_ramp = cfg.beat_ramp;
    if (Array.isArray(cfg.modules)) CURRENT.modules = cfg.modules;
    if (Array.isArray(cfg.master_fx_chain)) CURRENT.master_fx = __normFxList(cfg.master_fx_chain);
    if (Array.isArray(cfg.master_fx)) CURRENT.master_fx = __normFxList(cfg.master_fx);
  }

  const fieldMap = {
    render_id: cfg?.render_id ?? job?.id ?? '',
    p_id: cfg?.render_id ?? job?.id ?? '',
    pub_release_id: cfg?.render_id ?? job?.id ?? '',
    title: cfg?.title ?? job?.title ?? '',
    seed: cfg?.seed ?? '',
    sample_rate: cfg?.sample_rate ?? '',
    duration_s: cfg?.duration_s ?? durVal ?? '',
    p_dur: cfg?.duration_s ?? durVal ?? '',
    base_hz: cfg?.base_hz ?? '',
    drift_hz: cfg?.drift_hz ?? '',
    drift_period_s: cfg?.drift_period_s ?? '',
    bin_gain_db: cfg?.bin_gain_db ?? '',
    target_lufs: cfg?.target_lufs ?? '',
    true_peak: cfg?.true_peak ?? '',
    fade_in_s: cfg?.fade_in_s ?? '',
    fade_out_s: cfg?.fade_out_s ?? '',
  };

  for (const [id, val] of Object.entries(fieldMap)) {
    if (val === '' || val === undefined || val === null) continue;
    if (typeof setVal === 'function') {
      try { setVal(id, val); } catch (_) {}
    }
    const el = document.getElementById(id) || document.querySelector(`[name="${id}"]`);
    if (el) {
      if (el.type === 'checkbox') el.checked = Boolean(val);
      else el.value = val;
      el.dispatchEvent(new Event('change', { bubbles: true }));
    }
  }

  for (const fnName of ['renderRamp', 'renderModules', 'renderMasterFx', 'renderMasterFxChain']) {
    if (typeof window[fnName] === 'function') {
      try { window[fnName](); } catch (_) {}
    }
  }

  if (msg) msg.textContent = 'Geladen: ' + name;

  try{
    if(typeof synapsSyncJobObjToForm === "function"){
      synapsSyncJobObjToForm(job);
    }
    const ed = document.getElementById("job_mgr_editor");
    const nameInp = document.getElementById("job_mgr_name");
    const st = document.getElementById("job_mgr_status");
    if(ed) ed.value = JSON.stringify(job, null, 2);
    if(nameInp) nameInp.value = name;
    if(st){ st.textContent = "loaded+synced"; st.className = "synaps-rack-badge ok"; }
    if(typeof renderAll === "function") renderAll();
  }catch(e){
    console.error("loadJobFile sync failed:", e);
  }
}

function normalizeFxList(list, isMaster = false){
  if(!Array.isArray(list)) return [];
  return list.filter(Boolean).map((fx, i) => {
    const rawPath = fx.path || '';
    const modName = fx.name || (rawPath.match(/lib([^/]+)\.so$/)?.[1]) || '';
    return {
      type: fx.type || 'synaps_dsp',
      name: modName,
      path: rawPath,
      wet: Number(fx.wet ?? (isMaster ? 0.35 : 0.65)),
      mod_depth: Number(fx.mod_depth ?? (isMaster ? 0.25 : 0.30)),
      mod_rate_hz: Number(fx.mod_rate_hz ?? fx.mod_rate ?? (isMaster ? 0.025 : 0.03)),
      morph_smooth_sec: Number(fx.morph_smooth_sec ?? fx.smooth_s ?? (isMaster ? 60 : 50)),
      morph_seed_offset: Number(fx.morph_seed_offset ?? fx.seed_offset ?? 0),
      smart_morph: fx.smart_morph !== false,
      param_overrides: (fx.param_overrides && typeof fx.param_overrides === 'object') ? fx.param_overrides : {}
    };
  });
}

async function saveJobFile(){
  const profName = document.getElementById('prof')?.value || '';
  const dur = Number(document.getElementById('dur')?.value || 180);
  const rid = (document.getElementById('p_id')?.value || CURRENT?.id || '').trim();
  const seedVal = (document.getElementById('p_seed')?.value || CURRENT?.seed || '').toString().trim();
  const moodVal = (CURRENT?.mood || profName || 'job').toString().replace(/\.json$/i, '').replace(/^bnr_/, '');

  const nameInput = document.getElementById('job_name');
  const rawTyped = (nameInput?.value || '').trim();
  const safeTyped = rawTyped.split('/').pop().split('\\').pop().trim();

  let base;
  if (safeTyped) {
    base = safeTyped.replace(/\.job\.json$/i, '').replace(/\.json$/i, '') + '.job.json';
  } else if (rid) {
    base = rid.replace(/\.job\.json$/i, '').replace(/\.json$/i, '') + '.job.json';
  } else {
    base = `bnr_${moodVal}${seedVal ? '_' + seedVal : ''}.job.json`;
  }

  const bm = {
    enabled: Boolean(document.getElementById('bm_en')?.checked),
    depth: Number(document.getElementById('bm_depth')?.value ?? CURRENT?.binaural_morph?.depth ?? 0.25),
    ramp_blend: Number(document.getElementById('bm_blend')?.value ?? CURRENT?.binaural_morph?.ramp_blend ?? 0.25),
    smooth_sec: Number(document.getElementById('bm_smooth')?.value ?? CURRENT?.binaural_morph?.smooth_sec ?? 120),
    beat_min_hz: Number(document.getElementById('bm_bmin')?.value ?? CURRENT?.binaural_morph?.beat_min_hz ?? 2.0),
    beat_max_hz: Number(document.getElementById('bm_bmax')?.value ?? CURRENT?.binaural_morph?.beat_max_hz ?? 18.0),
    base_min_hz: Number(document.getElementById('bm_cmin')?.value ?? CURRENT?.binaural_morph?.base_min_hz ?? 120),
    base_max_hz: Number(document.getElementById('bm_cmax')?.value ?? CURRENT?.binaural_morph?.base_max_hz ?? 240),
    drift_max_hz: Number(document.getElementById('bm_dmax')?.value ?? CURRENT?.binaural_morph?.drift_max_hz ?? 8.0),
    seed_offset: Number(document.getElementById('bm_seed')?.value ?? CURRENT?.binaural_morph?.seed_offset ?? 777),
  };
  const jobStem = base.replace(/\.job\.json$/i, '').replace(/\.json$/i, '');
  const syncedId = safeTyped ? jobStem : (rid || CURRENT?.id || jobStem);
  if (safeTyped && document.getElementById('p_id')) document.getElementById('p_id').value = syncedId;
  const jobPayload = Object.assign({}, CURRENT || {}, {
    id: syncedId,
    render_id: syncedId,
    title: (document.getElementById('p_title')?.value || CURRENT?.title || '').trim(),
    seed: Number(document.getElementById('p_seed')?.value ?? CURRENT?.seed ?? 0),
    profile: profName,
    duration_sec: dur,
    duration_s: dur,
    binaural_morph: bm,
    master_fx: normalizeFxList(CURRENT?.master_fx, true),
    atmosphere: Object.assign({}, CURRENT?.atmosphere || {}, {
      sources: Array.isArray(CURRENT?.atmosphere?.sources)
        ? CURRENT.atmosphere.sources
            .filter(s => s && (s.path || s.name))
            .map((s, idx) => Object.assign({}, s, {
              type: s.type || 'synaps_dsp',
              fx_chain: normalizeFxList(s?.fx_chain || s?.fx_inserts || [], false),
              param_overrides: (s?.param_overrides && typeof s.param_overrides === 'object') ? s.param_overrides : {},
              morph_seed_offset: Number(s?.morph_seed_offset ?? (idx * 137))
            }))
        : []
    }),
    sync: true,
  });
  const payload = { name: base, job: jobPayload };
  const res = await fetch('/api/job', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(payload)
  });
  const msg = document.getElementById('job_msg');
  if (res.ok) {
    if (nameInput) nameInput.value = base;
    if (msg) msg.textContent = 'Job gespeichert: ' + base;
    await refresh(false);
    const jsel = document.getElementById('jobfile');
    if (jsel) jsel.value = base;
    setTimeout(() => { if (msg) msg.textContent = ''; }, 2500);
  } else if (msg) {
    msg.textContent = 'Fehler beim Speichern (' + res.status + ')';
  }
}
init();


let OUTPUT_ITEMS = [];
let OUT_ZERO_ONLY = false;

function fmtBytes(n){
  if(!n || n <= 0) return '0 B';
  const u = ['B','KB','MB','GB'];
  let i = 0, v = n;
  while(v >= 1024 && i < u.length - 1){ v /= 1024; i++; }
  return v.toFixed(i === 0 ? 0 : 1) + ' ' + u[i];
}

function setPill(id, ok, txt){
  const e = document.getElementById(id);
  if(e){ e.className = 'pill ' + (ok ? 'ok' : 'bad'); e.textContent = txt; }
}

function toggleZeroOnly(){
  OUT_ZERO_ONLY = !OUT_ZERO_ONLY;
  renderOutputs();
}

function releaseKeyFromName(name){
  return name
    .replace(/_(master\.flac|demo_60s\.mp3|preview\.wav|manifest\.json|_release\.zip)$/, '')
    .replace(/\.manifest\.json$/, '');
}

function renderOutputs(){
  const box = document.getElementById('out_list');
  if(!box) return;
  const fi = document.getElementById('out_filter');
  const q = (fi && fi.dataset.userTyped === '1' ? fi.value : '').toLowerCase().trim();
  const ext = document.getElementById('out_ext')?.value || '';
  const sort = document.getElementById('out_sort')?.value || 'mtime';
  const mode = document.getElementById('out_view_mode')?.value || 'grouped';

  let rows = OUTPUT_ITEMS.filter(it => {
    if(ext && !it.name.toLowerCase().endsWith(ext)) return false;
    if(OUT_ZERO_ONLY && (it.size_bytes || 0) > 0) return false;
    if(q && !it.name.toLowerCase().includes(q)) return false;
    return true;
  });

  rows.sort((a,b) =>
    sort === 'size' ? (b.size_bytes || 0) - (a.size_bytes || 0) :
    sort === 'name' ? a.name.localeCompare(b.name) :
    (b.mtime || 0) - (a.mtime || 0)
  );

  const totalBytes = rows.reduce((s,x) => s + (x.size_bytes || 0), 0);
  const zeroCount = rows.filter(x => (x.size_bytes || 0) === 0).length;
  const sumEl = document.getElementById('out_summary');
  if(sumEl){
    sumEl.textContent = `${rows.length} Dateien · ${fmtBytes(totalBytes)}${zeroCount ? ' · ' + zeroCount + '× 0-KB' : ''}${OUT_ZERO_ONLY ? ' [0-KB aktiv]' : ''}`;
  }
  const countsEl = document.getElementById('out_counts');
  const hasShop = Boolean(window.SHOP_CHECK_OK) && Array.isArray(window.SHOP_RELEASE_IDS) && window.SHOP_RELEASE_IDS.length > 0;
  if(countsEl){
    countsEl.textContent = hasShop
      ? `${OUTPUT_ITEMS.length} Dateien · Shop-Sync aktiv`
      : `${OUTPUT_ITEMS.length} Dateien · Shop-DB Auth offen`;
  }
  const bulkBtn = document.querySelector('#out_summary_bar button.warn');
  if(bulkBtn){
    bulkBtn.disabled = !hasShop;
    bulkBtn.title = hasShop ? 'Nur Dateien löschen, die nicht im Shop sind' : 'Deaktiviert: PG-Auth für shop_release_ids nicht konfiguriert';
  }

  const rowHtml = it => {
    const dt = it.mtime ? new Date(it.mtime * 1000).toLocaleString() : '';
    const zeroBadge = (it.size_bytes || 0) === 0 ? ' <span class="badge-zero">0 KB</span>' : '';
    const safeName = it.name.replace(/'/g, '');
    return `<div class="out-row">
      <div>
        <div class="out-name">${it.name}${zeroBadge}</div>
        <div class="out-meta">${fmtBytes(it.size_bytes)} · ${dt}</div>
      </div>
      <div class="out-actions">
        ${/\.(flac|mp3|wav)$/i.test(it.name) ? `<button type="button" onclick="playAudioFile('${safeName}')">Play</button>` : ''}<a href="/api/download?file=${encodeURIComponent(it.name)}">DL</a>
        <button class="del" type="button" onclick="deleteOutput('${safeName}')">Del</button>
      </div>
    </div>`;
  };

  if(mode === 'flat'){
    box.innerHTML = rows.map(rowHtml).join('') || '<div class="out-meta">Keine Dateien.</div>';
    return;
  }

  const groups = new Map();
  for(const it of rows){
    const k = releaseKeyFromName(it.name);
    if(!groups.has(k)) groups.set(k, []);
    groups.get(k).push(it);
  }

  const entries = Array.from(groups.entries()).sort((a,b) => {
    const ma = Math.max(...a[1].map(x => x.mtime || 0));
    const mb = Math.max(...b[1].map(x => x.mtime || 0));
    return sort === 'name' ? a[0].localeCompare(b[0]) : mb - ma;
  });

  box.innerHTML = entries.map(([rid, files]) => {
    const gBytes = files.reduce((s,x) => s + (x.size_bytes || 0), 0);
    const latest = Math.max(...files.map(x => x.mtime || 0));
    const dt = latest ? new Date(latest * 1000).toLocaleString() : '';
    const safeRid = rid.replace(/'/g, '');
    return `<div class="out-group">
      <div class="out-group-hdr">
        <div>
          <div class="out-group-title">${rid}</div>
          <div class="out-group-sub">${files.length} Dateien · ${fmtBytes(gBytes)} · ${dt}</div>
        </div>
        <div class="out-actions">
          ${(window.isReleaseIdInShop ? window.isReleaseIdInShop(rid) : isReleaseIdInShop(rid))
            ? '<span class="out-badge ok">Im Shop</span>'
            : `<span class="out-badge unsync">Nicht im Shop</span><button class="del" type="button" onclick='deletePackageGroup(${JSON.stringify(rid)}, ${JSON.stringify(files.map(x=>x.name))})'>Paket löschen</button>`}

        </div>
      </div>
      <div class="out-group-files">${files.map(rowHtml).join('')}</div>
    </div>`;
  }).join('') || '<div class="out-meta">Keine Dateien.</div>';
}

function isReleaseIdInShop(rid){
  if(!rid) return false;
  const norm = String(rid).trim().replace(/_/g, '-').toLowerCase();
  const dynSet = window.__synapsShopSet;
  if(dynSet && typeof dynSet.has === 'function' && dynSet.has(norm)) return true;
  const shopArr = Array.isArray(window.SHOP_RELEASE_IDS) ? window.SHOP_RELEASE_IDS : [];
  for(const s of shopArr){
    const sl = String(s || '').trim().replace(/_/g, '-').toLowerCase();
    if(sl && sl === norm) return true;
  }
  return false;
}

async function deletePackageGroup(rid, names){
  if(isReleaseIdInShop(rid)){
    alert(`Paket "${rid}" ist im Shop gelistet und wird nicht gelöscht.`);
    return;
  }
  const list = Array.isArray(names) ? names.filter(Boolean) : [];
  if(!list.length) return;
  if(!confirm(`Lokales Renderpaket "${rid}" (${list.length} Datei(en)) aus ./waves löschen?`)) return;
  let r;
  try {
    r = await fetch('/api/outputs/delete_unsynced', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({names: list})
    });
  } catch (err) {
    alert('Netzwerkfehler beim Löschen: ' + (err && err.message ? err.message : err));
    return;
  }
  const j = await r.json().catch(()=>({}));
  if(!r.ok || j.ok === false){
    alert('Paket-Löschen fehlgeschlagen: ' + (j.error || r.status));
    return;
  }
  if(typeof refreshOutputs === 'function') await refreshOutputs();
}

async function publishReleaseId(rid){
  const mode = document.getElementById('pub_mode')?.value || 'free';
  const price = parseInt(document.getElementById('pub_price_cents')?.value || '0', 10) || 0;
  const title = (document.getElementById('pub_title')?.value || '').trim();
  const r = await fetch('/api/publish', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({release_id: rid, mode, price_cents: price, title})
  });
  const d = await r.json().catch(() => ({}));
  alert(d.message || 'Sync gestartet');
  setTimeout(refreshOutputs, 1500);
}

async function publishCurrentRelease(){
  const inp = document.getElementById('pub_release_id');
  const rid = (inp?.value || '').trim() || 'delta_tiefenstrom_60m';
  if(inp && !inp.value) inp.value = rid;
  await publishReleaseId(rid);
}

async function deleteOutput(name){
  if(!confirm('Löschen: ' + name + '?')) return;
  const r = await fetch('/api/outputs/delete', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({name})
  });
  if(r.ok) refreshOutputs();
}

async function refreshOutputs(){
  try{
    const r = await fetch('/api/outputs?_=' + Date.now());
    if(!r.ok) return;
    const d = await r.json();
    OUTPUT_ITEMS = d.files || [];
    const _rawShopIds = Array.isArray(d.shop_release_ids) ? d.shop_release_ids : [];
    window.SHOP_RELEASE_IDS = Array.from(new Set(_rawShopIds.flatMap(x => [String(x), String(x).replace(/-/g, "_"), String(x).replace(/_/g, "-")])));
    window.SHOP_CHECK_OK = Boolean(d.shop_check_ok);
    setPill('pill-pg', !!d.pg_ok, 'PG: ' + (d.pg_ok ? 'synaps_brain OK' : 'offline'));
    setPill('pill-tun', !!d.tunnel_ok, 'Tunnel :18787: ' + (d.tunnel_ok ? 'UP' : 'DOWN'));
    setPill('pill-mail', !!d.mail_ok, 'Mail Sync: ' + (d.mail_ok ? 'OK' : 'check'));
    renderOutputs();
  }catch(_){}
}

setTimeout(() => { refreshOutputs(); }, 250);

let ACTIVE_OUT_TAB = 'waves';
let MAIL_PACKAGES = [];

function switchOutTab(tab){
  ACTIVE_OUT_TAB = tab;
  document.getElementById('tab-waves')?.classList.toggle('active', tab === 'waves');
  document.getElementById('tab-mail')?.classList.toggle('active', tab === 'mail');
  const pw = document.getElementById('panel-waves');
  const pm = document.getElementById('panel-mail');
  if(pw) pw.style.display = tab === 'waves' ? '' : 'none';
  if(pm) pm.style.display = tab === 'mail' ? '' : 'none';
  if(tab === 'mail') refreshMailReleases();
  else refreshOutputs();
}

async function refreshMailReleases(){
  const box = document.getElementById('mail_list');
  const sum = document.getElementById('mail_summary');
  if(sum) sum.textContent = 'Prüfe /srv/synapslabs/releases…';
  try{
    const r = await fetch('/api/mail_releases?_=' + Date.now());
    if(!r.ok) throw new Error('HTTP ' + r.status);
    const d = await r.json();
    MAIL_PACKAGES = d.packages || [];
    const total = MAIL_PACKAGES.reduce((s,x)=>s+(x.size_bytes||0),0);
    if(sum) sum.textContent = `${MAIL_PACKAGES.length} Pakete · ${fmtBytes(total)} (${d.dir || '/srv/synapslabs/releases'})`;
    if(box){
      box.innerHTML = MAIL_PACKAGES.map(pkg => {
        const dt = pkg.mtime ? new Date(pkg.mtime*1000).toLocaleString() : '';
        return `<div class="mail-pkg"><div><div class="out-name">${pkg.name}</div><div class="out-meta">${fmtBytes(pkg.size_bytes)} · ${dt}</div></div><span class="pill ok">auf mail</span></div>`;
      }).join('') || '<div class="out-meta">Keine Pakete auf mail gefunden.</div>';
    }
  }catch(_){
    if(sum) sum.textContent = 'Mail-Pakete nicht abrufbar';
  }
}


window.playAudioFile = function(name){
  const bar = document.getElementById('audio_player_bar');
  const pl = document.getElementById('audio_player');
  const lbl = document.getElementById('audio_now');
  const err = document.getElementById('audio_err');
  if(!bar || !pl) return;
  if(err) err.textContent = '';
  bar.style.display = 'flex';
  if(lbl) lbl.textContent = name;
  pl.onerror = () => { if(err) err.textContent = 'Stream-Fehler (' + (pl.error?.code || '?') + ')'; };
  pl.src = '/api/audio?file=' + encodeURIComponent(name) + '&_=' + Date.now();
  pl.load();
  const pr = pl.play();
  if(pr && typeof pr.catch === 'function') pr.catch(e => { if(err) err.textContent = e.message || 'Autoplay blockiert'; });
};
window.stopAudioPlayer = function(){
  const bar = document.getElementById('audio_player_bar');
  const pl = document.getElementById('audio_player');
  if(pl){ pl.pause(); pl.removeAttribute('src'); pl.load(); }
  if(bar) bar.style.display = 'none';
};


(function(){if(document.getElementById('audio_player_bar'))return;const d=document.createElement('div');d.innerHTML='<div id="audio_player_bar" style="position:fixed;left:16px;right:16px;bottom:14px;z-index:9999;display:none;align-items:center;gap:10px;padding:10px 14px;border:1px solid #3c5b88;border-radius:10px;background:#0d1524;box-shadow:0 10px 30px rgba(0,0,0,.55);"><span id="audio_now" style="font-family:ui-monospace,monospace;font-size:12px;color:#e7f0ff;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;max-width:300px;"></span><audio id="audio_player" controls preload="metadata" style="flex:1;height:34px;min-width:200px;"></audio><span id="audio_err" style="font-size:11px;color:#ff9aa8;"></span><button type="button" onclick="stopAudioPlayer()" style="background:#2a141b;color:#ffb4bf;border:1px solid #7d3342;border-radius:6px;padding:5px 10px;font-size:12px;cursor:pointer;">Stop</button></div>';if(d.firstElementChild)document.body.appendChild(d.firstElementChild);})();

window.applyJobToForm = function(job){
  if(!job || typeof job !== 'object') return;
  const raw = job;
  const setVal = (id, v) => {
    const el = document.getElementById(id);
    if(el !== null && el !== undefined && v !== undefined) el.value = String(v);
  };
  const setChk = (id, v) => {
    const el = document.getElementById(id);
    if(el && typeof v === 'boolean') el.checked = v;
  };
  setVal('render_id', job.render_id);
  setVal('title', job.title);
  setVal('seed', job.seed);
  setVal('sample_rate', job.sample_rate);
  setVal('duration_s', job.duration_s);
  setVal('base_hz', job.base_hz);
  setVal('drift_hz', job.drift_hz);
  setVal('drift_period_s', job.drift_period_s);
  setVal('bin_gain_db', job.bin_gain_db);
  setVal('target_lufs', job.target_lufs);
  setVal('true_peak_db', job.true_peak_db);
  setVal('fade_in_s', job.fade_in_s);
  setVal('fade_out_s', job.fade_out_s);
  setChk('dc_block', job.dc_block);
  setChk('duck_binaural', job.duck_binaural);
  setVal('pub_release_id', job.render_id);
  setVal('pub_title', job.title);
  const m = job.morph || {};
  const bm = job.binaural_morph || m;
  setChk('morph_enabled', Boolean(bm && bm.enabled));
  if (bm) { setVal('morph_depth', bm.depth); setVal('morph_ramp_blend', bm.ramp_blend); setVal('morph_smooth_s', bm.smooth_s); }
  setVal('morph_depth', m.depth);
  setVal('morph_ramp_blend', m.ramp_blend);
  setVal('morph_smooth_s', m.smooth_s);
  setVal('beat_min_hz', m.beat_min_hz);
  setVal('beat_max_hz', m.beat_max_hz);
  setVal('base_min_hz', m.base_min_hz);
  setVal('base_max_hz', m.base_max_hz);
  setVal('drift_max_hz', m.drift_max_hz);
  setVal('morph_seed_offset', m.seed_offset);
  window.__LAST_GENERATED_JOB = job;
};

window.generateAndLoadJob = async function(){
  const mood = document.getElementById('gen_mood')?.value || 'theta_drift';
  const seedRaw = (document.getElementById('gen_seed')?.value || '').trim();
  const durRaw = parseInt(document.getElementById('duration_s')?.value || '3600', 10) || 3600;
  const payload = { mood, duration_s: durRaw };
  if(seedRaw) payload.seed = parseInt(seedRaw, 10);
  const r = await fetch('/api/jobs/generate', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify(payload)
  });
  const d = await r.json().catch(() => ({}));
  if(!r.ok || !d.ok){
    alert(d.message || 'Job-Generierung fehlgeschlagen');
    return;
  }
  window.applyJobToForm(d.job);
  if(typeof refreshJobsList === 'function') await refreshJobsList(d.filename); if(typeof refreshStatus === 'function') refreshStatus();
  const st = document.getElementById('status');
  if(st) st.textContent = 'Generiert & geladen: ' + d.filename;
};


window.refreshJobsList = async function(selectName){
  try{
    const r = await fetch('/api/job?list=1&_=' + Date.now());
    const d = await r.json().catch(()=>null);
    const items = Array.isArray(d) ? d : (d && Array.isArray(d.jobs) ? d.jobs : null);
    const sel = document.querySelector('select[id*="job"], #job_select, #job_file_select');
    if(sel && items){
      const cur = selectName || sel.value;
      sel.innerHTML = '<option value="">-- Job wählen --</option>' + items.map(n => `<option value="${n}">${n}</option>`).join('');
      if(cur) sel.value = cur;
    }
  }catch(_){}
};

window.__normModKey = window.__normModKey || function(v){
  return String(v || '')
    .toLowerCase()
    .replace(/^.*[/\\]/, '')
    .replace(/^lib/, '')
    .replace(/\.(so|synapsdsp|dll|dylib)$/i, '')
    .replace(/[^a-z0-9]+/g, '');
};
window.__ensureModInSelect = function(sel, target){
  if(!sel || !target) return false;
  if(window.__pickModOption(sel, target)) return true;
  const tKey = window.__normModKey(target);
  const pool = []
    .concat(Array.isArray(window.MODULES) ? window.MODULES : [])
    .concat(Array.isArray(window.FX_MODULES) ? window.FX_MODULES : []);
  const hit = pool.find(m => {
    if(!m || typeof m !== 'object') return false;
    const keys = [m.id, m.name, m.file, m.path].map(window.__normModKey).filter(Boolean);
    return keys.includes(tKey);
  });
  if(hit){
    const val = hit.id || hit.name || hit.file || target;
    if(!Array.from(sel.options || []).some(o => o.value === val)){
      const opt = document.createElement('option');
      opt.value = val;
      opt.textContent = `${hit.name || hit.id} (${hit.file || 'fx'})`;
      sel.appendChild(opt);
    }
    sel.value = val;
    return true;
  }
  return false;
};

window.__pickModOption = window.__pickModOption || function(sel, target){
  if(!sel || !target) return false;
  const opts = Array.from(sel.options || []);
  const tRaw = String(target).trim();
  const tKey = window.__normModKey(tRaw);
  let hit = opts.find(o => o.value === tRaw || o.textContent.trim() === tRaw);
  if(!hit && tKey) hit = opts.find(o => window.__normModKey(o.value) === tKey || window.__normModKey(o.textContent) === tKey);
  if(!hit && tKey) hit = opts.find(o => {
    const ok = window.__normModKey(o.value || o.textContent);
    return ok && (ok.includes(tKey) || tKey.includes(ok));
  });
  if(hit){ sel.value = hit.value; return true; }
  return false;
};

window.__forceSyncJobModules = function(job){
  const j = job || window.__LAST_JOB || window.CURRENT;
  if(!j || typeof j !== 'object') return;
  const cfg = (j.config && typeof j.config === 'object') ? j.config : j;
  const atmo = (cfg.atmosphere && typeof cfg.atmosphere === 'object')
    ? cfg.atmosphere
    : ((j.atmosphere && typeof j.atmosphere === 'object') ? j.atmosphere : null);

  const dspPool = Array.isArray(window.MODULES) ? window.MODULES : [];
  const fxPool  = Array.isArray(window.FX_MODULES) ? window.FX_MODULES : [];
  const allPool = dspPool.concat(fxPool);

  const norm = (v) => String(v || '')
    .toLowerCase()
    .replace(/^.*[/\\]/, '')
    .replace(/^lib/, '')
    .replace(/_mod(?=\.so|$)/, '')
    .replace(/\.(so|synapsdsp|dll|dylib)$/i, '')
    .replace(/[^a-z0-9]+/g, '');

  // FX-/Chain-Module, die im DSP-Synth-Dropdown nicht als "(sync)"-Leiche landen sollen
  const chainOnlyKeys = new Set([
    'cloudreverb', 'chainreverb', 'chainfilter', 'chaindelay',
    'chainphaser', 'chainchorus', 'chaincomp', 'chainduck',
    'chainsaturator', 'chainbitcrusher', 'stereodelay', 'tapedubecho'
  ]);

  const findInPool = (pool, cand) => {
    const ck = norm(cand);
    if(!ck) return null;
    return pool.find(m => m && [m.path, m.id, m.name, m.file].some(x => norm(x) === ck)) || null;
  };

  // 1) Alte "(sync)"-Optionen aus #sources_list select.modsel aufräumen
  const modSels = Array.from(document.querySelectorAll('#sources_list select.modsel'));
  modSels.forEach(sel => {
    Array.from(sel.options || []).forEach(opt => {
      if(/\(sync\)\s*$/i.test(opt.textContent || '')) opt.remove();
    });
  });

  // 2) Sources & FX-Chains sauber gegen dspPool / fxPool abgleichen
  if(window.CURRENT && window.CURRENT.atmosphere && Array.isArray(window.CURRENT.atmosphere.sources)){
    const srcList = (atmo && Array.isArray(atmo.sources)) ? atmo.sources : [];
    window.CURRENT.atmosphere.sources.forEach((s, i) => {
      if(!s || typeof s !== 'object') return;
      const fromJob = srcList[i] || {};
      const cand = s.path || fromJob.path || fromJob.module || fromJob.name || s.module || s.name || '';
      const ck = norm(cand);
      const inFx = findInPool(fxPool, cand);
      const inDsp = findInPool(dspPool, cand);

      if(chainOnlyKeys.has(ck) && inFx && !inDsp){
        // Chain-FX aus DSP-Source-Slot in fx_chain verschieben, statt als Synth zu führen
        s.fx_chain = Array.isArray(s.fx_chain) ? s.fx_chain : [];
        const already = s.fx_chain.some(x => norm(x && x.path) === norm(inFx.path));
        if(!already){
          s.fx_chain.unshift({
            path: inFx.path,
            wet: s.wet ?? 0.35,
            mod_depth: s.mod_depth ?? 0.25,
            mod_rate_hz: s.mod_rate_hz ?? 0.03,
            smart_morph: true,
            morph_smooth_sec: s.morph_smooth_sec ?? 50,
            morph_seed_offset: 0,
            param_overrides: {}
          });
        }
        const fallbackDsp = dspPool.find(m => /biorhythm|solaris|spacedrone|aether/i.test(m.path || m.name || '')) || dspPool[0];
        if(fallbackDsp) s.path = fallbackDsp.path;
      } else if(inDsp){
        s.path = inDsp.path;
      } else if(inFx){
        s.path = inFx.path;
      }
    });
  }

  // 3) Nur existierende <option>-Werte in select.modsel setzen (kein blindes Anhängen)
  modSels.forEach((sel, i) => {
    const s = window.CURRENT?.atmosphere?.sources?.[i];
    if(!s || !s.path) return;
    const opts = Array.from(sel.options || []);
    const targetNorm = norm(s.path);
    const hit = opts.find(o => o.value === s.path) || opts.find(o => norm(o.value) === targetNorm);
    if(hit && sel.value !== hit.value){
      sel.value = hit.value;
      s.path = hit.value;
    }
  });
};

const _origApplyJobToForm = window.applyJobToForm;
window.applyJobToForm = function(job){
  const raw = job;
  window.__LAST_JOB = job;
  if(typeof _origApplyJobToForm === 'function') _origApplyJobToForm(job);
  setTimeout(() => {
    if(typeof window.__syncSynapsModuleSelects === 'function') window.__syncSynapsModuleSelects(job);
    if(typeof window.__forceSyncJobModules === 'function') window.__forceSyncJobModules(job);
    setTimeout(() => { if(typeof window.__forceSyncJobModules === 'function') window.__forceSyncJobModules(job); }, 350);
  }, 120); // __syncOnApply
  if(!job || typeof job !== 'object') return;

  const cfg = (job.config && typeof job.config === 'object') ? job.config : job;
  const rawMods = Array.isArray(cfg.modules)
    ? cfg.modules
    : (Array.isArray(job.modules) ? job.modules : []);

  const prevAtmo = (window.CURRENT && window.CURRENT.atmosphere && typeof window.CURRENT.atmosphere === 'object')
    ? window.CURRENT.atmosphere
    : {};
  const prevSources = Array.isArray(prevAtmo.sources) ? prevAtmo.sources : [];

  const normMods = rawMods.map((m, idx) => {
    const item = Object.assign({}, m || {});
    const modName = item.module || item.name || item.id || ('mod_' + idx);
    item.module = modName;
    if(!item.kind) item.kind = (item.wet !== undefined && item.gain_db === undefined) ? 'fx' : 'dsp';
    if(item.gain_db === undefined && item.kind === 'dsp') item.gain_db = -15.0;
    if(item.pan === undefined && item.kind === 'dsp') item.pan = 0;
    if(item.mod_depth === undefined) item.mod_depth = 0.25;
    if(item.mod_rate === undefined) item.mod_rate = 0.03;
    if(item.mod_rate_hz === undefined) item.mod_rate_hz = item.mod_rate;
    if(item.morph_smooth_sec === undefined) item.morph_smooth_sec = item.smooth_s ?? 45;
    if(item.morph_seed_offset === undefined) item.morph_seed_offset = item.seed_offset ?? (idx * 101);
    return item;
  });

  const dspMods = normMods.filter(m => m.kind !== 'fx');
  const fxMods = normMods.filter(m => m.kind === 'fx');

  const jobAtmoSources = (cfg.atmosphere && Array.isArray(cfg.atmosphere.sources))
    ? cfg.atmosphere.sources
    : ((job.atmosphere && Array.isArray(job.atmosphere.sources)) ? job.atmosphere.sources : null);

  const mappedSources = jobAtmoSources
    ? jobAtmoSources.map((s) => Object.assign({}, s || {}, {
        fx_chain: Array.isArray(s?.fx_chain) ? s.fx_chain.map(x => Object.assign({}, x || {})) : [],
        fx_inserts: Array.isArray(s?.fx_inserts) ? s.fx_inserts.map(x => Object.assign({}, x || {})) : [],
        param_overrides: Object.assign({}, s?.param_overrides || {}),
      }))
    : dspMods.map((m, idx) => {
        const pathGuess = m.path || `/opt/synapsDSP/build/lib${m.module}.so`;
        const attachedFx = (idx === 0 && fxMods.length)
          ? fxMods.map((fx, fIdx) => ({
              module: fx.module,
              path: fx.path || `/opt/synapsDSP/build/lib${fx.module}_mod.so`,
              wet: fx.wet ?? 0.35,
              morph_smooth_sec: fx.morph_smooth_sec ?? fx.smooth_s ?? 60,
              slot: fIdx,
            }))
          : [];
        return {
          name: m.module,
          module: m.module,
          path: pathGuess,
          gain_db: m.gain_db ?? -14.0,
          pan: m.pan ?? 0,
          mod_depth: m.mod_depth ?? 0.35,
          mod_rate_hz: m.mod_rate_hz ?? m.mod_rate ?? 0.035,
          morph_smooth_sec: m.morph_smooth_sec ?? m.smooth_s ?? 45,
          morph_seed_offset: m.morph_seed_offset ?? m.seed_offset ?? (idx * 101),
          smart_morph: (m.smart_morph !== undefined) ? Boolean(m.smart_morph) : true,
          fx_chain: [],
          fx_inserts: attachedFx,
          param_overrides: Object.assign({}, m.param_overrides || {}),
        };
      });

  const nextAtmo = {
    sources: mappedSources,
  };

  const nextMasterFx = Array.isArray(cfg.master_fx)
    ? cfg.master_fx.map(x => Object.assign({}, x || {}))
    : (Array.isArray(job.master_fx) ? job.master_fx.map(x => Object.assign({}, x || {})) : []);

  window.CURRENT = Object.assign({}, cfg, {
    modules: normMods,
    atmosphere: nextAtmo,
    master_fx: nextMasterFx,
  });
  try{ CURRENT = window.CURRENT; }catch(_){}

  const setVal = (id, v) => {
    const el = document.getElementById(id);
    if(el && v !== undefined && v !== null) el.value = String(v);
  };
  setVal('p_id', cfg.render_id || cfg.id);
  setVal('p_title', cfg.title);
  setVal('p_dur', cfg.duration_s);
  setVal('p_sr', cfg.sample_rate);
  setVal('p_base', cfg.base_hz);
  setVal('p_drift', cfg.drift_hz);
  setVal('p_period', cfg.drift_period_s || cfg.drift_period);
  setVal('p_bin_gain', cfg.bin_gain_db);
  setVal('p_lufs', cfg.target_lufs);
  setVal('p_tp', cfg.true_peak_db || cfg.true_peak);
  setVal('p_fade_in', cfg.fade_in_s || cfg.fade_in);
  setVal('p_fade_out', cfg.fade_out_s || cfg.fade_out);

  try{ if(typeof renderAll === 'function') renderAll(); }catch(e){ console.error('renderAll failed:', e); }
  try{ if(typeof renderModules === 'function') renderModules(); }catch(e){ console.error('renderModules failed:', e); }
  try{ if(typeof renderRamp === 'function') renderRamp(); }catch(e){ console.error('renderRamp failed:', e); }
  window.__syncSynapsHeaderAndMorph(job);
  window.__syncSynapsModuleSelects(job);
};


window.__resolveSynapsModPath = function(entry, isFx){
  const mods = Array.isArray(window.MODULES) ? window.MODULES : (typeof MODULES !== 'undefined' ? MODULES : []);
  const fxMods = Array.isArray(window.FX_MODULES) ? window.FX_MODULES : [];
  const pool = isFx ? fxMods.concat(mods) : mods.concat(fxMods);
  const norm = (v) => String(v || '')
    .trim().toLowerCase()
    .split('/').pop()
    .replace(/\.synapsdsp$/, '')
    .replace(/^(lib|synaps_)/, '')
    .replace(/(_mod|_dsp)?\.so$/, '');

  const rawPath = String((entry && entry.path) || '').trim();
  if (rawPath.endsWith('.so')) {
    const exact = pool.find(m => String(m.path || '').toLowerCase() === rawPath.toLowerCase());
    if (exact) return exact.path;
  }
  const stem = norm(rawPath || (entry && (entry.module || entry.name || entry.id)) || '');
  if (!stem) return '';
  const hit = pool.find(m => norm(m.path || m.name || m.id) === stem)
    || pool.find(m => String(m.path || '').toLowerCase().includes('/' + stem + '.synapsdsp/'))
    || pool.find(m => String(m.name || m.id || '').toLowerCase().includes(stem));
  return hit ? hit.path : rawPath;
};


window.__syncSynapsHeaderAndMorph = function(jobObj){
  try{
    if(!jobObj || typeof jobObj !== 'object') return;
    const root = (jobObj.config && typeof jobObj.config === 'object') ? jobObj.config : jobObj;
    const bm = jobObj.binaural_morph || root.binaural_morph || jobObj.morph || root.morph || {};

    const seedVal = jobObj.seed ?? root.seed;
    if(seedVal !== undefined && seedVal !== null){
      for(const id of ['p_seed', 'seed', 'job_seed']){
        const el = document.getElementById(id);
        if(el && (el.tagName === 'INPUT' || el.tagName === 'SELECT')){
          el.value = String(seedVal);
          el.dispatchEvent(new Event('input', { bubbles: true }));
          el.dispatchEvent(new Event('change', { bubbles: true }));
        }
      }
    }

    if(jobObj.title){
      const pt = document.getElementById('p_title');
      if(pt && (pt.tagName === 'INPUT' || pt.tagName === 'SELECT')){
        pt.value = String(jobObj.title);
      }
    }

    if(typeof bm.enabled === 'boolean'){
      for(const id of ['bm_en', 'morph_enabled', 'bm_enabled', 'binaural_morph_enabled']){
        const el = document.getElementById(id);
        if(el && el.type === 'checkbox'){
          el.checked = bm.enabled;
          el.dispatchEvent(new Event('change', { bubbles: true }));
        }
      }
    }

    const mapPairs = [
      ['bm_depth', bm.depth],
      ['bm_blend', bm.ramp_blend],
      ['bm_smooth', bm.smooth_s],
      ['bm_bmin', bm.beat_min_hz],
      ['bm_bmax', bm.beat_max_hz],
      ['bm_cmin', bm.base_min_hz],
      ['bm_cmax', bm.base_max_hz],
      ['bm_dmax', bm.drift_max_hz],
      ['bm_seed', bm.seed_offset],
    ];
    for(const [id, val] of mapPairs){
      if(val === undefined || val === null) continue;
      const el = document.getElementById(id);
      if(el && (el.tagName === 'INPUT' || el.tagName === 'SELECT')){
        el.value = String(val);
      }
    }
  }catch(e){
    console.warn('syncSynapsHeaderAndMorph err:', e);
  }
};
window.__syncSynapsModuleSelects = function(jobObj){
  try {
    const root = (jobObj && jobObj.config && typeof jobObj.config === 'object') ? jobObj.config : (jobObj || window.CURRENT || {});
    const rawMods = Array.isArray(root.modules) ? root.modules
      : (Array.isArray(jobObj && jobObj.modules) ? jobObj.modules
      : ((root.atmosphere && Array.isArray(root.atmosphere.sources)) ? root.atmosphere.sources : []));

    const setVal = (id, v) => {
      const el = document.getElementById(id);
      if (el && v !== undefined && v !== null) el.value = String(v);
    };
    const setChk = (id, v) => {
      const el = document.getElementById(id);
      if (el && typeof v === 'boolean') el.checked = v;
    };

    if (jobObj && typeof jobObj === 'object') {
      window.__syncSynapsHeaderAndMorph(jobObj);
      setVal('render_id', jobObj.render_id);
      setVal('title', jobObj.title);
      setVal('seed', jobObj.seed);
      const bm = jobObj.binaural_morph || root.binaural_morph || root.morph;
      if (bm && typeof bm === 'object') {
        setChk('morph_enabled', Boolean(bm.enabled));
        setVal('morph_depth', bm.depth);
        setVal('morph_ramp_blend', bm.ramp_blend);
        setVal('morph_smooth_s', bm.smooth_s);
        setVal('beat_min_hz', bm.beat_min_hz);
        setVal('beat_max_hz', bm.beat_max_hz);
        setVal('base_min_hz', bm.base_min_hz);
        setVal('base_max_hz', bm.base_max_hz);
        setVal('drift_max_hz', bm.drift_max_hz);
      }
    }

    if (window.CURRENT && typeof window.CURRENT === 'object') {
      window.CURRENT.atmosphere = window.CURRENT.atmosphere || {};
      const dspItems = rawMods.filter(m => m && (m.kind || 'dsp') !== 'fx');
      const fxItems = rawMods.filter(m => m && m.kind === 'fx');

      if (dspItems.length) {
        window.CURRENT.atmosphere.sources = dspItems.map((m, i) => {
          const prev = (Array.isArray(window.CURRENT.atmosphere.sources) && window.CURRENT.atmosphere.sources[i]) || {};
          const resolved = (typeof window.__resolveSynapsModPath === 'function')
            ? window.__resolveSynapsModPath(m, false)
            : (m.path || '');
          const next = Object.assign({}, prev, m, {
            type: 'synaps_dsp',
            path: resolved || prev.path || '',
            gain_db: m.gain_db ?? prev.gain_db ?? -18.0,
            pan: m.pan ?? prev.pan ?? 0,
            mod_depth: m.mod_depth ?? prev.mod_depth ?? 0.3,
            mod_rate_hz: m.mod_rate_hz ?? prev.mod_rate_hz ?? 0.035,
            smart_morph: m.smart_morph ?? prev.smart_morph ?? true,
            fx_chain: Array.isArray(m.fx_chain) ? m.fx_chain : [],
          });
          if (i === 0 && fxItems.length) {
            next.fx_chain = fxItems.map(fx => ({
              path: (typeof window.__resolveSynapsModPath === 'function')
                ? window.__resolveSynapsModPath(fx, true)
                : (fx.path || ''),
              wet: fx.wet ?? 0.35,
              mod_depth: fx.mod_depth ?? 0.25,
              mod_rate_hz: fx.mod_rate_hz ?? 0.03,
              smart_morph: fx.smart_morph ?? true,
              morph_smooth_sec: fx.morph_smooth_sec ?? 50,
              morph_seed_offset: fx.morph_seed_offset ?? 0,
              param_overrides: fx.param_overrides || {},
            }));
          }
          return next;
        });
      }

      const mfx = Array.isArray(jobObj && jobObj.master_fx) ? jobObj.master_fx
        : (Array.isArray(root.master_fx) ? root.master_fx : null);
      if (mfx && mfx.length) {
        window.CURRENT.master_fx = mfx.map(fx => ({
          path: (typeof window.__resolveSynapsModPath === 'function')
            ? window.__resolveSynapsModPath(fx, true)
            : (fx.path || ''),
          wet: fx.wet ?? 0.25,
          mod_depth: fx.mod_depth ?? 0.25,
          mod_rate_hz: fx.mod_rate_hz ?? 0.025,
          smart_morph: fx.smart_morph ?? true,
          morph_smooth_sec: fx.morph_smooth_sec ?? 60,
          morph_seed_offset: fx.morph_seed_offset ?? 0,
          param_overrides: fx.param_overrides || {},
        }));
      }

      if (typeof renderAll === 'function') renderAll();
    }
  } catch (e) {
    console.warn('syncSynapsModuleSelects err:', e);
  }
};
window.hydrateJobIntoUI = async function(raw){
  if(!raw || typeof raw !== 'object') return;
  const cfg = (raw.config && typeof raw.config === 'object') ? raw.config : raw;
  let mods = [];
  try{
    const mr = await fetch('/api/modules?_=' + Date.now());
    const md = await mr.json().catch(()=>null);
    if (md && Array.isArray(md.fx_modules) && md.fx_modules.length) window.FX_MODULES = md.fx_modules;
    mods = Array.isArray(md) ? md : (Array.isArray(md?.modules) ? md.modules : []);
  }catch(_){}

  const findModPath = (name, isFx=false) => {
    const n = String(name || '').toLowerCase();
    if(!n) return '';
    const hit = mods.find(m => {
      const hay = `${m.name||''} ${m.file||''} ${m.path||''}`.toLowerCase();
      return hay.includes(n) && (!isFx || hay.includes('fx') || hay.includes('echo') || hay.includes('sat') || hay.includes('reverb'));
    }) || mods.find(m => `${m.name||''} ${m.file||''} ${m.path||''}`.toLowerCase().includes(n));
    return hit ? (hit.path || '') : '';
  };

  const rawSources = Array.isArray(cfg.atmosphere?.sources)
    ? cfg.atmosphere.sources
    : (Array.isArray(cfg.modules) ? cfg.modules : null);

  const sources = rawSources ? rawSources.map((m, i) => ({
    type: m.type || m.kind || 'synaps_dsp',
    name: m.name || '',
    path: m.path || findModPath(m.name, false),
    gain_db: m.gain_db ?? -12,
    pan: m.pan ?? 0,
    smart_morph: m.smart_morph !== false,
    mod_depth: m.mod_depth ?? 0.35,
    mod_rate_hz: m.mod_rate_hz ?? m.mod_rate ?? 0.035,
    morph_smooth_sec: m.morph_smooth_sec ?? m.smooth_s ?? 45,
    morph_seed_offset: m.morph_seed_offset ?? m.seed_offset ?? (i * 137),
    param_overrides: m.param_overrides || {},
    fx_chain: Array.isArray(m.fx_chain) ? m.fx_chain : (Array.isArray(m.fx_inserts) ? m.fx_inserts : [])
  })) : null;

  const masterFx = Array.isArray(cfg.master_fx)
    ? normalizeFxList(cfg.master_fx, true).map((fx, i) => Object.assign({}, fx, {
        path: fx.path || findModPath(fx.name, true),
        morph_seed_offset: fx.morph_seed_offset || (500 + i * 97)
      }))
    : null;

  const bm = cfg.binaural_morph || cfg.morph || {};
  const durVal = cfg.duration_sec ?? cfg.duration_s ?? 3600;
  const binGain = cfg.binaural_gain_db ?? cfg.bin_gain_db ?? -18;

  const nextCurrent = Object.assign({}, (typeof CURRENT !== 'undefined' && CURRENT) || window.CURRENT || {}, {
    id: cfg.render_id || cfg.id || raw.id || '',
    title: cfg.title || raw.title || '',
    seed: cfg.seed ?? raw.seed ?? 0,
    sample_rate: cfg.sample_rate ?? 48000,
    duration_sec: durVal,
    base_hz: cfg.base_hz ?? 136.1,
    drift_hz: cfg.drift_hz ?? 3.5,
    drift_period_sec: cfg.drift_period_sec ?? cfg.drift_period_s ?? 240,
    binaural_gain_db: binGain,
    target_lufs: cfg.target_lufs ?? -16,
    true_peak_db: cfg.true_peak_db ?? cfg.true_peak_dbtp ?? -1,
    fade_in_sec: cfg.fade_in_sec ?? cfg.fade_in_s ?? 12,
    fade_out_sec: cfg.fade_out_sec ?? cfg.fade_out_s ?? 18,
    dc_block: cfg.dc_block !== false,
    duck_binaural_on_peaks: cfg.duck_binaural_on_peaks ?? (cfg.duck_binaural !== false),
    beat_ramp: Array.isArray(cfg.beat_ramp) ? cfg.beat_ramp : ((typeof CURRENT !== 'undefined' && CURRENT?.beat_ramp) || []),
    binaural_morph: {
      enabled: bm.enabled !== false,
      depth: bm.depth ?? 0.25,
      ramp_blend: bm.ramp_blend ?? 0.25,
      morph_smooth_sec: bm.morph_smooth_sec ?? bm.smooth_s ?? 120,
      beat_min_hz: bm.beat_min_hz ?? 1,
      beat_max_hz: bm.beat_max_hz ?? 18,
      base_min_hz: bm.base_min_hz ?? 120,
      base_max_hz: bm.base_max_hz ?? 240,
      drift_max_hz: bm.drift_max_hz ?? 8,
      seed_offset: bm.seed_offset ?? 777
    },
    atmosphere: Object.assign({}, ((typeof CURRENT !== 'undefined' && CURRENT?.atmosphere) || {}), sources ? { sources } : { sources: [] })
  });
  if(masterFx){
    const arr = Array.isArray(masterFx) ? masterFx : [masterFx];
    nextCurrent.master_fx = arr.map((fx) => {
      const o = Object.assign({}, fx || {});
      const base = o.name || o.module || o.id || (o.path ? o.path.split('/').pop().replace(/^lib/, '').replace(/\.so$/, '') : 'master_fx');
      o.name = o.name || base;
      o.module = o.module || base;
      o.label = o.label || base;
      return o;
    });
  }

  window.CURRENT = nextCurrent;
  try{ CURRENT = nextCurrent; }catch(_){}

  const map = {
    dur: nextCurrent.duration_sec,
    p_id: nextCurrent.id,
    p_title: nextCurrent.title,
    p_seed: nextCurrent.seed,
    p_sr: nextCurrent.sample_rate,
    p_dur: nextCurrent.duration_sec,
    p_base_hz: nextCurrent.base_hz,
    p_drift_hz: nextCurrent.drift_hz,
    p_drift_period: nextCurrent.drift_period_sec,
    p_bin_gain: nextCurrent.binaural_gain_db,
    p_lufs: nextCurrent.target_lufs,
    p_tp: nextCurrent.true_peak_db,
    p_fi: nextCurrent.fade_in_sec,
    p_fo: nextCurrent.fade_out_sec,
    bm_depth: nextCurrent.binaural_morph.depth,
    bm_blend: nextCurrent.binaural_morph.ramp_blend,
    bm_smooth: nextCurrent.binaural_morph.morph_smooth_sec,
    bm_bmin: nextCurrent.binaural_morph.beat_min_hz,
    bm_bmax: nextCurrent.binaural_morph.beat_max_hz,
    bm_cmin: nextCurrent.binaural_morph.base_min_hz,
    bm_cmax: nextCurrent.binaural_morph.base_max_hz,
    bm_dmax: nextCurrent.binaural_morph.drift_max_hz,
    bm_seed: nextCurrent.binaural_morph.seed_offset
  };
  for(const [id, val] of Object.entries(map)){
    const el = document.getElementById(id);
    if(el && val !== undefined && val !== null) el.value = String(val);
  }
  const dcEl = document.getElementById('p_dc'); if(dcEl) dcEl.checked = !!nextCurrent.dc_block;
  const dkEl = document.getElementById('p_duck'); if(dkEl) dkEl.checked = !!nextCurrent.duck_binaural_on_peaks;
  const bmEn = document.getElementById('bm_en'); if(bmEn) bmEn.checked = !!nextCurrent.binaural_morph.enabled;

  if(typeof renderAll === 'function') { try{ renderAll(); }catch(e){ console.error('renderAll:', e); } }
  if(typeof renderRamp === 'function') { try{ renderRamp(); }catch(e){ console.error('renderRamp:', e); } }
  if(typeof renderMasterFx === 'function') { try{ renderMasterFx(); }catch(e){ console.error('renderMasterFx:', e); } }
};


async function renderSelectedJob(){
  const sel = document.getElementById('jobfile');
  const msg = document.getElementById('job_msg');
  const name = sel ? sel.value : '';
  if(!name){ if(msg) msg.textContent = 'Kein Job gewählt'; return; }
  const dur = Number(document.getElementById('p_dur')?.value || document.getElementById('dur')?.value || 3600);
  if(msg) msg.textContent = 'Starte Job-Render: ' + name + '...';
  try{
    const res = await fetch('/api/render', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({ job: name, job_name: name, duration: dur, duration_sec: dur, duration_s: dur })
    });
    const data = await res.json().catch(()=>({}));
    if(!res.ok || data.ok === false){
      if(msg) msg.textContent = 'Render-Fehler: ' + (data.message || data.error || res.status);
      return;
    }
    if(msg) msg.textContent = 'Render gestartet: ' + name;
    if(typeof refreshStatus === 'function') refreshStatus();
    if(typeof refreshOutputs === 'function') refreshOutputs();
  }catch(e){
    if(msg) msg.textContent = 'Render-Fehler: ' + (e.message || e);
  }
}

</script>

<div id="synaps_rack_strip" class="synaps-rack-strip">
  <div class="synaps-rack-card">
    <h4><span>synapsDSP · Module & Echtzeit</span><button type="button" id="rack_btn_dsp">Sync</button></h4>
    <div class="synaps-rack-kv"><span>DSP Admin (:8099)</span><span class="synaps-rack-badge" id="rack_dsp_badge">...</span></div>
    <div class="synaps-rack-kv"><span>Bestand</span><span class="synaps-rack-badge" id="rack_dsp_counts">-</span></div>
    <div class="synaps-rack-kv"><span>Echtzeit-Override</span><button type="button" id="rack_btn_rt_push">Push Job</button></div>
    <div class="synaps-rack-scroll" id="rack_dsp_list"></div>
  </div>
  <div class="synaps-rack-card">
    <h4><span>synapsBrain · Kanal & Publish</span><button type="button" id="rack_btn_brain">Poll</button></h4>
    <div class="synaps-rack-kv"><span>Brain (:8777)</span><span class="synaps-rack-badge" id="rack_brain_badge">...</span></div>
    <div class="synaps-rack-kv"><span>PG Products / Assets</span><span class="synaps-rack-badge" id="rack_pg_counts">-</span></div>
    <div class="synaps-rack-kv"><span>Publish-Log</span><span class="synaps-rack-badge warn" id="rack_pub_badge">check</span></div>
    <div class="synaps-rack-scroll" id="rack_brain_lines"></div>
  </div>
  <div class="synaps-rack-card">
    <h4><span>Tensoren & File-Management</span><button type="button" id="rack_btn_tensor">+ Tensor</button></h4>
    <div class="synaps-rack-kv">
      <input id="rack_file_q" placeholder="Filter Jobs / Waves / Zips..." style="flex:1;padding:2px 6px;font-size:11px;">
      <button type="button" id="rack_btn_filter">Filter</button>
    </div>
    <div class="synaps-rack-scroll" id="rack_tensor_list"></div>
    <div class="synaps-rack-scroll" id="rack_file_list"></div>
  </div>
</div>


<div id="synaps_dock" class="synaps-dock">
  <div id="synaps_dock_handle" class="synaps-dock-handle" title="Ziehen zum Ändern der Log-Höhe"></div>
  <div class="synaps-dock-bar">
    <span><strong>LIVE LOG & TELEMETRIE</strong></span>
    <span style="display:flex;gap:5px;">
      <button type="button" onclick="window.__synapsDockH&&window.__synapsDockH(110)">110px</button>
      <button type="button" onclick="window.__synapsDockH&&window.__synapsDockH(240)">240px</button>
      <button type="button" onclick="window.__synapsDockH&&window.__synapsDockH(420)">420px</button>
      <button type="button" id="synaps_dock_publog">Publish-Log</button>
      <button type="button" onclick="document.getElementById('synaps_dock_pre').textContent=''">Clear</button>
    </span>
  </div>
  <pre id="synaps_dock_pre" class="synaps-dock-pre"></pre>
</div>
<script>
(function(){
  if(window.__SYNAPS_RACK_LIVE__) return;
  window.__SYNAPS_RACK_LIVE__ = true;
  document.body.classList.add("rack-ui");
  const strip = document.getElementById("synaps_rack_strip");
  const top = document.querySelector(".topbar,header,.header") || document.body.firstElementChild;
  if(document.body){
    const hdr = document.querySelector('.topbar,header,.header');
    if(hdr){ document.body.prepend(hdr); }
    if(strip){
      if(hdr && hdr.parentNode === document.body){ hdr.insertAdjacentElement('afterend', strip); }
      else { document.body.prepend(strip); }
    }
    function hideLegacyLogs(){
      for(const el of document.querySelectorAll('pre,div,section')){
        if(el.id === 'synaps_dock_pre' || el.closest('#synaps_dock')) continue;
        const txt = (el.textContent || '');
        if((txt.includes('(noch kein Log)') || txt.trim() === 'LOG (LIVE)') && el.offsetHeight < 520){
          const box = el.closest('.card,.panel,.box,section') || el;
          box.style.display = 'none';
        }
      }
    }
    hideLegacyLogs();
    setTimeout(hideLegacyLogs, 600);
    setTimeout(hideLegacyLogs, 2000);
  }
  const pre = document.getElementById("synaps_dock_pre");
  const hdl = document.getElementById("synaps_dock_handle");
  function setH(h){
    const v = Math.max(70, Math.min(window.innerHeight*0.72, h));
    if(pre) pre.style.height = v + "px";
    document.body.style.paddingBottom = (v + 48) + "px";
    localStorage.setItem("synaps_dock_h", String(Math.round(v)));
  }
  window.__synapsDockH = setH;
  setH(Number(localStorage.getItem("synaps_dock_h") || "155"));
  let drag=false;
  if(hdl){
    hdl.addEventListener("pointerdown", e=>{drag=true;hdl.setPointerCapture(e.pointerId);});
    hdl.addEventListener("pointermove", e=>{if(drag)setH(window.innerHeight-e.clientY-24);});
    hdl.addEventListener("pointerup", ()=>{drag=false;});
  }
  async function poll(){
    try{
      const m = await fetch("/api/modules?_="+Date.now()).then(r=>r.json());
      const mods=m.modules||[], fxs=m.fx_modules||[];
      const b=document.getElementById("rack_dsp_badge"); if(b){b.textContent="OK";b.className="synaps-rack-badge ok";}
      const c=document.getElementById("rack_dsp_counts"); if(c) c.textContent=mods.length+" synth / "+fxs.length+" fx";
      const l=document.getElementById("rack_dsp_list");
      if(l) l.innerHTML=mods.slice(0,20).map(x=>{const n=x.name||x.id;return '<div class="synaps-rack-row"><span style="cursor:pointer;color:#93c5fd;" onclick="window.__rtSelectMod&&window.__rtSelectMod(\''+n+'\')">'+n+'</span></div>';}).join("");
    }catch(_){}
    try{
      const t = await fetch("/api/rack_telemetry?_="+Date.now()).then(r=>r.json());
      const b=document.getElementById("rack_brain_badge");
      if(b){b.textContent=t.port_8777_open?"LISTEN":"DOWN";b.className="synaps-rack-badge "+(t.port_8777_open?"ok":"warn");}
      const pg=document.getElementById("rack_pg_counts");
      if(pg) pg.textContent=(t.pg_products??"?")+" / "+(t.pg_assets??"?");
      const pb=document.getElementById("rack_pub_badge");
      if(pb){pb.textContent=(t.publish_log_bytes||0)+"B";pb.className="synaps-rack-badge "+(t.publish_log_bytes?"ok":"warn");}
      const bl=document.getElementById("rack_brain_lines");
      if(bl) bl.innerHTML=(t.lines||[]).map(x=>'<div class="synaps-rack-row"><span>'+x+'</span></div>').join("");
      const tl=document.getElementById("rack_tensor_list");
      if(tl) tl.innerHTML=(t.tensors||[]).map(x=>'<div class="synaps-rack-row"><span>'+x.name+'</span><span>'+(x.shape||"")+'</span></div>').join("");
      const q=(document.getElementById("rack_file_q")?.value||"").toLowerCase();
      const fl=document.getElementById("rack_file_list");
      if(fl) fl.innerHTML=(t.files||[]).filter(f=>!q||String(f).toLowerCase().includes(q)).slice(0,20).map(f=>'<div class="synaps-rack-row"><span>'+f+'</span></div>').join("");
    }catch(_){}
  }
  document.getElementById("rack_btn_dsp")?.addEventListener("click", poll);
  document.getElementById("rack_btn_brain")?.addEventListener("click", poll);
  document.getElementById("rack_btn_filter")?.addEventListener("click", poll);
  document.getElementById("rack_btn_rt_push")?.addEventListener("click", async ()=>{
    const r = await fetch("/api/rack_realtime",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({action:"push_job",job:window.__LAST_GENERATED_JOB||{}})});
    const d = await r.json().catch(()=>({}));
    if(pre){pre.textContent += "[rt] "+JSON.stringify(d)+"\n";pre.scrollTop=pre.scrollHeight;}
  });
  document.getElementById("rack_btn_tensor")?.addEventListener("click", async ()=>{
    const seed = Number(document.getElementById("p_seed")?.value||document.getElementById("gen_seed")?.value||42091);
    const mood = document.getElementById("gen_mood")?.value||"biorhythm_focus";
    const r = await fetch("/api/rack_tensors",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({seed,mood,job:window.__LAST_GENERATED_JOB||{}})});
    const d = await r.json().catch(()=>({}));
    if(pre){pre.textContent += "[tensor] "+JSON.stringify(d)+"\n";pre.scrollTop=pre.scrollHeight;}
    poll();
  });
  document.getElementById("synaps_dock_publog")?.addEventListener("click", async ()=>{
    const t = await fetch("/api/rack_telemetry?_="+Date.now()).then(r=>r.json());
    if(pre){pre.textContent = t.publish_log_tail || "Kein Publish-Log vorhanden.";pre.scrollTop=pre.scrollHeight;}
  });
  poll();
  setInterval(poll, 15000);

  // === Echtzeit-Parameter Rack-Logik ===
  const rtRack = document.getElementById("synaps_rt_rack");
  if(rtRack && strip && strip.parentNode){
    strip.insertAdjacentElement("afterend", rtRack);
  }
  let __rtModules = [];
  let __rtValues = {};
  let __rtTimer = null;

  function rtLog(msg){
    if(pre){
      pre.textContent += "[rt-param] " + msg + "\n";
      pre.scrollTop = pre.scrollHeight;
    }
  }

  function rtSetBadge(txt, cls){
    const b = document.getElementById("rt_status_badge");
    if(!b) return;
    b.textContent = txt;
    b.className = "synaps-rack-badge " + (cls || "");
  }

  async function rtPushNow(){
    const sel = document.getElementById("rt_mod_sel");
    const modName = sel ? sel.value : "";
    if(!modName) return;
    const payload = {
      action: "param_override",
      module: modName,
      params: __rtValues[modName] || {},
      ts: new Date().toISOString()
    };
    try{
      const r = await fetch("/api/rack_realtime", {
        method:"POST", headers:{"Content-Type":"application/json"},
        body: JSON.stringify(payload)
      });
      const d = await r.json().catch(()=>({}));
      rtSetBadge(d.ok ? "synced" : "err", d.ok ? "ok" : "warn");
      rtLog(modName + " -> " + (d.ok ? "OK" : JSON.stringify(d)));
    }catch(e){
      rtSetBadge("err", "warn");
      rtLog("ERR " + e.message);
    }
  }

  function rtSchedulePush(){
    const auto = document.getElementById("rt_auto_push");
    if(auto && !auto.checked) return;
    clearTimeout(__rtTimer);
    rtSetBadge("pending", "warn");
    __rtTimer = setTimeout(rtPushNow, 180);
  }

  function rtRenderParams(modName){
    const grid = document.getElementById("rt_param_grid");
    if(!grid) return;
    const mod = __rtModules.find(x => (x.name || x.id) === modName);
    const params = (mod && Array.isArray(mod.params)) ? mod.params : [];
    if(!params.length){
      grid.innerHTML = '<div style="font-size:11px;color:#64748b;">Keine Parameter im Manifest für ' + modName + '.</div>';
      return;
    }
    if(!__rtValues[modName]) __rtValues[modName] = {};
    grid.innerHTML = params.map((pm, idx) => {
      const pname = pm.label || pm.name || pm.key || pm.title || pm.id || ("param_" + idx);
      const min = (pm.min !== undefined) ? Number(pm.min) : 0;
      const max = (pm.max !== undefined) ? Number(pm.max) : 1;
      const def = (pm.default !== undefined) ? Number(pm.default) : ((min + max) / 2);
      const val = (__rtValues[modName][pname] !== undefined) ? Number(__rtValues[modName][pname]) : def;
      __rtValues[modName][pname] = val;
      const span = Math.abs(max - min);
      const step = (pm.step !== undefined) ? Number(pm.step) : (span > 100 ? 1 : span > 10 ? 0.1 : 0.001);
      const fmt = step >= 1 ? val.toFixed(0) : step >= 0.1 ? val.toFixed(1) : val.toFixed(3);
      return '<div class="rt-param">'
        + '<div class="rt-param-top"><span>' + pname + '</span><span class="rt-param-val" id="rt_val_' + idx + '">' + fmt + '</span></div>'
        + '<input type="range" min="' + min + '" max="' + max + '" step="' + step + '" value="' + val + '" data-mod="' + modName + '" data-pname="' + pname + '" data-idx="' + idx + '" data-step="' + step + '">'
        + '</div>';
    }).join("");

    grid.querySelectorAll('input[type="range"]').forEach(inp => {
      inp.addEventListener("input", () => {
        const mn = inp.getAttribute("data-mod");
        const pn = inp.getAttribute("data-pname");
        const idx = inp.getAttribute("data-idx");
        const st = Number(inp.getAttribute("data-step") || "0.01");
        const v = Number(inp.value);
        if(!__rtValues[mn]) __rtValues[mn] = {};
        __rtValues[mn][pn] = v;
        const lbl = document.getElementById("rt_val_" + idx);
        if(lbl) lbl.textContent = st >= 1 ? v.toFixed(0) : st >= 0.1 ? v.toFixed(1) : v.toFixed(3);
        rtSchedulePush();
      });
    });
  }

  async function rtLoadModules(){
    const sel = document.getElementById("rt_mod_sel");
    if(!sel) return;
    try{
      const m = await fetch("/api/modules?_=" + Date.now()).then(r => r.json());
      __rtModules = [].concat(m.modules || [], m.fx_modules || []);
      const prev = sel.value;
      sel.innerHTML = __rtModules.map(x => {
        const n = x.name || x.id;
        const pc = Array.isArray(x.params) ? x.params.length : 0;
        return '<option value="' + n + '">' + n + ' (' + pc + 'p)</option>';
      }).join("");
      if(prev && __rtModules.some(x => (x.name || x.id) === prev)) sel.value = prev;
      if(sel.value) rtRenderParams(sel.value);
    }catch(e){
      rtSetBadge("err", "warn");
      rtLog("modules err: " + e.message);
    }
  }

  document.getElementById("rt_mod_sel")?.addEventListener("change", e => rtRenderParams(e.target.value));
  document.getElementById("rt_btn_push")?.addEventListener("click", rtPushNow);
  document.getElementById("rt_btn_reset")?.addEventListener("click", () => {
    const sel = document.getElementById("rt_mod_sel");
    if(!sel || !sel.value) return;
    delete __rtValues[sel.value];
    rtRenderParams(sel.value);
    rtSchedulePush();
  });

  function synapsSplitBlocks(){
    const rtRack = document.getElementById("synaps_rt_rack");
    if(!rtRack || !rtRack.parentNode) return;
    if(document.getElementById("synaps_profile_rack")) return;

    const cards = Array.from(document.querySelectorAll("body.rack-ui .card, body.rack-ui .panel, body.rack-ui .box, body.rack-ui section"));
    const profCard = cards.find(el => !el.id.startsWith("synaps_") && /profil\s*&\s*render/i.test((el.querySelector("h2,h3,h4")?.textContent || "")));
    const outCard  = cards.find(el => !el.id.startsWith("synaps_") && /outputs/i.test((el.querySelector("h2,h3,h4")?.textContent || "")));

    const profRack = document.createElement("div");
    profRack.id = "synaps_profile_rack";
    profRack.innerHTML =
      '<h4><span>Profil &amp; Job-Auswahl</span></h4>' +
      '<div class="synaps-subbar" id="synaps_job_io_bar"><span class="synaps-subbar-label">Job-Datei</span></div>';

    const renderRack = document.createElement("div");
    renderRack.id = "synaps_render_rack";
    renderRack.innerHTML =
      '<h4><span>Rendering &amp; Publish</span></h4>' +
      '<div class="synaps-subbar" id="synaps_render_profile_bar"><span class="synaps-subbar-label">Render</span></div>' +
      '<div class="synaps-subbar" id="synaps_render_gen_bar"><span class="synaps-subbar-label">Seed &amp; Publish</span></div>';

    const filesGrid = document.createElement("div");
    filesGrid.id = "synaps_files_split_grid";
    filesGrid.innerHTML =
      '<div id="synaps_files_local_rack"><h4><span>Files · Lokal (./waves)</span></h4><div id="synaps_files_local_body"></div></div>' +
      '<div id="synaps_files_mail_rack"><h4><span>Files · Mail (/srv/synapslabs/releases)</span></h4><div id="synaps_files_mail_body"></div></div>';

    rtRack.insertAdjacentElement("afterend", profRack);
    const dock = document.getElementById("synaps_dock");
    if(dock && dock.parentNode){
      dock.parentNode.insertBefore(renderRack, dock);
      dock.parentNode.insertBefore(filesGrid, dock);
    }

    const ioBar = document.getElementById("synaps_job_io_bar");
    const rpBar = document.getElementById("synaps_render_profile_bar");
    const rgBar = document.getElementById("synaps_render_gen_bar");

    // Controls aus den Bars (falls schon verschoben) oder aus profCard gezielt einsammeln
    const pool = [];
    if(profCard){
      pool.push(...Array.from(profCard.children).filter(c => !/^H[1-6]$/.test(c.tagName)));
    }
    [ioBar, rpBar, rgBar].forEach(bar => {
      if(!bar) return;
      Array.from(bar.children).forEach(c => {
        if(!c.classList.contains("synaps-subbar-label")) pool.push(c);
      });
    });

    pool.forEach(n => {
      const txt = (n.textContent || "");
      const hasFileIO = /job-file|job\s*laden|job\s*speichern/i.test(txt) && !/generieren/i.test(txt);
      const hasRender = /test\/render|flac|mp3|nfs\s*sync|job\s*rendern/i.test(txt);
      if(hasFileIO && ioBar) ioBar.appendChild(n);
      else if(hasRender && rpBar) rpBar.appendChild(n);
      else if(rgBar) rgBar.appendChild(n);
    });
    if(profCard) profCard.style.display = "none";

    if(outCard){
      const lBody = document.getElementById("synaps_files_local_body");
      const mBody = document.getElementById("synaps_files_mail_body");
      const children = Array.from(outCard.children).filter(c => !/^H[1-6]$/.test(c.tagName));
      let mailStart = -1;
      children.forEach((c, idx) => {
        if(/mail\s*pr[üu]fen|auf\s*mail|\/srv\/synapslabs\/releases/i.test(c.textContent || "") && mailStart === -1){
          mailStart = idx;
        }
      });
      if(mailStart > 0){
        children.slice(0, mailStart).forEach(n => lBody.appendChild(n));
        children.slice(mailStart).forEach(n => mBody.appendChild(n));
      } else {
        children.forEach(n => lBody.appendChild(n));
      }
      outCard.style.display = "none";
    }
  }

  function synapsFormatBytes(b){
    const n = Number(b);
    if(!Number.isFinite(n) || n <= 0) return "";
    if(n >= 1073741824) return (n/1073741824).toFixed(2) + " GB";
    if(n >= 1048576) return (n/1048576).toFixed(1) + " MB";
    if(n >= 1024) return (n/1024).toFixed(1) + " KB";
    return n + " B";
  }

  function synapsFormatTs(mt){
    if(typeof mt === "number" && Number.isFinite(mt)){
      const d = new Date(mt * 1000);
      return d.toISOString().replace("T", " ").slice(0, 16);
    }
    return String(mt || "");
  }

  async function synapsFillMailRack(){
    const mRack = document.getElementById("synaps_files_mail_rack");
    const mBody = document.getElementById("synaps_files_mail_body");
    if(!mRack || !mBody) return;
    if(!document.getElementById("synaps_mail_refresh_btn")){
      const h4 = mRack.querySelector("h4");
      if(h4){
        const btn = document.createElement("button");
        btn.id = "synaps_mail_refresh_btn";
        btn.type = "button";
        btn.textContent = "Mail prüfen";
        btn.style.padding = "2px 7px";
        btn.addEventListener("click", () => synapsFillMailRack());
        h4.appendChild(btn);
      }
    }
    try{
      const mr = await fetch("/api/mail_releases?_=" + Date.now()).then(x => x.json());
      const rows = Array.isArray(mr.packages) ? mr.packages : (Array.isArray(mr.files) ? mr.files : (Array.isArray(mr.releases) ? mr.releases : []));
      if(rows.length){
        const dirInfo = mr.dir ? '<div class="synaps-mail-meta" style="margin-bottom:6px;">' + mr.dir + ' · ' + rows.length + ' Dateien</div>' : '';
        mBody.innerHTML = dirInfo + rows.map(it => {
          const nm = it.name || it;
          const sz = synapsFormatBytes(it.size_bytes ?? it.size);
          const ts = synapsFormatTs(it.mtime);
          const meta = [sz, ts].filter(Boolean).join(" · ");
          return '<div class="synaps-mail-row"><span>' + nm + '</span><span class="synaps-mail-meta">' + meta + '</span><span class="synaps-rack-badge ok">mail</span></div>';
        }).join("");
      } else {
        mBody.innerHTML = '<div style="font-size:11px;color:#64748b;">Keine Mail-Releases gefunden.</div>';
      }
    }catch(e){
      mBody.innerHTML = '<div style="font-size:11px;color:#f87171;">Mail-Check Fehler: ' + e.message + '</div>';
    }
  }

  // disabled legacy split
  // disabled legacy split
  setTimeout(synapsFillMailRack, 350);
  setTimeout(synapsFillMailRack, 1800);

        function synapsResolveModPath(entry, isFx){
        const rawPath = String((entry && entry.path) || "").trim();
        const rawName = String((entry && (entry.module || entry.name || entry.id)) || "").trim();
        const pool = isFx
          ? ((Array.isArray(window.FX_MODULES) && window.FX_MODULES.length) ? window.FX_MODULES : (typeof MODULES !== "undefined" ? MODULES : []))
          : ((typeof MODULES !== "undefined" && Array.isArray(MODULES) && MODULES.length) ? MODULES : []);
        if(rawPath){
          const exact = pool.find(m => m.path === rawPath);
          if(exact) return exact.path;
        }
        const norm = rawName.replace(/\([^)]+\)/g, "").trim().toLowerCase();
        const soMatch = (rawPath || rawName).match(/([a-z0-9_]+\.so)/i);
        const soName = soMatch ? soMatch[1].toLowerCase() : "";
        if(norm){
          const hit = pool.find(m =>
            String(m.id || "").toLowerCase() === norm ||
            String(m.name || "").toLowerCase() === norm ||
            String(m.name || "").toLowerCase().startsWith(norm + " ")
          );
          if(hit) return hit.path;
        }
        if(soName){
          const hitSo = pool.find(m => String(m.file || m.path || "").toLowerCase().endsWith("/" + soName) || String(m.file || "").toLowerCase() === soName);
          if(hitSo) return hitSo.path;
        }
        return rawPath;
      }

      function synapsNormalizeFxList(list){
        if(!Array.isArray(list)) return [];
        return list.map(fx => {
          const item = Object.assign({}, fx);
          const resolved = synapsResolveModPath(item, true);
          if(resolved) item.path = resolved;
          item.param_overrides = Object.assign({}, item.param_overrides || {});
          return item;
        });
      }

      function synapsSyncJobObjToForm(raw){
    if(!raw || typeof raw !== "object") return;
    const cfg = (raw.config && typeof raw.config === "object") ? raw.config : raw;
    const setVal = (id, v) => {
      const el = document.getElementById(id);
      if(el && v !== undefined && v !== null) {
        el.value = String(v);
        el.dispatchEvent(new Event("change", { bubbles: true }));
      }
    };
    setVal("p_id", cfg.render_id ?? cfg.id ?? raw.id ?? "");
    setVal("p_title", cfg.title ?? raw.title ?? "");
    setVal("p_seed", cfg.seed ?? raw.seed ?? "");
    setVal("p_sr", cfg.sample_rate ?? 48000);
    setVal("p_dur", cfg.duration_sec ?? cfg.duration_s ?? 3600);
    setVal("dur", cfg.duration_sec ?? cfg.duration_s ?? 3600);
    setVal("p_base_hz", cfg.base_hz ?? "");
    setVal("p_drift_hz", cfg.drift_hz ?? "");
    setVal("p_drift_period", cfg.drift_period_sec ?? cfg.drift_period_s ?? "");
    setVal("p_bin_gain", cfg.binaural_gain_db ?? cfg.bin_gain_db ?? "");
    setVal("p_lufs", cfg.target_lufs ?? "");

    const m = (cfg.binaural_morph && typeof cfg.binaural_morph === "object") ? cfg.binaural_morph : {};
    const bmEn = document.getElementById("bm_en");
    if(bmEn && m.active !== undefined){
      bmEn.checked = Boolean(m.active);
      bmEn.dispatchEvent(new Event("change", { bubbles: true }));
    }
    setVal("bm_depth", m.depth ?? "");
    setVal("bm_blend", m.ramp_blend ?? "");
    setVal("bm_smooth", m.smooth_s ?? "");
    setVal("bm_bmin", m.beat_min_hz ?? "");
    setVal("bm_bmax", m.beat_max_hz ?? "");
    setVal("bm_cmin", m.base_min_hz ?? "");
    setVal("bm_cmax", m.base_max_hz ?? "");
    setVal("bm_dmax", m.drift_max_hz ?? "");
    setVal("bm_seed", m.seed_offset ?? "");

    if(typeof CURRENT === "object" && CURRENT){
      Object.assign(CURRENT, cfg);
      if(Array.isArray(cfg.beat_ramp)) CURRENT.beat_ramp = cfg.beat_ramp;
      if(Array.isArray(cfg.master_fx)) CURRENT.master_fx = synapsNormalizeFxList(JSON.parse(JSON.stringify(cfg.master_fx)));
      else if(Array.isArray(cfg.master_fx_chain)) CURRENT.master_fx = cfg.master_fx_chain;
      if(cfg.atmosphere && typeof cfg.atmosphere === "object"){
          const atmoCopy = JSON.parse(JSON.stringify(cfg.atmosphere));
          if(Array.isArray(atmoCopy.sources)){
            atmoCopy.sources = atmoCopy.sources.map((s, i) => {
              const item = Object.assign({}, s);
              const resolved = synapsResolveModPath(item, false);
              if(resolved){
                item.path = resolved;
                const pool = (typeof MODULES !== "undefined" && Array.isArray(MODULES)) ? MODULES : [];
                const hit = pool.find(m => m.path === resolved);
                if(hit){ item.name = hit.name || hit.id || item.name; item.module = hit.name || hit.id || item.module; }
              }
              item.fx_chain = synapsNormalizeFxList(item.fx_chain || []);
              item.param_overrides = Object.assign({}, item.param_overrides || {});
              if(item.morph_seed_offset === undefined) item.morph_seed_offset = i;
              return item;
            });
          }
          CURRENT.atmosphere = atmoCopy;
        } else if(Array.isArray(cfg.modules)){
        CURRENT.atmosphere = CURRENT.atmosphere || {};
        CURRENT.atmosphere.sources = cfg.modules.map((mod, i) => ({
          path: mod.path || (String(mod.module || "").match(/\(([^)]+\.so)\)/)?.[1] ? "/opt/synapsDSP/build/" + String(mod.module).match(/\(([^)]+\.so)\)/)[1] : ""),
          name: mod.module || mod.name || "",
          gain_db: (typeof mod.gain_db === "number" && mod.gain_db > 0 && String(mod.module || "").includes("biorhythm")) ? -mod.gain_db : (mod.gain_db ?? -12),
          pan: mod.pan ?? 0,
          mod_depth: mod.mod_depth ?? 0.35,
          mod_rate_hz: mod.mod_rate ?? mod.mod_rate_hz ?? 0.035,
          morph_smooth_sec: mod.smooth_s ?? mod.morph_smooth_sec ?? 45,
          morph_seed_offset: mod.seed_offset ?? mod.morph_seed_offset ?? i,
          smart_morph: mod.smart_morph ?? true,
          fx_chain: mod.fx_chain || [],
          param_overrides: mod.param_overrides || {},
        }));
      }
    }
    if(typeof renderAll === "function"){
      try{ renderAll(); }catch(e){ console.error("renderAll failed:", e); }
    }
  }

  document.addEventListener("click", async (ev) => {
    const btn = ev.target && ev.target.closest && ev.target.closest("#job_mgr_load");
    if(!btn) return;
    const sel = document.getElementById("job_mgr_sel");
    const ed  = document.getElementById("job_mgr_editor");
    const st  = document.getElementById("job_mgr_status");
    const name = sel && sel.value;
    if(!name) return;
    setTimeout(async () => {
      try{
        let obj = null;
        if(ed && ed.value && ed.value.trim().startsWith("{")){
          obj = JSON.parse(ed.value);
        } else {
          const r = await fetch("/api/job?name=" + encodeURIComponent(name));
          if(r.ok) obj = await r.json();
        }
        if(obj){
          synapsSyncJobObjToForm(obj);
          if(st) st.textContent = "loaded+synced";
        }
      }catch(e){
        console.error("job_mgr_load sync failed:", e);
      }
    }, 120);
  }, true);


  function synapsRehomeControls(){
    const ioBar = document.getElementById("synaps_job_io_bar");
    const rpBar = document.getElementById("synaps_render_profile_bar");
    const rgBar = document.getElementById("synaps_render_gen_bar");
    if(!ioBar || !rpBar || !rgBar) return;

    // Job-Datei-Zeile (Select + Laden + Name + Speichern) nach oben in Profil ziehen
    for(const el of Array.from(document.querySelectorAll("div,p,form,section"))){
      if(el.closest("#synaps_rt_rack,#synaps_dock,#synaps_files_split_grid")) continue;
      if(ioBar.contains(el)) continue;
      const t = (el.textContent || "");
      const hasSel = !!el.querySelector("select");
      const hasInp = !!el.querySelector('input[type="text"],input:not([type])');
      if(hasSel && hasInp && /laden/i.test(t) && /speichern/i.test(t) && el.offsetHeight < 140){
        ioBar.appendChild(el);
        break;
      }
    }

    // Falls ioBar leer bleibt, einzelne Job-File-Controls einsammeln
    if(!ioBar.querySelector("select,input,button")){
      const sel = Array.from(document.querySelectorAll("select")).find(s => /job/i.test(s.id || s.name || s.outerHTML));
      const btns = Array.from(document.querySelectorAll("button")).filter(b => /^(job\s*laden|job\s*speichern)$/i.test((b.textContent || "").trim()));
      const inp = Array.from(document.querySelectorAll("input")).find(i => /\.job\.json|job_name|jobfile/i.test((i.value || "") + (i.id || "")));
      [sel, ...btns, inp].filter(Boolean).forEach(n => ioBar.appendChild(n));
    }
  }
  // disabled legacy rehome
  // disabled legacy rehome



  function synapsBuildCleanRacks(){
    const rtRack = document.getElementById("synaps_rt_rack");
    const dock = document.getElementById("synaps_dock");
    if(!rtRack || !rtRack.parentNode) return;

    // Alte Split-Container leeren/neu aufbauen
    let jobRack = document.getElementById("synaps_job_mgr_rack");
    if(!jobRack){
      jobRack = document.createElement("div");
      jobRack.id = "synaps_job_mgr_rack";
      jobRack.className = "synaps-rack-card";
      jobRack.style.margin = "0 0 8px 0";
      jobRack.innerHTML =
        '<h4><span>Job-Dateien · Laden, Speichern &amp; Umbenennen</span><span id="job_mgr_status" class="synaps-rack-badge">ready</span></h4>' +
        '<div class="synaps-subbar">' +
          '<select id="job_mgr_sel" style="min-width:240px;"></select>' +
          '<button type="button" id="job_mgr_load">Laden</button>' +
          '<input type="text" id="job_mgr_name" placeholder="neuer_name.job.json" style="min-width:220px;">' +
          '<button type="button" id="job_mgr_save">Speichern</button>' +
          '<button type="button" id="job_mgr_rename">Umbenennen</button>' +
        '</div>' +
        '<textarea id="job_mgr_editor" rows="5" style="width:100%;font-family:monospace;font-size:11px;" placeholder="{ ... }"></textarea>';
      rtRack.insertAdjacentElement("afterend", jobRack);
    }

    let renderRack = document.getElementById("synaps_render_rack");
    if(!renderRack && dock && dock.parentNode){
      renderRack = document.createElement("div");
      renderRack.id = "synaps_render_rack";
      renderRack.className = "synaps-rack-card";
      renderRack.style.margin = "0 0 8px 0";
      renderRack.innerHTML = '<h4><span>Rendering &amp; Publish</span></h4><div id="synaps_render_body" class="synaps-subbar"></div>';
      dock.parentNode.insertBefore(renderRack, dock);
    }

    // Alle Render/Sync/Generieren-Buttons in den Render-Block holen
    const rBody = document.getElementById("synaps_render_body");
    if(rBody){
      const targets = Array.from(document.querySelectorAll("button,select,input")).filter(el => {
        if(el.closest("#synaps_job_mgr_rack,#synaps_rt_rack,#synaps_dock")) return false;
        const t = (el.textContent || "").trim();
        return /^(test\/render flac|render \+ 60s mp3.*|job rendern|job generieren & laden|sync\s*->\s*db & dl)$/i.test(t);
      });
      targets.forEach(el => {
        const host = el.closest(".row,.bar,.actions,div") || el;
        if(host && host.childElementCount <= 8 && !host.id.startsWith("synaps_") && host.offsetHeight < 90){
          rBody.appendChild(host);
        } else {
          rBody.appendChild(el);
        }
      });
    }

    // Verwaiste leere Legacy-Split-Racks ausblenden
    ["synaps_profile_rack"].forEach(id => {
      const el = document.getElementById(id);
      if(el) el.style.display = "none";
    });
  }

  async function jobMgrRefresh(selectName){
    const sel = document.getElementById("job_mgr_sel");
    if(!sel) return;
    const d = await fetch("/api/job_file?_=" + Date.now()).then(r => r.json()).catch(()=>({files:[]}));
    const files = d.files || [];
    sel.innerHTML = files.map(f => '<option value="' + f + '">' + f + '</option>').join("");
    if(selectName && files.includes(selectName)) sel.value = selectName;
    if(sel.value && !document.getElementById("job_mgr_name").value){
      document.getElementById("job_mgr_name").value = sel.value;
    }
  }

  function bindJobMgr(){
    const sel = document.getElementById("job_mgr_sel");
    const nameInp = document.getElementById("job_mgr_name");
    const ed = document.getElementById("job_mgr_editor");
    const st = document.getElementById("job_mgr_status");
    if(!sel || sel.dataset.bound) return;
    sel.dataset.bound = "1";

    sel.addEventListener("change", () => { if(nameInp) nameInp.value = sel.value; });

    document.getElementById("job_mgr_load").addEventListener("click", async () => {
      if(!sel.value) return;
      const resp = await fetch("/api/job_file?name=" + encodeURIComponent(sel.value));
      const d = await resp.json().catch(() => ({ok:false, error:"HTTP " + resp.status}));
      if(resp.ok && d.ok && ed){
        ed.value = d.content || "";
        if(nameInp) nameInp.value = d.name || sel.value;
        st.textContent = "loaded";
        st.className = "synaps-rack-badge ok";
        try{
          if(d.content && d.content.trim().startsWith("{") && typeof synapsSyncJobObjToForm === "function"){
            synapsSyncJobObjToForm(JSON.parse(d.content));
            st.textContent = "loaded+synced";
          }
        }catch(e){
          console.error("job_mgr_load sync failed:", e);
        }
      } else {
        st.textContent = d.error || ("err " + resp.status);
        st.className = "synaps-rack-badge warn";
      }
    });

    document.getElementById("job_mgr_save").addEventListener("click", async () => {
      const target = (nameInp && nameInp.value.trim()) || sel.value;
      if(!target || !ed) return;
      const rawText = ed.value || "";
      if(rawText.trim().length < 2 || rawText.trim() === "{ ... }"){
        st.textContent = "empty"; st.className = "synaps-rack-badge warn"; return;
      }
      const resp = await fetch("/api/job_file", {
        method:"POST", headers:{"Content-Type":"application/json"},
        body: (() => {
        let outTxt = rawText;
        try{
          const parsed = JSON.parse(rawText);
          if(parsed && typeof parsed === "object"){
            synapsSyncPathsToNames(parsed);
            outTxt = JSON.stringify(parsed, null, 2);
            ed.value = outTxt;
          }
        }catch(_){}
        return JSON.stringify({action:"save", name:target, content:outTxt});
      })()
      });
      const d = await resp.json().catch(() => ({ok:false, error:"HTTP " + resp.status}));
      const ok = !!(resp.ok && d.ok);
      st.textContent = ok ? "saved" : (d.error || ("err " + resp.status));
      st.className = "synaps-rack-badge " + (ok ? "ok" : "warn");
      if(ok) jobMgrRefresh(d.saved || target);
    });

    document.getElementById("job_mgr_rename").addEventListener("click", async () => {
      const oldName = sel.value;
      const newName = nameInp && nameInp.value.trim();
      if(!oldName || !newName || oldName === newName) return;
      const d = await fetch("/api/job_file", {
        method:"POST", headers:{"Content-Type":"application/json"},
        body: JSON.stringify({action:"rename", name:oldName, new_name:newName})
      }).then(r => r.json());
      st.textContent = d.ok ? "renamed" : "err";
      st.className = "synaps-rack-badge " + (d.ok ? "ok" : "warn");
      jobMgrRefresh(d.renamed || newName);
    });
  }

  setTimeout(() => { synapsBuildCleanRacks(); bindJobMgr(); jobMgrRefresh(); synapsFillMailRack(); }, 300);
  function synapsSyncEditorFromForm(){
    const ed = document.getElementById("job_mgr_editor");
    const st = document.getElementById("job_mgr_status");
    if(!ed) return;
    if(ed.value.trim() && ed.value.trim() !== "{ ... }") return;
    const findVal = (re) => {
      const inp = Array.from(document.querySelectorAll("input,select")).find(el => re.test(el.id || el.name || el.placeholder || ""));
      return inp ? inp.value : "";
    };
    const obj = {
      id: findVal(/render.?id/i) || "synapsBINAURAL_06",
      title: findVal(/title|titel/i) || "synapsBINAURAL_06",
      seed: Number(findVal(/seed/i) || 42),
      sample_rate: Number(findVal(/sample/i) || 48000),
      duration_sec: Number(findVal(/duration/i) || 3600)
    };
    ed.value = JSON.stringify(obj, null, 2);
    if(st){ st.textContent = "draft"; st.className = "synaps-rack-badge"; }
  }
  document.addEventListener("click", (ev) => {
    const b = ev.target.closest("button");
    if(!b) return;
    if(/job generieren/i.test(b.textContent || "")){
      setTimeout(synapsSyncEditorFromForm, 350);
    }
  });

  setTimeout(() => { synapsBuildCleanRacks(); bindJobMgr(); synapsFillMailRack(); }, 1500);


  function synapsDedupAndGenRack(){
    const jobRack = document.getElementById("synaps_job_mgr_rack");
    const dock = document.getElementById("synaps_dock");
    if(!jobRack || !jobRack.parentNode) return;

    // 1. Eigenen Block "Job generieren" direkt unter Job-Dateien setzen
    let genRack = document.getElementById("synaps_gen_rack");
    if(!genRack){
      genRack = document.createElement("div");
      genRack.id = "synaps_gen_rack";
      genRack.className = "synaps-rack-card";
      genRack.style.margin = "0 0 8px 0";
      genRack.innerHTML =
        '<h4><span>Job generieren</span><span class="synaps-rack-badge">generator</span></h4>' +
        '<div id="synaps_gen_body" class="synaps-subbar"></div>';
      jobRack.insertAdjacentElement("afterend", genRack);
    }
    const gBody = document.getElementById("synaps_gen_body");
    const rBody = document.getElementById("synaps_render_body");

    // 2. Generator-Controls (Mood, Seed, Job generieren & laden) gezielt umziehen
    const genBtn = Array.from(document.querySelectorAll("button")).find(
      b => !b.closest("#synaps_gen_rack") && /job\s*generieren/i.test((b.textContent || "").trim())
    );
    if(genBtn && gBody){
      const wrap = genBtn.closest("div,form");
      if(wrap && !wrap.id.startsWith("synaps_") && wrap.querySelectorAll("button").length <= 2 && wrap.offsetHeight < 90){
        gBody.appendChild(wrap);
      } else {
        const prevSel = genBtn.previousElementSibling;
        const prevSeed = prevSel && prevSel.previousElementSibling;
        [prevSeed, prevSel, genBtn].filter(Boolean).forEach(el => {
          if(el && !el.id?.startsWith("synaps_")) gBody.appendChild(el);
        });
      }
    }

    // 3. Verwaiste/doppelte Legacy-Karten ausblenden, deren Controls schon umgezogen sind
    for(const el of Array.from(document.querySelectorAll("body.rack-ui .card, body.rack-ui .panel, body.rack-ui .box, body.rack-ui section"))){
      if(el.id && el.id.startsWith("synaps_")) continue;
      const h = (el.querySelector("h2,h3,h4")?.textContent || "").trim();
      if(/profil\s*&\s*render/i.test(h)){
        const hasVisibleOwn = Array.from(el.querySelectorAll("button,select,input")).some(
          c => c.offsetParent !== null && !c.closest("#synaps_job_mgr_rack,#synaps_gen_rack,#synaps_render_rack")
        );
        if(!hasVisibleOwn) el.style.display = "none";
      }
    }

    // 4. Render-Block vor das Dock / Files-Grid schieben
    const renderRack = document.getElementById("synaps_render_rack");
    const filesGrid = document.getElementById("synaps_files_split_grid");
    const anchor = filesGrid || dock;
    if(renderRack && anchor && anchor.parentNode && renderRack.nextElementSibling !== anchor){
      anchor.parentNode.insertBefore(renderRack, anchor);
    }
    if(rBody && !rBody.children.length){
      const rBtns = Array.from(document.querySelectorAll("button")).filter(b => {
        if(b.closest("#synaps_job_mgr_rack,#synaps_gen_rack,#synaps_dock")) return false;
        return /^(test\/render flac|render \+ 60s mp3.*|job rendern|sync\s*->\s*db & dl)$/i.test((b.textContent || "").trim());
      });
      rBtns.forEach(b => rBody.appendChild(b));
    }
  }
  setTimeout(synapsDedupAndGenRack, 500);
  setTimeout(synapsDedupAndGenRack, 1700);


  function synapsFinalizeRackOrder(){
    const genRack = document.getElementById("synaps_gen_rack");
    const renderRack = document.getElementById("synaps_render_rack");
    if(!genRack || !genRack.parentNode) return;

    // 1. RENDERING & PUBLISH direkt unter JOB GENERIEREN hochziehen
    if(renderRack && genRack.nextElementSibling !== renderRack){
      genRack.insertAdjacentElement("afterend", renderRack);
    }

    // 2. Alte/doppelte PROFIL & RENDER-Karten (mit Job-File / Sync -> DB & DL) ausblenden,
    //    nachdem ihre Controls oben/in renderRack gesammelt wurden
    const rBody = document.getElementById("synaps_render_body");
    for(const card of Array.from(document.querySelectorAll("body.rack-ui .card, body.rack-ui .panel, body.rack-ui .box, body.rack-ui section"))){
      if(card.id && card.id.startsWith("synaps_")) continue;
      const heading = (card.querySelector("h1,h2,h3,h4")?.textContent || "").trim();
      if(/profil\s*&\s*render/i.test(heading)){
        // Sync -> DB & DL-Zeile bei Bedarf in renderRack übernehmen, dann Karte verbergen
        if(rBody){
          const syncBtn = Array.from(card.querySelectorAll("button")).find(b => /sync\s*->\s*db/i.test(b.textContent || ""));
          if(syncBtn && !rBody.contains(syncBtn)){
            const row = syncBtn.closest("div") || syncBtn;
            if(row && row.offsetHeight < 90 && !row.id?.startsWith("synaps_")) rBody.appendChild(row);
          }
        }
        card.style.display = "none";
      }
    }

    // 3. Sichtbare Duplikat-Buttons (gleicher getrimmter Text außerhalb der Racks) ausblenden
    const seen = new Set();
    const keepZones = "#synaps_job_mgr_rack, #synaps_gen_rack, #synaps_render_rack, #synaps_rt_rack, #synaps_dock";
    for(const btn of Array.from(document.querySelectorAll("button"))){
      const txt = (btn.textContent || "").trim().toLowerCase();
      if(!txt) continue;
      const inRack = !!btn.closest(keepZones);
      if(inRack){
        if(seen.has("rack:" + txt)){
          btn.style.display = "none";
        } else {
          seen.add("rack:" + txt);
        }
      }
    }
    for(const btn of Array.from(document.querySelectorAll("button"))){
      const txt = (btn.textContent || "").trim().toLowerCase();
      if(!txt || btn.closest(keepZones)) continue;
      if(seen.has("rack:" + txt) && /^(job laden|job speichern|job rendern|job generieren & laden|test\/render flac|render \+ 60s mp3.*|sync\s*->\s*db & dl)$/i.test(txt)){
        btn.style.display = "none";
      }
    }
  }
  setTimeout(synapsFinalizeRackOrder, 600);
  setTimeout(synapsFinalizeRackOrder, 1900);


  function synapsApply5050AndFiles(){
    const rtRack = document.getElementById("synaps_rt_rack");
    const jobRack = document.getElementById("synaps_job_mgr_rack");
    const genRack = document.getElementById("synaps_gen_rack");
    const renderRack = document.getElementById("synaps_render_rack");
    const dock = document.getElementById("synaps_dock");
    if(!rtRack || !rtRack.parentNode) return;

    // 1. Reihe A: Echtzeit-Parameter (50%) + Job-Dateien (50%)
    let rowA = document.getElementById("synaps_pair_row_a");
    if(!rowA){
      rowA = document.createElement("div");
      rowA.id = "synaps_pair_row_a";
      rowA.className = "synaps-pair-grid";
      rtRack.insertAdjacentElement("beforebegin", rowA);
    }
    if(jobRack && rowA.children.length < 2){
      rowA.appendChild(rtRack);
      rowA.appendChild(jobRack);
    }

    // 2. Reihe B: Job generieren (50%) + Rendering & Publish (50%)
    let rowB = document.getElementById("synaps_pair_row_b");
    if(!rowB){
      rowB = document.createElement("div");
      rowB.id = "synaps_pair_row_b";
      rowB.className = "synaps-pair-grid";
      rowA.insertAdjacentElement("afterend", rowB);
    }
    if(genRack && renderRack && rowB.children.length < 2){
      rowB.appendChild(genRack);
      rowB.appendChild(renderRack);
    }

    // 3. Files-Grid vor das Dock setzen und Lokal / Mail sauber trennen
    let filesGrid = document.getElementById("synaps_files_split_grid");
    if(!filesGrid && dock && dock.parentNode){
      filesGrid = document.createElement("div");
      filesGrid.id = "synaps_files_split_grid";
      filesGrid.innerHTML =
        '<div id="synaps_files_local_rack" class="synaps-rack-card"><h4><span>Files · Lokal (./waves)</span></h4><div id="synaps_files_local_body"></div></div>' +
        '<div id="synaps_files_mail_rack" class="synaps-rack-card"><h4><span>Files · Mail (/srv/synapslabs/releases)</span></h4><div id="synaps_files_mail_body"></div></div>';
      dock.parentNode.insertBefore(filesGrid, dock);
    }

    const lBody = document.getElementById("synaps_files_local_body");
    if(lBody && !lBody.children.length){
      const outCard = Array.from(document.querySelectorAll("body.rack-ui .card, body.rack-ui .panel, body.rack-ui .box, body.rack-ui section"))
        .find(el => !el.id?.startsWith("synaps_") && /outputs/i.test((el.querySelector("h1,h2,h3,h4")?.textContent || "")));
      if(outCard){
        Array.from(outCard.children).filter(c => !/^H[1-6]$/.test(c.tagName)).forEach(c => lBody.appendChild(c));
        outCard.style.display = "none";
      }
    }

    if(typeof synapsFillMailRack === "function") synapsFillMailRack();
  }
  setTimeout(synapsApply5050AndFiles, 700);
  setTimeout(synapsApply5050AndFiles, 2100);


  function synapsRestoreRenderJobAction(){
    const rBody = document.getElementById("synaps_render_body");
    const jobSel = document.getElementById("job_mgr_sel");
    if(!rBody) return;

    // Versteckte "Job rendern"-Buttons wieder sichtbar machen oder in Render-Leiste holen
    for(const btn of Array.from(document.querySelectorAll("button"))){
      const txt = (btn.textContent || "").trim().toLowerCase();
      if(txt === "job rendern"){
        btn.style.display = "";
        if(!rBody.contains(btn)) rBody.appendChild(btn);
      }
    }

    // Redundanten Wrapper entfernen, falls vorhanden
    document.getElementById("job_mgr_render_btn")?.remove();

    // Bestehenden "Job rendern"-Button an job_mgr_sel koppeln (ohne doppelte Listener)
    const renderBtn = Array.from(document.querySelectorAll("button")).find(
      b => /job\s*rendern/i.test((b.textContent || "").trim())
    );
    if(renderBtn && !renderBtn.dataset.jobMgrBound){
      renderBtn.dataset.jobMgrBound = "1";
      renderBtn.addEventListener("click", () => {
        const sel = document.getElementById("job_mgr_sel");
        const name = sel && sel.value ? sel.value : "";
        if(!name) return;
        const legacySel = Array.from(document.querySelectorAll("select")).find(
          s => s !== sel && /job/i.test(s.id || s.name || "")
        );
        if(legacySel && Array.from(legacySel.options).some(o => o.value === name)){
          legacySel.value = name;
          legacySel.dispatchEvent(new Event("change", { bubbles: true }));
        }
        const pre = document.getElementById("synaps_dock_pre");
        if(pre){
          pre.textContent += "[render-job] Target aus job_mgr_sel: " + name + "\n";
          pre.scrollTop = pre.scrollHeight;
        }
      }, true);
    }

    // Alte Platzhalter-Meldung im Mail-Rack entfernen, sobald echte Daten da sind
    const mBody = document.getElementById("synaps_files_mail_body");
    if(mBody && mBody.textContent.includes("Mail-Releases über")){
      mBody.innerHTML = '<div style="font-size:11px;color:#94a3b8;">Lade Mail-Releases…</div>';
    }
  }

  async function synapsRenderMailDirect(){
    const mBody = document.getElementById("synaps_files_mail_body");
    const mRack = document.getElementById("synaps_files_mail_rack");
    if(!mBody) return;
    if(mRack && !document.getElementById("synaps_mail_refresh_btn")){
      const h4 = mRack.querySelector("h4");
      if(h4){
        const btn = document.createElement("button");
        btn.id = "synaps_mail_refresh_btn";
        btn.type = "button";
        btn.textContent = "Mail prüfen";
        btn.addEventListener("click", () => synapsRenderMailDirect());
        h4.appendChild(btn);
      }
    }
    try{
      const r = await fetch("/api/mail_releases?_=" + Date.now());
      const mr = await r.json();
      const rows = Array.isArray(mr.packages) ? mr.packages : (Array.isArray(mr.files) ? mr.files : []);
      if(!rows.length){
        mBody.innerHTML = '<div style="font-size:11px;color:#f87171;">Keine Pakete in /srv/synapslabs/releases gefunden.</div>';
        return;
      }
      const dirTxt = mr.dir || "/srv/synapslabs/releases";
      mBody.innerHTML =
        '<div class="synaps-mail-meta" style="margin-bottom:6px;">' + dirTxt + ' · ' + rows.length + ' Dateien</div>' +
        rows.map(it => {
          const nm = it.name || String(it);
          const sz = typeof synapsFormatBytes === "function" ? synapsFormatBytes(it.size_bytes ?? it.size) : "";
          const ts = typeof synapsFormatTs === "function" ? synapsFormatTs(it.mtime) : "";
          const meta = [sz, ts].filter(Boolean).join(" · ");
          return '<div class="synaps-mail-row"><span class="synaps-mail-name">' + nm + '</span><span class="synaps-mail-meta">' + meta + '</span><span class="synaps-rack-badge ok">mail</span></div>';
        }).join("");
    }catch(e){
      mBody.innerHTML = '<div style="font-size:11px;color:#f87171;">Mail-Abruf fehlgeschlagen: ' + e.message + '</div>';
    }
  }

  setTimeout(() => { synapsRestoreRenderJobAction(); synapsRenderMailDirect(); }, 500);
  setTimeout(() => { synapsRestoreRenderJobAction(); synapsRenderMailDirect(); }, 1800);


  async function synapsRefreshRenderJobSelect(preferName){
    const rBody = document.getElementById("synaps_render_body");
    if(!rBody) return;
    let rSel = document.getElementById("render_job_sel");
    if(!rSel){
      rSel = document.createElement("select");
      rSel.id = "render_job_sel";
      rSel.title = "Render-Jobs aus jobs/*.json";
      rSel.style.minWidth = "220px";
      rBody.insertBefore(rSel, rBody.firstChild);
    }
    let btnCur = document.getElementById("render_current_job_btn");
    if(!btnCur){
      btnCur = document.createElement("button");
      btnCur.id = "render_current_job_btn";
      btnCur.type = "button";
      btnCur.textContent = "Rendern";
      rSel.insertAdjacentElement("afterend", btnCur);
      btnCur.addEventListener("click", () => {
        const nameInp = document.getElementById("job_mgr_name");
        const mgrSel = document.getElementById("job_mgr_sel");
        const target = (nameInp && nameInp.value.trim()) || (rSel && rSel.value) || (mgrSel && mgrSel.value) || "";
        if(!target) return;
        const legacySel = Array.from(document.querySelectorAll("select")).find(
          s => s !== rSel && s !== mgrSel && /job/i.test(s.id || s.name || "")
        );
        if(legacySel && Array.from(legacySel.options).some(o => o.value === target)){
          legacySel.value = target;
          legacySel.dispatchEvent(new Event("change", { bubbles: true }));
        }
        const origRender = Array.from(document.querySelectorAll("button")).find(
          b => b !== btnCur && /^job\s*rendern$/i.test((b.textContent || "").trim())
        );
        const pre = document.getElementById("synaps_dock_pre");
        if(pre){
          pre.textContent += "[render-current] Starte Job: " + target + "\n";
          pre.scrollTop = pre.scrollHeight;
        }
        if(origRender){
          origRender.dataset.jobMgrTarget = target;
          origRender.click();
        }
      });
    }

    try{
      const d = await fetch("/api/job_file?_=" + Date.now()).then(r => r.json());
      const files = Array.isArray(d.files) ? d.files : [];
      const curName = preferName || (document.getElementById("job_mgr_name")?.value || "").trim() || rSel.value;
      rSel.innerHTML = '<option value="">-- Render-Job (' + files.length + ') --</option>' +
        files.map(f => '<option value="' + f + '">' + f + '</option>').join("");
      if(curName && files.includes(curName)) rSel.value = curName;
    }catch(_){}
  }

  function synapsWireJobSyncHooks(){
    const saveBtn = document.getElementById("job_mgr_save");
    const renBtn  = document.getElementById("job_mgr_rename");
    const rSel    = document.getElementById("render_job_sel");
    if(saveBtn && !saveBtn.dataset.rjHook){
      saveBtn.dataset.rjHook = "1";
      saveBtn.addEventListener("click", () => {
        const nm = (document.getElementById("job_mgr_name")?.value || "").trim();
        setTimeout(() => synapsRefreshRenderJobSelect(nm), 400);
      });
    }
    if(renBtn && !renBtn.dataset.rjHook){
      renBtn.dataset.rjHook = "1";
      renBtn.addEventListener("click", () => {
        const nm = (document.getElementById("job_mgr_name")?.value || "").trim();
        setTimeout(() => synapsRefreshRenderJobSelect(nm), 400);
      });
    }
    if(rSel && !rSel.dataset.rjHook){
      rSel.dataset.rjHook = "1";
      rSel.addEventListener("change", () => {
        if(!rSel.value) return;
        const mgrSel = document.getElementById("job_mgr_sel");
        const nameInp = document.getElementById("job_mgr_name");
        if(mgrSel && Array.from(mgrSel.options).some(o => o.value === rSel.value)){
          mgrSel.value = rSel.value;
        }
        if(nameInp) nameInp.value = rSel.value;
      });
    }
    const genBtn = Array.from(document.querySelectorAll("button")).find(
      b => /job\s*generieren/i.test((b.textContent || "").trim())
    );
    if(genBtn && !genBtn.dataset.rjHook){
      genBtn.dataset.rjHook = "1";
      genBtn.addEventListener("click", () => {
        setTimeout(() => { jobMgrRefresh(); synapsRefreshRenderJobSelect(); }, 1200);
      });
    }
  }

  setTimeout(() => { synapsRefreshRenderJobSelect(); synapsWireJobSyncHooks(); }, 750);
  setTimeout(() => { synapsRefreshRenderJobSelect(); synapsWireJobSyncHooks(); }, 2200);


  async function synapsSetupShopSyncAndMail(){
    // NFS-Export-Button entfernen/verbergen
    for(const b of Array.from(document.querySelectorAll("button"))){
      if(/nfs\s*sync/i.test((b.textContent || "").trim())){
        b.style.display = "none";
      }
    }

    const rBody = document.getElementById("synaps_render_body");
    if(rBody && !document.getElementById("synaps_shop_sync_bar")){
      const bar = document.createElement("div");
      bar.id = "synaps_shop_sync_bar";
      bar.className = "synaps-subbar";
      bar.innerHTML =
        '<span class="synaps-subbar-label">Shop-Sync</span>' +
        '<select id="shop_pkg_sel" style="min-width:210px;"></select>' +
        '<button type="button" id="shop_sync_btn">Auf Shop syncen</button>' +
        '<span id="shop_sync_status" class="synaps-rack-badge">idle</span>';
      rBody.appendChild(bar);

      // Pakete aus ./waves-Output-Liste ziehen
      const sel = document.getElementById("shop_pkg_sel");
      const names = new Set();
      try{
        const pd = await fetch("/api/wave_packages?_=" + Date.now()).then(r => r.json());
        if(Array.isArray(pd.packages)) pd.packages.forEach(n => n && names.add(n));
      }catch(_){}
      document.querySelectorAll("#synaps_files_local_rack *").forEach(el => {
        const t = (el.textContent || "").trim();
        const m = t.match(/\b(synapsBINAURAL_\d+|bnr_dual_fx_\d+|delta_tiefenstrom_\w+)\b/);
        if(m && el.children.length === 0) names.add(m[1]);
      });
      sel.innerHTML = Array.from(names).sort().map(n => '<option value="' + n + '">' + n + '</option>').join("");

      document.getElementById("shop_sync_btn").addEventListener("click", async () => {
        const pkg = sel.value;
        const st = document.getElementById("shop_sync_status");
        const pre = document.getElementById("synaps_dock_pre");
        if(!pkg) return;
        st.textContent = "syncing"; st.className = "synaps-rack-badge";
        if(pre){ pre.textContent += "[shop-sync] Starte " + pkg + "...\n"; pre.scrollTop = pre.scrollHeight; }
        try{
          const resp = await fetch("/api/publish_release", {
            method:"POST", headers:{"Content-Type":"application/json"},
            body: JSON.stringify({package: pkg})
          });
          const raw = await resp.text();
          let r = { ok: false, rc: resp.status, output: raw || "(leere Antwort vom Server)" };
          try { if(raw) r = JSON.parse(raw); } catch(_) {}
          st.textContent = r.ok ? "synced" : ("err:" + (r.rc ?? "?"));
          st.className = "synaps-rack-badge " + (r.ok ? "ok" : "warn");
          if(pre){ pre.textContent += (r.output || JSON.stringify(r)) + "\n"; pre.scrollTop = pre.scrollHeight; }
          if(typeof synapsRenderMailDirect === "function") synapsRenderMailDirect();
        }catch(e){
          st.textContent = "err"; st.className = "synaps-rack-badge warn";
          if(pre){ pre.textContent += "[shop-sync] Fehler: " + e.message + "\n"; }
        }
      });
    }

    // _archive-Toggle im Mail-Rack ergänzen
    const mRack = document.getElementById("synaps_files_mail_rack");
    if(mRack && !document.getElementById("synaps_mail_arch_toggle")){
      const h4 = mRack.querySelector("h4");
      if(h4){
        const lbl = document.createElement("label");
        lbl.style.cssText = "font-size:10px;color:#94a3b8;display:inline-flex;align-items:center;gap:4px;margin-left:auto;margin-right:6px;cursor:pointer;";
        lbl.innerHTML = '<input type="checkbox" id="synaps_mail_arch_toggle"> + _archive';
        h4.insertBefore(lbl, document.getElementById("synaps_mail_refresh_btn") || null);
        lbl.querySelector("input").addEventListener("change", () => {
          if(typeof synapsRenderMailDirect === "function") synapsRenderMailDirect();
        });
      }
    }
  }

  const _origMailRender = typeof synapsRenderMailDirect === "function" ? synapsRenderMailDirect : null;
  if(_origMailRender){
    window.synapsRenderMailDirect = async function(){
      const inc = document.getElementById("synaps_mail_arch_toggle")?.checked ? "1" : "0";
      const mBody = document.getElementById("synaps_files_mail_body");
      if(!mBody) return;
      try{
        const mr = await fetch("/api/mail_releases?include_archive=" + inc + "&_=" + Date.now()).then(x => x.json());
        const rows = Array.isArray(mr.packages) ? mr.packages : (Array.isArray(mr.files) ? mr.files : []);
        const dirTxt = mr.dir || "/srv/synapslabs/releases";
        mBody.innerHTML =
          '<div class="synaps-mail-meta" style="margin-bottom:6px;">' + dirTxt + ' · ' + rows.length + ' Dateien</div>' +
          rows.map(it => {
            const nm = it.name || String(it);
            const sz = typeof synapsFormatBytes === "function" ? synapsFormatBytes(it.size_bytes ?? it.size) : "";
            const ts = typeof synapsFormatTs === "function" ? synapsFormatTs(it.mtime) : "";
            const meta = [sz, ts].filter(Boolean).join(" · ");
            return '<div class="synaps-mail-row"><span class="synaps-mail-name">' + nm + '</span><span class="synaps-mail-meta">' + meta + '</span><span class="synaps-rack-badge ok">mail</span></div>';
          }).join("");
      }catch(e){
        mBody.innerHTML = '<div style="font-size:11px;color:#f87171;">Mail-Abruf fehlgeschlagen: ' + e.message + '</div>';
      }
    };
  }

  setTimeout(() => { synapsSetupShopSyncAndMail(); if(window.synapsRenderMailDirect) window.synapsRenderMailDirect(); }, 800);


  async function synapsSetupShopSyncAndMail(){
    for(const b of Array.from(document.querySelectorAll("button"))){
      if(/nfs\s*sync/i.test((b.textContent || "").trim())) b.style.display = "none";
    }
    const rBody = document.getElementById("synaps_render_body");
    if(rBody && !document.getElementById("synaps_shop_sync_bar")){
      const bar = document.createElement("div");
      bar.id = "synaps_shop_sync_bar";
      bar.className = "synaps-subbar";
      bar.innerHTML =
        '<span class="synaps-subbar-label">Shop-Sync</span>' +
        '<select id="shop_pkg_sel" style="min-width:210px;"></select>' +
        '<button type="button" id="shop_sync_btn">Auf Shop syncen</button>' +
        '<span id="shop_sync_status" class="synaps-rack-badge">idle</span>';
      rBody.appendChild(bar);

      const sel = document.getElementById("shop_pkg_sel");
      const names = new Set(["synapsBINAURAL_02", "synapsBINAURAL_03", "bnr_dual_fx_01", "delta_tiefenstrom_60m"]);
      document.querySelectorAll("#synaps_files_local_rack *").forEach(el => {
        const t = (el.textContent || "").trim();
        const m = t.match(/\b(synapsBINAURAL_\d+|bnr_dual_fx_\d+|delta_tiefenstrom_\w+)\b/);
        if(m && el.children.length === 0) names.add(m[1]);
      });
      sel.innerHTML = Array.from(names).sort().map(n => '<option value="' + n + '">' + n + '</option>').join("");

      document.getElementById("shop_sync_btn").addEventListener("click", async () => {
        const pkg = sel.value;
        const st = document.getElementById("shop_sync_status");
        const pre = document.getElementById("synaps_dock_pre");
        if(!pkg) return;
        st.textContent = "syncing"; st.className = "synaps-rack-badge";
        if(pre){ pre.textContent += "[shop-sync] Starte " + pkg + "...\n"; pre.scrollTop = pre.scrollHeight; }
        try{
          const resp = await fetch("/api/publish_release", {
            method:"POST", headers:{"Content-Type":"application/json"},
            body: JSON.stringify({package: pkg})
          });
          const raw = await resp.text();
          let r = { ok: false, rc: resp.status, output: raw || "(leere Antwort vom Server)" };
          try { if(raw) r = JSON.parse(raw); } catch(_) {}
          st.textContent = r.ok ? "synced" : ("err:" + (r.rc ?? "?"));
          st.className = "synaps-rack-badge " + (r.ok ? "ok" : "warn");
          if(pre){ pre.textContent += (r.output || JSON.stringify(r)) + "\n"; pre.scrollTop = pre.scrollHeight; }
          if(typeof synapsRenderMailDirect === "function") synapsRenderMailDirect();
          if(typeof synapsPollJobStatus === "function") synapsPollJobStatus();
        }catch(e){
          st.textContent = "err"; st.className = "synaps-rack-badge warn";
          if(pre){ pre.textContent += "[shop-sync] Fehler: " + e.message + "\n"; }
        }
      });
    }

    const mRack = document.getElementById("synaps_files_mail_rack");
    if(mRack && !document.getElementById("synaps_mail_arch_toggle")){
      const h4 = mRack.querySelector("h4");
      if(h4){
        const lbl = document.createElement("label");
        lbl.style.cssText = "font-size:10px;color:#94a3b8;display:inline-flex;align-items:center;gap:4px;margin-left:auto;margin-right:6px;cursor:pointer;";
        lbl.innerHTML = '<input type="checkbox" id="synaps_mail_arch_toggle"> + _archive';
        h4.insertBefore(lbl, document.getElementById("synaps_mail_refresh_btn") || null);
        lbl.querySelector("input").addEventListener("change", () => {
          if(typeof synapsRenderMailDirect === "function") synapsRenderMailDirect();
        });
      }
    }
  }

  function synapsEnsureJobStatusBar(){
    const rRack = document.getElementById("synaps_render_rack");
    if(!rRack) return null;
    let bar = document.getElementById("synaps_job_status_bar");
    if(!bar){
      bar = document.createElement("div");
      bar.id = "synaps_job_status_bar";
      bar.innerHTML =
        '<span id="synaps_job_led" class="synaps-led"></span>' +
        '<span id="synaps_job_state" style="font-weight:700;letter-spacing:.04em;">IDLE</span>' +
        '<span id="synaps_job_detail" style="color:#94a3b8;flex:1 1 200px;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">Prüfe aktive Jobs…</span>' +
        '<span id="synaps_job_ts" style="color:#64748b;font-size:10px;"></span>';
      rRack.appendChild(bar);
    }
    return bar;
  }

  let _synapsLastWasRunning = false;
  async function synapsPollJobStatus(){
    const bar = synapsEnsureJobStatusBar();
    if(!bar) return;
    const led = document.getElementById("synaps_job_led");
    const st  = document.getElementById("synaps_job_state");
    const det = document.getElementById("synaps_job_detail");
    const ts  = document.getElementById("synaps_job_ts");
    try{
      const d = await fetch("/api/job_status?_=" + Date.now()).then(r => r.json());
      if(d.running && Array.isArray(d.active) && d.active.length){
        const top = d.active[0];
        led.className = "synaps-led run";
        st.textContent = "AKTIV (" + d.active.length + ")";
        st.style.color = "#38bdf8";
        det.textContent = top.cmd + " · PID " + top.pid + " · läuft seit " + top.etime;
        det.title = top.args || top.cmd;
        _synapsLastWasRunning = true;
      } else {
        led.className = "synaps-led ok";
        st.textContent = "IDLE";
        st.style.color = "#4ade80";
        if(d.last_done && d.last_done.finished_at){
          const tag = d.last_done.ok === false ? "ERR" : "OK";
          det.textContent = "Zuletzt fertig (" + tag + "): " + (d.last_done.name || "-") + " · " + d.last_done.finished_at;
        } else {
          det.textContent = "Kein aktiver Render- oder Publish-Job.";
        }
        if(_synapsLastWasRunning){
          _synapsLastWasRunning = false;
          if(typeof synapsRenderMailDirect === "function") synapsRenderMailDirect();
        }
      }
      if(ts && d.ts) ts.textContent = "Stand " + d.ts;
    }catch(_){
      if(st) st.textContent = "OFFLINE";
    }
  }

  setTimeout(() => { synapsSetupShopSyncAndMail(); synapsPollJobStatus(); }, 800);
  setInterval(synapsPollJobStatus, 3000);


  function synapsFmtSize(v){
    if(v === undefined || v === null || v === "") return "";
    if(typeof synapsFormatBytes === "function"){
      const n = Number(v);
      if(!Number.isNaN(n)) return synapsFormatBytes(n);
    }
    return String(v);
  }
  function synapsFmtTime(v){
    if(v === undefined || v === null || v === "") return "";
    if(typeof synapsFormatTs === "function"){
      const n = Number(v);
      if(!Number.isNaN(n)) return synapsFormatTs(n);
    }
    return String(v);
  }
  async function synapsRenderMailDirect(){
    const mBody = document.getElementById("synaps_files_mail_body");
    const mRack = document.getElementById("synaps_files_mail_rack");
    if(!mBody) return;
    if(mRack && !document.getElementById("synaps_mail_refresh_btn")){
      const h4 = mRack.querySelector("h4");
      if(h4){
        const btn = document.createElement("button");
        btn.id = "synaps_mail_refresh_btn";
        btn.type = "button";
        btn.textContent = "Mail prüfen";
        btn.addEventListener("click", () => synapsRenderMailDirect());
        h4.appendChild(btn);
      }
    }
    const inc = document.getElementById("synaps_mail_arch_toggle")?.checked ? "1" : "0";
    try{
      const mr = await fetch("/api/mail_releases?include_archive=" + inc + "&_=" + Date.now()).then(r => r.json());
      const rows = Array.isArray(mr.packages) ? mr.packages : (Array.isArray(mr.files) ? mr.files : (Array.isArray(mr.releases) ? mr.releases : []));
      const dirTxt = mr.dir || "/srv/synapslabs/releases";
      if(!rows.length){
        mBody.innerHTML = '<div style="font-size:11px;color:#f87171;">Keine Pakete in ' + dirTxt + ' gefunden.</div>';
        return;
      }
      mBody.innerHTML =
        '<div class="synaps-mail-meta" style="margin-bottom:6px;">' + dirTxt + ' · ' + rows.length + ' Dateien</div>' +
        rows.map(it => {
          const nm = it.name || String(it);
          const sz = synapsFmtSize(it.size_bytes ?? it.size);
          const ts = synapsFmtTime(it.mtime);
          const meta = [sz, ts].filter(Boolean).join(" · ");
          const isArch = nm.startsWith("_archive/");
          const badgeCls = isArch ? "synaps-rack-badge" : "synaps-rack-badge ok";
          const badgeTxt = isArch ? "archive" : "mail";
          return '<div class="synaps-mail-row"><span class="synaps-mail-name">' + nm + '</span><span class="synaps-mail-meta">' + meta + '</span><span class="' + badgeCls + '">' + badgeTxt + '</span></div>';
        }).join("");
    }catch(e){
      mBody.innerHTML = '<div style="font-size:11px;color:#f87171;">Mail-Abruf fehlgeschlagen: ' + e.message + '</div>';
    }
  }
  window.synapsRenderMailDirect = synapsRenderMailDirect;
  setTimeout(() => { synapsSetupShopSyncAndMail(); synapsRenderMailDirect(); }, 600);


  async function synapsMoveShopSyncToFiles(){
    const localRack = document.getElementById("synaps_files_local_rack");
    const mailRack  = document.getElementById("synaps_files_mail_rack");
    const renderRack = document.getElementById("synaps_render_rack");
    if(!localRack) return;

    // 1. Bestehende Shop-Sync-Bar aus dem Render-Rack nach Files Lokal verschieben
    let bar = document.getElementById("synaps_shop_sync_bar");
    if(!bar){
      bar = document.createElement("div");
      bar.id = "synaps_shop_sync_bar";
      bar.className = "synaps-subbar";
      bar.innerHTML =
        '<span class="synaps-subbar-label">Shop-Sync</span>' +
        '<select id="shop_pkg_sel" style="min-width:200px;"></select>' +
        '<button type="button" id="shop_sync_btn">Auf Shop syncen</button>' +
        '<span id="shop_sync_status" class="synaps-rack-badge">idle</span>';
    }
    const h4 = localRack.querySelector("h4");
    if(h4){
      h4.insertAdjacentElement("afterend", bar);
    } else {
      localRack.prepend(bar);
    }
    bar.style.margin = "6px 8px";

    // 2. Paket-Dropdown sauber aus /api/wave_packages (ohne .manifest) füllen
    const sel = document.getElementById("shop_pkg_sel");
    if(sel){
      const prev = sel.value;
      const pkgs = new Set();
      try{
        const pd = await fetch("/api/wave_packages?_=" + Date.now()).then(r => r.json());
        if(Array.isArray(pd.packages)){
          pd.packages.forEach(n => {
            if(n && !String(n).endsWith(".manifest")) pkgs.add(String(n));
          });
        }
      }catch(_){}
      const list = Array.from(pkgs).sort();
      if(list.length){
        sel.innerHTML = list.map(n => '<option value="' + n + '">' + n + '</option>').join("");
        if(prev && list.includes(prev)) sel.value = prev;
      }
    }

    // 3. Listener nur einmal binden
    const btn = document.getElementById("shop_sync_btn");
    if(btn && !btn.dataset.filesBound){
      btn.dataset.filesBound = "1";
      btn.addEventListener("click", async () => {
        const pkg = sel && sel.value;
        const st = document.getElementById("shop_sync_status");
        const pre = document.getElementById("synaps_dock_pre");
        if(!pkg) return;
        st.textContent = "syncing"; st.className = "synaps-rack-badge";
        if(pre){ pre.textContent += "[shop-sync] Starte " + pkg + "...\n"; pre.scrollTop = pre.scrollHeight; }
        try{
          const resp = await fetch("/api/publish_release", {
            method:"POST", headers:{"Content-Type":"application/json"},
            body: JSON.stringify({package: pkg})
          });
          const raw = await resp.text();
          let r = { ok: false, rc: resp.status, output: raw || "(leere Antwort vom Server)" };
          try { if(raw) r = JSON.parse(raw); } catch(_) {}
          st.textContent = r.ok ? "synced" : ("err:" + (r.rc ?? "?"));
          st.className = "synaps-rack-badge " + (r.ok ? "ok" : "warn");
          if(pre){ pre.textContent += (r.output || JSON.stringify(r)) + "\n"; pre.scrollTop = pre.scrollHeight; }
          if(typeof synapsRenderMailDirect === "function") synapsRenderMailDirect();
          if(typeof synapsPollJobStatus === "function") synapsPollJobStatus();
        }catch(e){
          st.textContent = "err"; st.className = "synaps-rack-badge warn";
          if(pre){ pre.textContent += "[shop-sync] Fehler: " + e.message + "\n"; }
        }
      });
    }

    // 4. Rechts im Mail-Rack eine kompakte Status-/Sync-Zeile ergänzen
    if(mailRack && !document.getElementById("synaps_mail_sync_bar")){
      const mBar = document.createElement("div");
      mBar.id = "synaps_mail_sync_bar";
      mBar.className = "synaps-subbar";
      mBar.style.margin = "6px 8px";
      mBar.innerHTML =
        '<span class="synaps-subbar-label">Mail-Ziel</span>' +
        '<span style="font-family:monospace;font-size:11px;color:#94a3b8;">/srv/synapslabs/releases</span>' +
        '<button type="button" id="mail_sync_now_btn" style="margin-left:auto;">Aktualisieren</button>';
      const mh4 = mailRack.querySelector("h4");
      if(mh4) mh4.insertAdjacentElement("afterend", mBar);
      document.getElementById("mail_sync_now_btn")?.addEventListener("click", () => {
        if(typeof synapsRenderMailDirect === "function") synapsRenderMailDirect();
      });
    }

    // Falls im Render-Rack noch ein leeres Wrap zurückblieb, aufräumen
    if(renderRack){
      renderRack.querySelectorAll(".synaps-subbar").forEach(el => {
        if(!el.children.length) el.remove();
      });
    }
  }

  setTimeout(synapsMoveShopSyncToFiles, 950);
  setTimeout(synapsMoveShopSyncToFiles, 2400);


  function synapsFilterShopSyncDropdown(){
    const sel = document.getElementById("shop_pkg_sel");
    const localRack = document.getElementById("synaps_files_local_rack");
    if(!sel || !localRack) return;

    // Pakete sammeln, die im lokalen Rack als "In Shop" markiert sind
    const inShop = new Set();
    for(const row of Array.from(localRack.querySelectorAll("div,li,tr"))){
      const txt = row.textContent || "";
      if(/\bin\s+shop\b/i.test(txt) && !/nicht\s+in\s+shop/i.test(txt)){
        const m = txt.match(/\b(synapsBINAURAL_\d+|bnr_dual_fx_\d+|delta_tiefenstrom_\w+)\b/);
        if(m) inShop.add(m[1]);
      }
    }

    const opts = Array.from(sel.options);
    if(!opts.length || !inShop.size) return;

    const remaining = opts.filter(o => !inShop.has(o.value));
    if(remaining.length){
      const cur = sel.value;
      sel.innerHTML = remaining.map(o => '<option value="' + o.value + '">' + o.textContent + '</option>').join("");
      if(remaining.some(o => o.value === cur)) sel.value = cur;
    } else {
      sel.innerHTML = '<option value="">-- Alle Pakete im Shop --</option>';
    }
  }

  setTimeout(synapsFilterShopSyncDropdown, 1200);
  setTimeout(synapsFilterShopSyncDropdown, 2800);


  function synapsCollectInShopPackages(){
    const inShop = new Set();
    const localRack = document.getElementById("synaps_files_local_rack");
    if(!localRack) return inShop;

    // 1. Badges / Buttons mit exaktem Text "In Shop" suchen und im nächsten Karten-Container den Paketnamen lesen
    const nodes = Array.from(localRack.querySelectorAll("button,span,a,div,li,tr"));
    for(const el of nodes){
      const t = (el.textContent || "").trim();
      if(t === "In Shop" && el.children.length === 0){
        let card = el.parentElement;
        for(let depth = 0; depth < 5 && card && card !== localRack; depth++){
          const ct = (card.textContent || "");
          const m = ct.match(/\b(synapsBINAURAL_\d+|bnr_dual_fx_\d+|delta_tiefenstrom_\w+)\b/);
          if(m){ inShop.add(m[1]); break; }
          card = card.parentElement;
        }
      }
    }

    // 2. Fallback: auch Mail-Releases (_release.zip) als bereits vorhanden berücksichtigen
    const mailRack = document.getElementById("synaps_files_mail_rack");
    if(mailRack){
      const mt = mailRack.textContent || "";
      for(const m of mt.matchAll(/\b(synapsBINAURAL_\d+|bnr_dual_fx_\d+|delta_tiefenstrom_\w+)_release\.zip\b/g)){
        inShop.add(m[1]);
      }
    }
    return inShop;
  }

  function synapsFilterShopSyncDropdown(){
    const sel = document.getElementById("shop_pkg_sel");
    if(!sel) return;
    const inShop = synapsCollectInShopPackages();
    if(!inShop.size) return;

    const opts = Array.from(sel.options).filter(o => o.value !== "");
    if(!opts.length) return;

    const remaining = opts.filter(o => !inShop.has(o.value));
    const cur = sel.value;
    if(remaining.length){
      sel.innerHTML = remaining.map(o => '<option value="' + o.value + '">' + o.textContent + '</option>').join("");
      if(remaining.some(o => o.value === cur)) sel.value = cur;
    } else {
      sel.innerHTML = '<option value="">-- Alle Pakete im Shop --</option>';
    }
  }

  // Nach jedem Laden von synapsMoveShopSyncToFiles zwingend filtern + DOM-Änderungen beobachten
  const _origMoveShopSync = typeof synapsMoveShopSyncToFiles === "function" ? synapsMoveShopSyncToFiles : null;
  if(_origMoveShopSync && !window.__synapsMoveWrapped){
    window.__synapsMoveWrapped = true;
    window.synapsMoveShopSyncToFiles = async function(){
      await _origMoveShopSync();
      synapsFilterShopSyncDropdown();
      const localRack = document.getElementById("synaps_files_local_rack");
      if(localRack && !localRack.dataset.shopObs){
        localRack.dataset.shopObs = "1";
        let timer = null;
        const obs = new MutationObserver(() => {
          clearTimeout(timer);
          timer = setTimeout(synapsFilterShopSyncDropdown, 150);
        });
        obs.observe(localRack, { childList: true, subtree: true });
      }
    };
  }

  setTimeout(() => {
    if(typeof window.synapsMoveShopSyncToFiles === "function") window.synapsMoveShopSyncToFiles();
    else synapsFilterShopSyncDropdown();
  }, 1300);
  setTimeout(synapsFilterShopSyncDropdown, 3200);


  function synapsHardFilterShopSync(){
    const sel = document.getElementById("shop_pkg_sel");
    const localRack = document.getElementById("synaps_files_local_rack");
    if(!sel) return;

    const inShop = new Set();
    if(localRack){
      // Alle Karten/Blöcke durchsuchen, die einen "In Shop"-Badge enthalten
      const badges = Array.from(localRack.querySelectorAll("*")).filter(
        el => el.children.length === 0 && /^in\s+shop$/i.test((el.textContent || "").trim())
      );
      for(const badge of badges){
        let box = badge.parentElement;
        for(let d = 0; d < 6 && box && box !== localRack; d++){
          const t = box.textContent || "";
          const hits = t.match(/\b(synapsBINAURAL_\d+|bnr_dual_fx_\d+|delta_tiefenstrom_\w+)\b/g);
          if(hits){
            hits.forEach(h => inShop.add(h));
            break;
          }
          box = box.parentElement;
        }
      }
    }

    // Auch über /api/wave_packages (falls in_shop dort gepflegt ist) ergänzen
    const opts = Array.from(sel.options).filter(o => o.value !== "");
    if(!opts.length) return;

    const keep = opts.filter(o => !inShop.has(o.value));
    const cur = sel.value;
    if(keep.length !== opts.length){
      if(keep.length){
        sel.innerHTML = keep.map(o => '<option value="' + o.value + '">' + o.textContent + '</option>').join("");
        sel.value = keep.some(o => o.value === cur) ? cur : keep[0].value;
      } else {
        sel.innerHTML = '<option value="">-- Alle Pakete im Shop --</option>';
      }
    }
    sel.dataset.inShopCount = String(inShop.size);
  }

  // Mehrfach + nach jedem Fetch/DOM-Update ausführen
  setTimeout(synapsHardFilterShopSync, 600);
  setTimeout(synapsHardFilterShopSync, 1600);
  setTimeout(synapsHardFilterShopSync, 3500);
  setInterval(synapsHardFilterShopSync, 5000);


  function synapsBindShopDropdownGuard(){
    const sel = document.getElementById("shop_pkg_sel");
    if(!sel || sel.dataset.guardBound) return;
    sel.dataset.guardBound = "1";
    const run = () => {
      Array.from(sel.options).forEach(o => {
        if(o.value.endsWith(".manifest")) o.remove();
      });
      if(typeof synapsHardFilterShopSync === "function") synapsHardFilterShopSync();
    };
    sel.addEventListener("focus", run);
    sel.addEventListener("mousedown", run);
    setInterval(run, 2500);
  }
  setTimeout(synapsBindShopDropdownGuard, 1000);


  function synapsDedupShopSyncButton(){
    const btn = document.getElementById("shop_sync_btn");
    const sel = document.getElementById("shop_pkg_sel");
    if(!btn || btn.dataset.deduped === "1") return;
    const fresh = btn.cloneNode(true);
    fresh.dataset.deduped = "1";
    btn.replaceWith(fresh);

    fresh.addEventListener("click", async (ev) => {
      ev.preventDefault();
      ev.stopImmediatePropagation();
      if(fresh.dataset.busy === "1") return;
      fresh.dataset.busy = "1";
      fresh.disabled = true;

      const pkg = sel && sel.value;
      const st = document.getElementById("shop_sync_status");
      const pre = document.getElementById("synaps_dock_pre");
      if(!pkg){
        fresh.disabled = false;
        fresh.dataset.busy = "0";
        return;
      }
      if(st){ st.textContent = "syncing"; st.className = "synaps-rack-badge"; }
      if(pre){ pre.textContent += "[shop-sync] Starte " + pkg + "...\n"; pre.scrollTop = pre.scrollHeight; }

      try{
        const resp = await fetch("/api/publish_release", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ package: pkg })
        });
        const raw = await resp.text();
        let r = { ok: false, rc: resp.status, output: raw || "(leere Antwort)" };
        try { if(raw) r = JSON.parse(raw); } catch(_) {}

        if(st){
          st.textContent = r.ok ? "synced" : ("err:" + (r.rc ?? "?"));
          st.className = "synaps-rack-badge " + (r.ok ? "ok" : "warn");
        }
        if(pre){
          pre.textContent += (r.output || r.error || JSON.stringify(r)) + "\n";
          pre.scrollTop = pre.scrollHeight;
        }
        if(typeof synapsRenderMailDirect === "function") synapsRenderMailDirect();
        if(typeof synapsMoveShopSyncToFiles === "function") synapsMoveShopSyncToFiles();
            synapsStartPublishTail();
      }catch(e){
        if(st){ st.textContent = "err"; st.className = "synaps-rack-badge warn"; }
        if(pre){ pre.textContent += "[shop-sync] Fehler: " + e.message + "\n"; }
      }finally{
        fresh.disabled = false;
        fresh.dataset.busy = "0";
      }
    }, true);
  }
  setTimeout(synapsDedupShopSyncButton, 1400);
  setTimeout(synapsDedupShopSyncButton, 3500);


  let synapsPublishPollTimer = null;
  let synapsPublishOffset = 0;

  function synapsNormPkgId(v){
    return String(v || "").trim().toLowerCase().replace(/_/g, "-");
  }
  window.__synapsShopSet = window.__synapsShopSet || new Set();
  window.isReleaseIdInShop = isReleaseIdInShop;

  async function synapsRefreshShopBadges(){
    try{
      const resp = await fetch("/api/shop_packages", { cache: "no-store" });
      if(!resp.ok) return;
      const data = await resp.json();
      const pkgs = Array.isArray(data.packages) ? data.packages : [];
      const set = new Set(pkgs.map(synapsNormPkgId).filter(Boolean));
      if(!set.size) return;
      window.__synapsShopSet = set;
      window.SHOP_RELEASE_IDS = Array.from(set);
      if(typeof renderOutputs === "function"){
        try{ renderOutputs(); }catch(_){}
      }

      document.querySelectorAll(".out-group, [data-pkg], [data-package], .wave-pkg-card, .pkg-row, tr, li, div").forEach(el => {
        const rawPkg = el.dataset?.pkg || el.dataset?.package || "";
        const titleEl = el.querySelector?.(".out-group-title");
        const txt = rawPkg || (titleEl?.textContent || el.firstElementChild?.textContent || "");
        const m = txt.match(/(synapsBINAURAL_[A-Za-z0-9_-]+|delta_tiefenstrom_[A-Za-z0-9_-]+|bnr_dual_fx_[A-Za-z0-9_-]+|deep-techno-rms-p02|synapsesp-starter-pack)/i);
        if(!m) return;
        const norm = synapsNormPkgId(m[1]);
        if(!set.has(norm)) return;
        el.querySelectorAll("span, button, .badge, .out-badge, .synaps-rack-badge").forEach(b => {
          const t = (b.textContent || "").trim().toLowerCase();
          if(t === "nicht im shop" || t === "not in shop"){
            b.textContent = "Im Shop";
            b.classList.remove("warn", "unsync");
            b.classList.add("ok");
          }
        });
      });
    }catch(_){}
  }

  async function synapsPollPublishLog(once=false){
    const pre = document.getElementById("synaps_dock_pre");
    const st = document.getElementById("shop_sync_status");
    try{
      const resp = await fetch("/api/publish_log?offset=" + synapsPublishOffset, { cache: "no-store" });
      if(!resp.ok) return;
      const d = await resp.json();
      synapsPublishOffset = d.offset ?? synapsPublishOffset;
      if(d.chunk && pre){
        pre.textContent += d.chunk;
        pre.scrollTop = pre.scrollHeight;
      }
      if(!d.running && !once){
        clearInterval(synapsPublishPollTimer);
        synapsPublishPollTimer = null;
        if(st && st.textContent === "syncing"){
          st.textContent = "done";
          st.className = "synaps-rack-badge ok";
        }
        synapsRefreshShopBadges();
        if(typeof synapsRenderMailDirect === "function") synapsRenderMailDirect();
      }
    }catch(_){}
  }

  function synapsStartPublishTail(){
    synapsPollPublishLog(true);
    if(synapsPublishPollTimer) clearInterval(synapsPublishPollTimer);
    synapsPublishPollTimer = setInterval(() => synapsPollPublishLog(false), 2000);
  }

  synapsRefreshShopBadges();
  rtLoadModules();

  rtLoadModules();

  function synapsMoveControlsByText(root, predicate, target){
    if(!root || !target) return;
    const nodes = Array.from(root.querySelectorAll("div,p,form,fieldset,label,button,select,input"));
    const matches = nodes.filter(el => {
      if(el === root || el === target || target.contains(el)) return false;
      if(el.closest(".synaps-subbar") && el.parentElement === root) return false;
      return predicate(el);
    });
    // Nur top-level passende Gruppen verschieben
    const tops = matches.filter(el => !matches.some(other => other !== el && other.contains(el)));
    tops.forEach(el => target.appendChild(el));
  }

  function synapsSplitBlocks(){
    const rtRack = document.getElementById("synaps_rt_rack");
    if(!rtRack || !rtRack.parentNode) return;
    if(document.getElementById("synaps_profile_rack")) return;

    const cards = Array.from(document.querySelectorAll("body.rack-ui .card, body.rack-ui .panel, body.rack-ui .box, body.rack-ui section"));
    const profCard = cards.find(el => !el.id.startsWith("synaps_") && /profil\s*&\s*render/i.test((el.querySelector("h2,h3,h4")?.textContent || "")));
    const outCard  = cards.find(el => !el.id.startsWith("synaps_") && /outputs/i.test((el.querySelector("h2,h3,h4")?.textContent || "")));

    const profRack = document.createElement("div");
    profRack.id = "synaps_profile_rack";
    profRack.innerHTML = '<h4><span>Profil &amp; Job-Auswahl</span></h4><div id="synaps_profile_body"></div>';

    const renderRack = document.createElement("div");
    renderRack.id = "synaps_render_rack";
    renderRack.innerHTML = '<h4><span>Rendering &amp; Publish</span></h4><div id="synaps_render_body"></div>';

    const filesGrid = document.createElement("div");
    filesGrid.id = "synaps_files_split_grid";
    filesGrid.innerHTML =
      '<div id="synaps_files_local_rack"><h4><span>Files · Lokal (./waves)</span></h4><div id="synaps_files_local_body"></div></div>' +
      '<div id="synaps_files_mail_rack"><h4><span>Files · Mail (/srv/synapslabs/releases)</span></h4><div id="synaps_files_mail_body"></div></div>';

    rtRack.insertAdjacentElement("afterend", profRack);
    const dock = document.getElementById("synaps_dock");
    if(dock && dock.parentNode){
      dock.parentNode.insertBefore(renderRack, dock);
      dock.parentNode.insertBefore(filesGrid, dock);
    }

    if(profCard){
      const pBody = document.getElementById("synaps_profile_body");
      const rBody = document.getElementById("synaps_render_body");
      const children = Array.from(profCard.children).filter(c => !/^H[1-6]$/.test(c.tagName));
      const splitIdx = children.findIndex(c => /render|sync\s*->\s*db|generieren/i.test(c.textContent || ""));
      const pItems = splitIdx > 0 ? children.slice(0, splitIdx) : children.slice(0, 2);
      const rItems = splitIdx > 0 ? children.slice(splitIdx) : children.slice(2);
      pBody.innerHTML = '<div class="synaps-subbar" id="synaps_job_io_bar"><span class="synaps-subbar-label">Job-Datei</span></div>';
      rBody.innerHTML =
        '<div class="synaps-subbar" id="synaps_render_profile_bar"><span class="synaps-subbar-label">Profil &amp; Render</span></div>' +
        '<div class="synaps-subbar" id="synaps_render_gen_bar"><span class="synaps-subbar-label">Seed &amp; Publish</span></div>';
      const ioBar = document.getElementById("synaps_job_io_bar");
      const rpBar = document.getElementById("synaps_render_profile_bar");
      const rgBar = document.getElementById("synaps_render_gen_bar");
      pItems.forEach(n => {
        const txt = (n.textContent || "");
        if(/job\s*laden|job\s*speichern|job-file/i.test(txt) && !/generieren/i.test(txt)){
          ioBar.appendChild(n);
        } else if(/test\/render|flac|mp3|nfs\s*sync|job\s*rendern/i.test(txt)){
          rpBar.appendChild(n);
        } else {
          rgBar.appendChild(n);
        }
      });
      rItems.forEach(n => rgBar.appendChild(n));
      profCard.style.display = "none";
    }

    if(outCard){
      const lBody = document.getElementById("synaps_files_local_body");
      const mBody = document.getElementById("synaps_files_mail_body");
      const children = Array.from(outCard.children).filter(c => !/^H[1-6]$/.test(c.tagName));
      let mailStart = -1;
      children.forEach((c, idx) => {
        if(/mail\s*pr[üu]fen|auf\s*mail|\/srv\/synapslabs\/releases/i.test(c.textContent || "") && mailStart === -1){
          mailStart = idx;
        }
      });
      if(mailStart > 0){
        children.slice(0, mailStart).forEach(n => lBody.appendChild(n));
        children.slice(mailStart).forEach(n => mBody.appendChild(n));
      } else {
        children.forEach(n => lBody.appendChild(n));
      }
      outCard.style.display = "none";
    }
  }
  // disabled legacy split
  // disabled legacy split

  async function synapsFillMailRack(){
    const mRack = document.getElementById("synaps_files_mail_rack");
    const mBody = document.getElementById("synaps_files_mail_body");
    if(!mRack || !mBody) return;
    if(!document.getElementById("synaps_mail_refresh_btn")){
      const h4 = mRack.querySelector("h4");
      if(h4){
        const btn = document.createElement("button");
        btn.id = "synaps_mail_refresh_btn";
        btn.type = "button";
        btn.textContent = "Mail prüfen";
        btn.style.padding = "2px 7px";
        btn.addEventListener("click", () => synapsFillMailRack());
        h4.appendChild(btn);
      }
    }
    // Falls im DOM schon ein Mail-Container steckt, zuerst rüberziehen
    const outCard = document.querySelector("#synaps_files_local_rack");
    if(outCard){
      for(const el of Array.from(document.querySelectorAll("div,section,ul,table"))){
        if(el.closest("#synaps_files_mail_rack") || el.closest("#synaps_dock") || el.id === "synaps_files_split_grid") continue;
        const txt = el.textContent || "";
        if(txt.includes("auf mail") && txt.includes("_release.zip") && el.offsetHeight < 900 && el.offsetHeight > 40){
          mBody.innerHTML = "";
          mBody.appendChild(el);
          return;
        }
      }
    }
    // Fallback über /api/rack_telemetry, falls der Mail-Teil erst nach Poll gerendert wird
    try{
      const t = await fetch("/api/rack_telemetry?_=" + Date.now()).then(r => r.json());
      const rows = Array.isArray(t.mail_releases) ? t.mail_releases : [];
      if(rows.length){
        mBody.innerHTML = rows.map(it => {
          const nm = it.name || it;
          const sz = it.size ? (Number(it.size)/1048576 >= 1 ? (Number(it.size)/1048576).toFixed(1)+" MB" : it.size+" B") : "";
          const meta = [sz, it.mtime || ""].filter(Boolean).join(" · ");
          return '<div class="synaps-mail-row"><span>' + nm + '</span><span class="synaps-mail-meta">' + meta + '</span><span class="synaps-rack-badge ok">mail</span></div>';
        }).join("");
      } else if(!mBody.children.length){
        mBody.innerHTML = '<div style="font-size:11px;color:#64748b;">Mail-Releases über „Mail prüfen“ im Outputs-Bereich laden oder via SSH prüfen.</div>';
      }
    }catch(_){}
  }
  setTimeout(synapsFillMailRack, 400);
  setTimeout(synapsFillMailRack, 1800);



  async function rtRefreshPresets(selectName){
    const psel = document.getElementById("rt_preset_sel");
    if(!psel) return;
    try{
      const r = await fetch("/api/rack_presets?_=" + Date.now()).then(x => x.json());
      const list = Array.isArray(r.presets) ? r.presets : [];
      window.__RT_PRESETS__ = list;
      psel.innerHTML = '<option value="">-- Preset (' + list.length + ') --</option>' + list.map(it =>
        '<option value="' + it.name + '">' + it.name + '</option>'
      ).join("");
      if(selectName) psel.value = selectName;
    }catch(_){}
  }
  document.getElementById("rt_btn_load")?.addEventListener("click", () => {
    const psel = document.getElementById("rt_preset_sel");
    const name = psel ? psel.value : "";
    const item = (window.__RT_PRESETS__ || []).find(x => x.name === name);
    if(!item) return;
    const modName = item.module || document.getElementById("rt_mod_sel")?.value;
    if(!modName) return;
    __rtValues[modName] = Object.assign({}, item.params || {});
    window.__rtSelectMod && window.__rtSelectMod(modName);
    rtSchedulePush();
    rtLog("preset loaded: " + name);
  });
  rtRefreshPresets();


})();
</script>

<script>
(() => {
  const re = /BaseHTTP\/0\.6|HTTP\/1\.0 404/;
  const clean = (root) => {
    if (!root) return;
    const w = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
    const hits = [];
    let n;
    while ((n = w.nextNode())) if (re.test(n.nodeValue || "")) hits.push(n);
    hits.forEach((h) => h.remove());
  };
  const run = () => {
    clean(document.body);
    if (!document.body || window.__synapsBaseHttpGuard) return;
    window.__synapsBaseHttpGuard = true;
    new MutationObserver((ms) => ms.forEach((m) => m.addedNodes.forEach((nd) => {
      if (nd.nodeType === 3 && re.test(nd.nodeValue || "")) nd.remove();
      else if (nd.nodeType === 1) clean(nd);
    }))).observe(document.body, { childList: true, subtree: true });
  };
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", run, { once: true });
  else run();
})();
</script>
"""


def append_log(text: str):
    with LOCK:
        STATE["last_log"] = (STATE["last_log"] + text)[-65000:]


def start_render(profile: str, duration: int, sync: bool):
    WAVES.mkdir(parents=True, exist_ok=True)
    with LOCK:
        if STATE["running"]:
            return
        STATE["running"] = True
        STATE["last_log"] = f"=== Starte {profile} ({duration}s, sync={sync}) ===\n"

    def worker():
        cfg = PROFILES / Path(profile).name
        cmd = [str(BIN), "--config", str(cfg), "--out-dir", str(WAVES), "--duration-override", str(duration), "--flac"]
        p = subprocess.Popen(cmd, cwd=str(ROOT), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        for line in p.stdout:
            append_log(line)
        rc = p.wait()
        if rc == 0:
            try:
                data = json.loads(cfg.read_text(encoding="utf-8"))
                rid = data.get("id", cfg.stem)
                if cfg.name.startswith("_job_"):
                    _jn = cfg.name[len("_job_"):]
                    for _suf in (".job.json", ".json"):
                        if _jn.endswith(_suf):
                            _jn = _jn[:-len(_suf)]
                            break
                    if _jn:
                        rid = _jn
                flac = WAVES / f"{rid}_master.flac"
                mp3 = WAVES / f"{rid}_demo_60s.mp3"
                manifest = WAVES / f"{rid}.manifest.json"
                if flac.exists():
                    append_log(f"\n[DEMO] Erzeuge 60s MP3: {mp3.name}\n")
                    dm = subprocess.run(["ffmpeg","-y","-loglevel","error","-i",str(flac),"-t","60","-codec:a","libmp3lame","-b:a","192k",str(mp3)], capture_output=True, text=True)
                    if dm.stderr: append_log(dm.stderr)
                    rc = dm.returncode
                if rc == 0 and sync:
                    dst = os.environ.get("SYNAPS_BINAURAL_DST", "cyrano@10.1.1.202:/mnt/nfs/musik/1MIXES/binaural/")
                    append_log(f"\n[SYNC] -> {dst}\n")
                    targets = [str(x) for x in (flac, mp3, manifest) if x.exists()]
                    rs = subprocess.run(["rsync", "-av", *targets, dst], capture_output=True, text=True)
                    append_log((rs.stdout or "") + (rs.stderr or ""))
                    rc = rs.returncode
            except Exception as e:
                append_log(f"\n[ERR] {e}\n")
                rc = 1
        append_log(f"\n=== Fertig (rc={rc}) ===\n")
        try:
            if cfg.name.startswith("_job_") and cfg.exists():
                cfg.unlink()
        except Exception:
            pass
        with LOCK:
            STATE["last_rc"] = rc
            STATE["running"] = False

    threading.Thread(target=worker, daemon=True).start()



def _synaps_pg_psql_cmd(sql: str) -> list[str]:
    import os
    from pathlib import Path
    dsn = os.environ.get("SYNAPS_PG_DSN", "").strip()
    if not dsn:
        env_file = Path("/etc/synapsbrain/brain.env")
        if env_file.is_file():
            for line in env_file.read_text(encoding="utf-8", errors="ignore").splitlines():
                s = line.strip()
                if s.startswith("SYNAPS_PG_DSN="):
                    dsn = s.split("=", 1)[1].strip().strip('"').strip("'")
                    break
    if dsn:
        return ["psql", "-w", dsn, "-t", "-A", "-c", sql]
    return ["psql", "-w", "-d", "synaps_brain", "-t", "-A", "-c", sql]


class Handler(BaseHTTPRequestHandler):
    def _json(self, code: int, obj: dict):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code); self.send_header("Content-Type","application/json; charset=utf-8")
        self.send_header("Content-Length",str(len(body))); self.end_headers(); self.wfile.write(body)

    def _send_json(self, code, payload):
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _read_json(self):
        if getattr(self, "_cached_body", None) is not None:
            return self._cached_body
        length = int(self.headers.get('Content-Length') or 0)
        raw = self.rfile.read(length) if length > 0 else b''
        if not raw.strip():
            return {}
        try:
            data = json.loads(raw.decode('utf-8'))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def do_HEAD(self):
        orig_wfile = self.wfile
        class _NullWriter:
            def write(self, _b): return 0
            def flush(self): pass
        self.wfile = _NullWriter()
        try:
            self.do_GET()
        finally:
            self.wfile = orig_wfile

    def do_GET(self):
        parsed = urlparse(self.path); path = parsed.path; qs = parse_qs(parsed.query)
        if path == "/":
            body = HTML.encode("utf-8")
            self.send_response(200); self.send_header("Content-Type","text/html; charset=utf-8")
            self.send_header("Content-Length",str(len(body))); self.end_headers(); self.wfile.write(body)
        elif path == "/api/outputs":
            WAVES.mkdir(parents=True, exist_ok=True)
            files = [
                {"name": q.name, "size_bytes": q.stat().st_size, "mtime": q.stat().st_mtime}
                for q in sorted(WAVES.iterdir())
                if q.is_file()
            ]
            pg_ok = subprocess.run(
                ["pg_isready", "-h", "127.0.0.1", "-p", "5432"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
            ).returncode == 0
            tun_ok = subprocess.run(
                ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=2", "root@159.69.192.3", "ss -tln 2>/dev/null | grep -q 18787"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
            ).returncode == 0
            mail_ok = subprocess.run(
                ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=2", "root@159.69.192.3", f"test -d {MAIL_RELEASE_DIR}"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
            ).returncode == 0
            shop_release_ids, shop_check_ok = [], False
            if pg_ok:
                sql = (
                    "SELECT slug FROM products WHERE is_published IS TRUE "
                    "UNION SELECT REPLACE(slug, '-', '_') FROM products WHERE is_published IS TRUE "
                    "LIMIT 4000"
                )
                cmds = [
                    _synaps_pg_psql_cmd(sql),
                    ["psql", "-w", "-h", os.environ.get("PGHOST", "127.0.0.1"), "-p", os.environ.get("PGPORT", "5432"), "-U", "synaps_brain", "-d", os.environ.get("PGDATABASE", "synaps_brain"), "-t", "-A", "-c", sql],
                ]
                for cmd in cmds:
                    try:
                        rr = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=3)
                        if rr.returncode == 0:
                            shop_release_ids = sorted({x.strip() for x in rr.stdout.splitlines() if x.strip()})
                            shop_check_ok = True
                            break
                    except Exception:
                        continue
            self._send_json(200, {
                "files": files,
                "pg_ok": pg_ok,
                "tunnel_ok": tun_ok,
                "mail_ok": mail_ok,
                "shop_release_ids": shop_release_ids,
                "shop_check_ok": shop_check_ok,
            })
            return
        elif path == "/api/download":
            name = Path(qs.get("file", [""])[0]).name
            target = (WAVES / name).resolve()
            if not name or not str(target).startswith(str(WAVES.resolve()) + "/") or not target.is_file():
                self.send_error(404, "Not found"); return
            data = target.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Disposition", f'attachment; filename="{name}"')
            self.send_header("Content-Length", str(len(data)))
            self.end_headers(); self.wfile.write(data); return
        elif path == "/api/audio":
            name = Path(qs.get("file", [""])[0]).name
            target = (WAVES / name).resolve()
            if not name or not str(target).startswith(str(WAVES.resolve()) + "/") or not target.is_file():
                self.send_error(404, "Not found"); return
            ext = target.suffix.lower()
            mime = {".flac": "audio/flac", ".mp3": "audio/mpeg", ".wav": "audio/wav"}.get(ext, "application/octet-stream")
            size = target.stat().st_size
            rng = self.headers.get("Range")
            with target.open("rb") as fh:
                if rng and rng.startswith("bytes="):
                    try:
                        s, e = rng[6:].split("-", 1)
                        start = int(s) if s else 0
                        end = int(e) if e else size - 1
                        start = max(0, min(start, size - 1))
                        end = max(start, min(end, size - 1))
                        length = end - start + 1
                        fh.seek(start)
                        self.send_response(206)
                        self.send_header("Content-Type", mime)
                        self.send_header("Accept-Ranges", "bytes")
                        self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
                        self.send_header("Content-Length", str(length))
                        self.end_headers()
                        rem = length
                        while rem > 0:
                            chunk = fh.read(min(65536, rem))
                            if not chunk: break
                            self.wfile.write(chunk)
                            rem -= len(chunk)
                        return
                    except Exception:
                        pass
                self.send_response(200)
                self.send_header("Content-Type", mime)
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Length", str(size))
                self.end_headers()
                while True:
                    chunk = fh.read(65536)
                    if not chunk: break
                    self.wfile.write(chunk)
            return

        elif path == "/api/rack_tensors":
            tdir = Path("/opt/synapsBINAURAL/tensors")
            tdir.mkdir(parents=True, exist_ok=True)
            tensors = []
            for tf in sorted(tdir.glob("*.json"))[-30:]:
                try:
                    obj = json.loads(tf.read_text(encoding="utf-8"))
                    tensors.append({"name": tf.name, "shape": obj.get("shape", ""), "size": f"{tf.stat().st_size}B"})
                except Exception:
                    tensors.append({"name": tf.name, "shape": "invalid", "size": f"{tf.stat().st_size}B"})
            # Shop-Upload-Route im Code prüfen
            has_publish = '"/api/publish"' in Path(__file__).read_text(encoding="utf-8")
            shop_diag = "publish-route ok (check tunnel/mail)" if has_publish else "publish-route missing"
            brain_summary = [
                f"tensor_files={len(tensors)}",
                f"jobs_dir={_jobs_dir()}",
            ]
            self._json(200, {"ok": True, "tensors": tensors, "shop_ok": has_publish, "shop_diag": shop_diag, "brain_summary": brain_summary})
            return
        elif path == "/api/rack_presets":
            pdir = Path("/opt/synapsBINAURAL/runtime/presets")
            items = []
            if pdir.is_dir():
                for f in sorted(pdir.glob("*.json"), key=lambda x: x.stat().st_mtime, reverse=True)[:60]:
                    try:
                        data = json.loads(f.read_text(encoding="utf-8"))
                    except Exception:
                        data = {}
                    items.append({
                        "name": f.name,
                        "module": data.get("module", ""),
                        "params": data.get("params", {}),
                        "ts": data.get("ts", ""),
                    })
            self._send_json(200, {"ok": True, "presets": items})
            return
        elif path == "/api/job_status":
            import subprocess as _sp, datetime as _dt
            active = []
            try:
                out = _sp.check_output(
                    ["ps", "-eo", "pid,etime,comm,args", "--no-headers"],
                    text=True, timeout=3
                )
                patterns = ("synaps_binaural_render", "publish_release.sh", "job_generator", "ffmpeg", "rsync")
                for line in out.splitlines():
                    low = line.lower()
                    if "grep" in low or "server.py" in low:
                        continue
                    if any(pat in low for pat in patterns):
                        parts = line.strip().split(None, 3)
                        if len(parts) >= 3:
                            pid, etime, comm = parts[0], parts[1], parts[2]
                            args = parts[3][:120] if len(parts) > 3 else comm
                            active.append({"pid": pid, "etime": etime, "cmd": comm, "args": args})
            except Exception:
                pass

            last_done = None
            try:
                st_file = Path("/tmp/synaps_job_status.json")
                if st_file.exists():
                    last_done = json.loads(st_file.read_text(encoding="utf-8"))
                else:
                    wdir = Path("/opt/synapsBINAURAL/waves")
                    if wdir.is_dir():
                        cand = sorted(
                            [f for f in wdir.rglob("*") if f.is_file() and f.suffix in (".flac", ".mp3", ".wav", ".zip", ".json")],
                            key=lambda x: x.stat().st_mtime, reverse=True
                        )
                        if cand:
                            top = cand[0]
                            ts = _dt.datetime.fromtimestamp(top.stat().st_mtime).strftime("%Y-%m-%d %H:%M:%S")
                            last_done = {"name": top.name, "finished_at": ts, "ok": True, "source": "waves"}
            except Exception:
                pass

            self._send_json(200, {
                "ok": True,
                "running": len(active) > 0,
                "active": active,
                "last_done": last_done,
                "ts": _dt.datetime.now().strftime("%H:%M:%S"),
            })
            return
        if path == "/api/publish_log":
            import os as _os, re as _re, subprocess as _sp
            qs = parse_qs(urlparse(self.path).query)
            try:
                offset = max(0, int((qs.get("offset") or ["0"])[0]))
            except Exception:
                offset = 0
            log_fp = Path("/tmp/synaps_publish.log")
            size = log_fp.stat().st_size if log_fp.is_file() else 0
            if offset > size:
                offset = 0
            chunk = ""
            if log_fp.is_file() and size > offset:
                with log_fp.open("rb") as lf:
                    lf.seek(offset)
                    raw_chunk = lf.read(min(size - offset, 65536))
                chunk = _re.sub(r"\x1b\[[0-9;]*m", "", raw_chunk.decode("utf-8", errors="replace"))
            try:
                ps_out = _sp.check_output(["ps", "-ef"], text=True, stderr=_sp.DEVNULL)
                running = "publish_release.sh" in ps_out
            except Exception:
                running = False
            self._send_json(200, {
                "ok": True,
                "offset": size,
                "size": size,
                "running": running,
                "chunk": chunk,
            })
            return
        if path == "/api/shop_packages":
            import re as _re, subprocess as _sp, time as _t
            now = _t.monotonic()
            cache = getattr(self.__class__, "_shop_pkg_cache", None)
            if cache and (now - cache[0]) < 30.0:
                self._send_json(200, cache[1])
                return
            slugs = set()
            source = "fallback"
            try:
                sql = "SELECT slug FROM products WHERE is_published = true;"
                cmd = _synaps_pg_psql_cmd(sql)
                out = _sp.check_output(cmd, text=True, stderr=_sp.DEVNULL, timeout=5)
                for line in out.splitlines():
                    clean = _re.sub(r"\x1b\[[0-9;]*m", "", line).strip()
                    if not clean or clean.startswith("==>") or " " in clean:
                        continue
                    s = clean.lower().replace("_", "-")
                    if _re.fullmatch(r"[a-z0-9-]+", s):
                        slugs.add(s)
                source = "postgres"
            except Exception:
                pass
            rel_dir = Path("/opt/synapsBINAURAL/releases")
            if rel_dir.is_dir():
                for fp in rel_dir.glob("*_release.zip"):
                    pkg = _re.sub(r"_release\.zip$", "", fp.name)
                    slugs.add(pkg.lower().replace("_", "-"))
            payload = {
                "ok": True,
                "source": source,
                "packages": sorted(slugs),
            }
            self.__class__._shop_pkg_cache = (now, payload)
            self._send_json(200, payload)
            return
        elif path == "/api/wave_packages":
            wdir = Path("/opt/synapsBINAURAL/waves")
            pkgs = set()
            if wdir.is_dir():
                for child in wdir.iterdir():
                    if child.is_dir() and not child.name.startswith("."):
                        pkgs.add(child.name)
                for f in wdir.rglob("*"):
                    if f.is_file() and f.suffix in (".flac", ".mp3", ".wav", ".zip", ".json"):
                        stem = f.name
                        for sfx in ("_demo_60s.mp3", "_manifest.json", "_preview.wav", "_master.flac", ".zip", ".json"):
                            if stem.endswith(sfx):
                                stem = stem[:-len(sfx)]
                                break
                        if stem:
                            pkgs.add(stem.split("/")[0])
            in_shop = set()
            try:
                import json as _json, subprocess as _sp
                for cand in (
                    Path("/opt/synapsBINAURAL/webadmin/shop_state.json"),
                    Path("/tmp/synaps_shop_state.json"),
                ):
                    if cand.exists():
                        sd = _json.loads(cand.read_text(encoding="utf-8"))
                        for k in (sd.get("in_shop") or []):
                            in_shop.add(str(k))
                # Manifeste in ./waves auf Shop-/Publish-Marker prüfen
                if wdir.is_dir():
                    for mf in wdir.rglob("*.manifest.json"):
                        try:
                            md = _json.loads(mf.read_text(encoding="utf-8"))
                            if md.get("in_shop") or md.get("published") or md.get("shop_id"):
                                stem = mf.name[:-len(".manifest.json")]
                                in_shop.add(stem)
                        except Exception:
                            pass
                # Releases auf mail (_release.zip) als bereits ausgerollt mit aufnehmen
                try:
                    rout = _sp.check_output(
                        ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=2", "159.69.192.3",
                         "ls /srv/synapslabs/releases/*_release.zip /srv/synapslabs/releases/_archive/*_release.zip 2>/dev/null || true"],
                        text=True, timeout=4
                    )
                    for line in rout.splitlines():
                        bn = Path(line.strip()).name
                        if bn.endswith("_release.zip"):
                            in_shop.add(bn[:-len("_release.zip")])
                except Exception:
                    pass
            except Exception:
                pass
            base_pkgs = sorted([k for k in pkgs if not k.endswith(".manifest")])
            filtered_pkgs = sorted([k for k in base_pkgs if k not in in_shop])
            self._send_json(200, {
                "ok": True,
                "packages": filtered_pkgs,
                "all_packages": base_pkgs,
                "in_shop": sorted(in_shop),
            })
            return
        elif path == "/api/rack_telemetry":
            import socket, subprocess as _sp
            def _port_open(port):
                try:
                    with socket.create_connection(("127.0.0.1", port), timeout=0.4):
                        return True
                except Exception:
                    return False
            pg_products = None
            pg_assets = None
            pg_err_line = None
            import time as _t
            _cache = getattr(self.__class__, "_pg_count_cache", None)
            if _cache and (_t.monotonic() - _cache[0]) < 30.0:
                pg_products, pg_assets = _cache[1], _cache[2]
            else:
                try:
                    p_out = _sp.check_output(_synaps_pg_psql_cmd("SELECT count(*) FROM products;"), text=True, timeout=3).strip().splitlines()
                    a_out = _sp.check_output(_synaps_pg_psql_cmd("SELECT count(*) FROM product_assets;"), text=True, timeout=3).strip().splitlines()
                    if p_out:
                        pg_products = int(p_out[-1])
                    if a_out:
                        pg_assets = int(a_out[-1])
                    self.__class__._pg_count_cache = (_t.monotonic(), pg_products, pg_assets)
                except Exception as _pg_err:
                    pg_err_line = f"pg_err={_pg_err}"
            pub_log = Path("/tmp/synaps_publish.log")
            pub_bytes = pub_log.stat().st_size if pub_log.is_file() else 0
            import re as _re; pub_tail = _re.sub(r"\x1b\[[0-9;]*m", "", pub_log.read_text(encoding="utf-8", errors="replace")[-4000:]) if pub_bytes else ""
            tdir = Path("/opt/synapsBINAURAL/tensors")
            tensors = []
            if tdir.is_dir():
                for tf in sorted(tdir.glob("*.json"))[-20:]:
                    try:
                        obj = json.loads(tf.read_text(encoding="utf-8"))
                        tensors.append({"name": tf.name, "shape": obj.get("shape", "")})
                    except Exception:
                        tensors.append({"name": tf.name, "shape": "err"})
            files = sorted(f.name for f in WAVES.glob("*") if f.is_file())[-40:] if WAVES.is_dir() else []
            lines = (["pg_err=" + pg_err_line.split("=", 1)[1]] if pg_err_line else []) + [
                f"dsp_8099={_port_open(8099)} brain_8777={_port_open(8777)}",
                "mail_releases=/srv/synapslabs/releases",
                "note=8777 antwortet ohne /v1/releases/ingest",
            ]
            self._json(200, {
                "ok": True,
                "port_8777_open": _port_open(8777),
                "pg_products": pg_products,
                "pg_assets": pg_assets,
                "publish_log_bytes": pub_bytes,
                "publish_log_tail": pub_tail,
                "tensors": tensors,
                "files": files,
                "lines": lines,
            })
            return
        elif path == "/api/publish_release":
            import subprocess as _sp, re as _re, datetime as _dt
            pkg = _re.sub(r"[^A-Za-z0-9._-]", "_", str((data or {}).get("package") or ""))
            if not pkg:
                self._send_json(400, {"ok": False, "error": "missing package"}); return
            script = Path("/opt/synapsBINAURAL/bin/publish_release.sh")
            if not script.exists():
                self._send_json(500, {"ok": False, "error": "publish_release.sh missing"}); return
            proc = _sp.Popen(["/bin/bash", str(script), pkg], stdout=_sp.PIPE, stderr=_sp.STDOUT, text=True)
            out_txt, _ = proc.communicate(timeout=180)
            try:
                Path("/tmp/synaps_job_status.json").write_text(json.dumps({"name": "publish:" + pkg, "ok": proc.returncode == 0, "rc": proc.returncode, "finished_at": _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "source": "publish"}), encoding="utf-8")
            except Exception:
                pass
            self._send_json(200 if proc.returncode == 0 else 500, {"ok": proc.returncode == 0, "rc": proc.returncode, "package": pkg, "output": (out_txt or "")[-4000:]}); return
        elif path == "/api/job_file":
            import re as _re
            jdir = Path("/opt/synapsBINAURAL/jobs")
            jdir.mkdir(parents=True, exist_ok=True)
            name = (qs.get("name") or [""])[0]
            if name:
                safe = _re.sub(r"[^A-Za-z0-9._-]", "_", Path(name).name)
                if not safe.endswith(".json"):
                    safe += ".json"
                fp = jdir / safe
                if not fp.exists():
                    self._send_json(404, {"ok": False, "error": "not found"})
                    return
                self._send_json(200, {"ok": True, "name": safe, "content": fp.read_text(encoding="utf-8")})
                return
            files = sorted([f.name for f in jdir.glob("*.json")])
            inc_arch = (qs.get("include_archive") or ["0"])[0] in ("1", "true", "yes")
            if inc_arch:
                try:
                    aout = _sp.check_output(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=3", "159.69.192.3", "ls -la /srv/synapslabs/releases/_archive 2>/dev/null || true"], text=True, timeout=6)
                    for line in aout.splitlines():
                        parts = line.split()
                        if len(parts) >= 6 and not line.startswith("total") and parts[-1] not in (".", ".."):
                            files.append({"name": "_archive/" + parts[-1], "size": parts[4], "mtime": " ".join(parts[5:7])[:16]})
                except Exception:
                    pass
            self._send_json(200, {"ok": True, "files": files})
            return
        elif path == "/api/mail_releases":
            pkgs = []
            try:
                out = subprocess.check_output(
                    ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=3", "root@159.69.192.3",
                     f"find {MAIL_RELEASE_DIR} -maxdepth 1 -type f \\( -name '*.zip' -o -name '*.json' \\) -printf '%s\t%T@\t%f\n' 2>/dev/null | sort -t$'\t' -k2,2nr"],
                    stderr=subprocess.DEVNULL,
                    text=True,
                )
                for line in out.splitlines():
                    parts = line.split("\t", 2)
                    if len(parts) == 3:
                        pkgs.append({"size_bytes": int(parts[0] or 0), "mtime": float(parts[1] or 0), "name": parts[2]})
            except Exception:
                pass
            self._send_json(200, {"packages": pkgs, "dir": MAIL_RELEASE_DIR})
            return
        elif path == "/favicon.ico":
            svg = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64"><rect width="64" height="64" rx="14" fill="#070709"/><circle cx="32" cy="32" r="26" fill="none" stroke="#3b090e" stroke-width="1.5"/><path d="M6 34 C14 14, 22 54, 32 32 C42 10, 50 50, 58 30" fill="none" stroke="#ff2a3c" stroke-width="3.4" stroke-linecap="round"/><path d="M6 30 C14 50, 22 10, 32 32 C42 54, 50 14, 58 34" fill="none" stroke="#9e111e" stroke-width="2.6" stroke-linecap="round" opacity="0.9"/><circle cx="32" cy="32" r="4.2" fill="#ff3b4a"/></svg>'.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "image/svg+xml; charset=utf-8")
            self.send_header("Cache-Control", "public, max-age=86400")
            self.send_header("Content-Length", str(len(svg)))
            self.end_headers()
            self.wfile.write(svg)
            return
        elif path == "/api/status":
            profs = sorted(p.name for p in PROFILES.glob("*.json") if not p.name.endswith(".job.json"))
            JOBS.mkdir(parents=True, exist_ok=True)
            jobs = sorted({p.name for p in JOBS.glob("*.json")} | {p.name for p in PROFILES.glob("*.job.json")})
            files = sorted(f"{p.name} ({p.stat().st_size//1024} KB)" for p in WAVES.glob("*") if p.is_file())
            with LOCK:
                payload = {**STATE, "log": STATE["last_log"], "profiles": profs, "jobs": jobs, "files": files}
            self._json(200, payload)
        elif path == "/api/modules":
            force = qs.get("refresh", [""])[0] in ("1", "true", "yes")
            atmo_mods = []
            fx_mods = []
            all_count = 0
            err_msg = None
            try:
                import sys as _sys
                _here = str(Path(__file__).resolve().parent)
                if _here not in _sys.path:
                    _sys.path.insert(0, _here)
                from synaps_contracts import get_contracts, split_contracts
                contracts = get_contracts(force_refresh=force)
                all_count = len(contracts)
                atmo_mods, fx_mods = split_contracts(contracts)
            except Exception as exc:
                err_msg = f"{type(exc).__name__}: {exc}"
                try:
                    base_list = list_modules()
                except Exception:
                    base_list = []
                all_count = len(base_list)
                atmo_mods = _filter_binaural_modules(base_list) if "_filter_binaural_modules" in globals() else base_list
                fx_mods = []

            for _m in atmo_mods:
                if isinstance(_m, dict) and "fx_role" not in _m:
                    _m["fx_role"] = "synth"
            for _m in fx_mods:
                if isinstance(_m, dict) and "fx_role" not in _m:
                    _name = str(_m.get("name") or _m.get("id") or "")
                    _m["fx_role"] = classify_fx_role(_name, True)
            payload = {
                "modules": atmo_mods,
                "fx_modules": fx_mods,
                "all_count": all_count,
            }
            if err_msg:
                payload["contracts_error"] = err_msg

            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        elif path == "/api/profile":
            name = Path(qs.get("name", [""])[0]).name; p = PROFILES / name
            if not p.is_file(): self._json(404, {"error":"Profil nicht gefunden"}); return
            try:
                self._json(200, json.loads(p.read_text(encoding="utf-8")))
            except Exception as e:
                self._json(500, {"error": f"Profil defekt ({name}): {e}"}); return
        elif path == "/api/job":
            if qs.get("list", [""])[0] in ("1", "true", "yes"):
                JOBS.mkdir(parents=True, exist_ok=True)
                files = sorted(
                    [f.name for f in JOBS.iterdir() if f.is_file() and f.suffix == ".json"],
                    reverse=True,
                )
                self._json(200, {"jobs": files}); return
            name = Path(qs.get("name", [""])[0]).name
            p = JOBS / name
            if not p.is_file(): p = PROFILES / name
            if not p.is_file(): self._json(404, {"error":"Job-File nicht gefunden"}); return
            try:
                self._json(200, json.loads(p.read_text(encoding="utf-8")))
            except Exception as e:
                self._json(500, {"error": f"Job-File defekt ({name}): {e}"}); return
        elif path == "/api/inspect":
            self._json(200, inspect_so(qs.get("path", [""])[0]))
        elif path == "/api/render_status":
            self._json(200, {"ok": True, "status": "idle"}); return
        elif path == "/api/publish/status":
            self._json(200, {"ok": True, "status": "idle"}); return
        else:
            if not (self.command == "GET" and self.path == "/"): print(f"[404] {self.command} {self.path}", flush=True)
            self.send_response(404); self.end_headers()

    def do_POST(self):
        path = urlparse(self.path).path
        ln = int(self.headers.get("Content-Length") or "0")
        raw = self.rfile.read(ln) if ln > 0 else b""
        try:
            data = json.loads(raw.decode("utf-8")) if raw.strip() else {}
        except Exception:
            data = {}
        if not isinstance(data, dict):
            data = {}
        self._cached_body = data
        if path == "/api/job":
            name = Path(str(data.get("name", ""))).name
            job = data.get("job")
            if not name.endswith(".json") or not isinstance(job, dict):
                self._json(400, {"error": "Ungültiges Job-File"})
                return
            JOBS.mkdir(parents=True, exist_ok=True)
            (JOBS / name).write_text(
                json.dumps(job, indent=2, ensure_ascii=False) + "\n",
                encoding="utf-8",
            )
            self._json(200, {"saved": name})
            return
        if path == "/api/publish_release":
            import subprocess as _sp, re as _re
            payload = data if isinstance(data, dict) else {}
            pkg = _re.sub(r"[^A-Za-z0-9._-]", "_", str(payload.get("package") or ""))
            if not pkg:
                self._send_json(400, {"ok": False, "error": "missing package"})
                return
            script = Path("/opt/synapsBINAURAL/bin/publish_release.sh")
            if not script.exists():
                self._send_json(500, {"ok": False, "error": f"script missing: {script}"})
                return
            try:
                log_fp = Path("/tmp/synaps_publish.log")
                with log_fp.open("a", encoding="utf-8") as lf:
                    lf.write(f"\n=== PUBLISH {pkg} ===\n")
                    lf.flush()
                    proc = _sp.Popen(["/bin/bash", str(script), pkg], stdout=lf, stderr=_sp.STDOUT, start_new_session=True)
                self._send_json(202, {"ok": True, "queued": True, "pid": proc.pid, "package": pkg, "log": str(log_fp)})
            except Exception as e:
                self._send_json(500, {"ok": False, "error": str(e), "package": pkg})
            return
        if path == "/api/jobs/generate":
            body = data if isinstance(data, dict) else {}
            mood = str(body.get("mood") or "theta_drift")
            duration_s = int(body.get("duration_s") or 3600)
            raw_seed = body.get("seed")
            seed = int(raw_seed) if str(raw_seed or "").strip().isdigit() else None
            req_mods = body.get('modules') if isinstance(body.get('modules'), list) else None
            job = build_coherent_job(mood=mood, duration_s=duration_s, seed=seed, modules=req_mods)
            jdir = _jobs_dir()
            fname = f"{job['render_id']}.job.json"
            wrapped = {"id": job["render_id"], "title": job["title"], "config": job}
            (jdir / fname).write_text(json.dumps(wrapped, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            if not isinstance(job.get("modules"), list) or not job["modules"]:
                job["modules"] = [
                    {"kind": "dsp", "module": "biorhythm", "gain_db": -15.0, "pan": -0.17, "mod_depth": 0.35, "mod_rate": 0.04, "smooth_s": 90, "seed_offset": 101},
                    {"kind": "dsp", "module": "spektral_streuung", "gain_db": -16.5, "pan": 0.35, "mod_depth": 0.3, "mod_rate": 0.03, "smooth_s": 100, "seed_offset": 202},
                    {"kind": "fx", "module": "tape_dub_echo", "wet": 0.35, "smooth_s": 110},
                    {"kind": "dsp", "module": "magnetband", "gain_db": -12.5, "pan": 0.08, "mod_depth": 0.2, "mod_rate": 0.035, "smooth_s": 120, "seed_offset": 303},
                ]
            self._send_json(200, {"ok": True, "filename": fname, "job": job})
            return
        elif path == "/api/rack_tensors":
            import time
            payload = getattr(self, "_cached_body", None)
            if not isinstance(payload, dict):
                try:
                    payload = self._read_json() if hasattr(self, "_read_json") else {}
                except Exception:
                    payload = {}
            if not isinstance(payload, dict):
                payload = {}
            tdir = Path("/opt/synapsBINAURAL/tensors")
            tdir.mkdir(parents=True, exist_ok=True)
            seed = payload.get("seed", 42091)
            mood = str(payload.get("mood") or "deep")
            stamp = time.strftime("%Y%m%d_%H%M%S", time.gmtime())
            fname = f"rack_tensor_{seed}_{stamp}.json"
            record = {"seed": seed, "mood": mood, "created_utc": stamp, "job": payload.get("job") or {}}
            try:
                (tdir / fname).write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
            except Exception:
                fname = ""
            body = {"ok": True, "route": "/api/rack_tensors", "file": fname, "seed": seed, "mood": mood}
            if hasattr(self, "_json"):
                self._json(200, body)
            else:
                self._send_json(200, body)
            return
        elif path == "/api/rack_realtime":
            body = getattr(self, "_cached_body", None) if isinstance(getattr(self, "_cached_body", None), dict) else self._read_json()
            rt_dir = Path("/opt/synapsBINAURAL/runtime")
            rt_dir.mkdir(parents=True, exist_ok=True)
            snap = rt_dir / "realtime_override.json"
            snap.write_text(json.dumps(body, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            resp = {"ok": True, "saved": str(snap)}
            if isinstance(body, dict) and body.get("action") == "save_preset":
                try:
                    import re as _re, time as _t
                    pdir = rt_dir / "presets"
                    pdir.mkdir(parents=True, exist_ok=True)
                    mname = _re.sub(r"[^A-Za-z0-9_-]", "_", str(body.get("module") or "module"))
                    pfile = pdir / f"{mname}_{int(_t.time())}.json"
                    pfile.write_text(json.dumps(body, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
                    resp["preset"] = str(pfile)
                except Exception as _pe:
                    resp["ok"] = False
                    resp["preset_error"] = str(_pe)
            self._send_json(200, resp)
            return
        elif path == "/api/publish":
            import re as re
            body = getattr(self, "_cached_body", None) if isinstance(getattr(self, "_cached_body", None), dict) else self._read_json()
            rid = re.sub(r"[^A-Za-z0-9_-]", "", str(body.get("release_id") or ""))
            mode = str(body.get("mode") or "free")
            if mode not in ("free", "paid", "draft"): mode = "free"
            price_cents = int(body.get("price_cents") or 0)
            title = str(body.get("title") or rid).replace('"', '').strip()
            if not rid or not PUBLISH_BIN.is_file():
                self._send_json(400, {"ok": False, "message": "Ungültige release_id oder publish_release.sh fehlt"}); return
            log_f = open("/tmp/synaps_publish.log", "a", encoding="utf-8")
            log_f.write(f"\n--- PUBLISH {rid} mode={mode} price={price_cents} title={title} ---\n")
            log_f.flush()
            subprocess.Popen([str(PUBLISH_BIN), rid, mode, str(price_cents), title], stdout=log_f, stderr=log_f, start_new_session=True)
            log_f.close()
            self._send_json(200, {"ok": True, "message": f"Sync gestartet: {rid}"}); return
        if path == "/api/outputs/delete_unsynced":
            try:
                cached = getattr(self, "_cached_body", None)
                if isinstance(cached, dict):
                    payload = cached
                else:
                    length = int(self.headers.get("Content-Length", "0"))
                    raw = self.rfile.read(length) if length > 0 else b"{}"
                    payload = json.loads(raw.decode("utf-8") or "{}")
            except Exception as e:
                return self._send_json(400, {"ok": False, "error": f"bad json: {e}"})
            names = payload.get("names")
            if not isinstance(names, list) or not names:
                return self._send_json(400, {"ok": False, "error": "names list required"})
            waves_root = WAVES.resolve()
            deleted, skipped = [], []
            for name in names:
                if not isinstance(name, str) or not name or "/" in name or "\\" in name:
                    skipped.append({"name": name, "reason": "invalid_name"})
                    continue
                target = (waves_root / name).resolve()
                if waves_root not in target.parents or not target.is_file():
                    skipped.append({"name": name, "reason": "outside_waves_or_missing"})
                    continue
                try:
                    target.unlink()
                    deleted.append(name)
                except Exception as e:
                    skipped.append({"name": name, "reason": str(e)})
            return self._send_json(200, {"ok": True, "deleted": deleted, "skipped": skipped})
        if path == "/api/outputs/delete":
            body = self._read_json()
            name = Path(str(body.get("name") or "")).name
            target = (WAVES / name).resolve()
            if not name or not str(target).startswith(str(WAVES.resolve()) + "/") or not target.is_file():
                self._send_json(404, {"ok": False, "message": "Datei nicht gefunden"}); return
            target.unlink()
            self._send_json(200, {"ok": True, "message": f"Gelöscht: {name}"}); return
        if path == "/api/render":
            body = getattr(self, "_cached_body", None) or {}
            dur = int(body.get("duration") or body.get("duration_sec") or body.get("duration_s") or 180)
            sync = bool(body.get("sync", False))
            jname = Path(str(body.get("job_name") or body.get("job") or "")).name
            prof = str(body.get("profile") or "").strip()
            cfg_path = ""
            job_dirs = [JOBS]
            if "_jobs_dir" in globals():
                try:
                    jd = Path(_jobs_dir())
                    if jd not in job_dirs:
                        job_dirs.insert(0, jd)
                except Exception:
                    pass
            if jname:
                cand_job = next((d / jname for d in job_dirs if (d / jname).is_file()), None)
                cand_prof = PROFILES / jname
                if cand_job is not None:
                    try:
                        raw = json.loads(cand_job.read_text(encoding="utf-8"))
                    except Exception as _je:
                        self._json(400, {"ok": False, "error": f"Ungültiges Job-JSON in {cand_job.name}: {_je}"}); return
                    raw_cfg = raw.get("config") if isinstance(raw, dict) and isinstance(raw.get("config"), dict) else raw
                    cfg = dict(raw_cfg) if isinstance(raw_cfg, dict) else {}
                    rid = str(cfg.get("id") or cfg.get("render_id") or raw.get("id") or Path(jname).stem).strip()
                    if rid:
                        cfg["id"] = rid
                    PROFILES.mkdir(parents=True, exist_ok=True)
                    job_stem = jname
                    for _suf in (".job.json", ".json"):
                        if job_stem.endswith(_suf):
                            job_stem = job_stem[:-len(_suf)]
                            break
                    if isinstance(cfg, dict) and job_stem:
                        cfg["id"] = job_stem
                        cfg["render_id"] = job_stem
                    mirror = PROFILES / f"_job_{jname}"
                    mirror.write_text(json.dumps(cfg, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
                    cfg_path = str(mirror)
                elif cand_prof.is_file():
                    cfg_path = str(cand_prof)
            if not cfg_path and prof:
                cand = PROFILES / Path(prof).name
                if cand.is_file():
                    cfg_path = str(cand)
            if not cfg_path:
                self._send_json(400, {"ok": False, "message": f"Kein gültiges Profil oder Job-File gefunden (job={jname!r}, profile={prof!r})"}); return
            start_render(cfg_path, dur, sync)
            self._send_json(202, {"queued": True, "profile": cfg_path, "duration": dur, "sync": sync}); return
        elif path == "/api/profile":
            name = Path(str(data.get("name",""))).name; cfg = data.get("config")
            if not name.endswith(".json") or not isinstance(cfg, dict):
                self._json(400, {"error":"Ungültiges Profil"}); return
            PROFILES.mkdir(parents=True, exist_ok=True)
            (PROFILES / name).write_text(json.dumps(cfg, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            self._json(200, {"saved": name})
        elif path == "/api/job_file":
            import re as _re
            jdir = Path("/opt/synapsBINAURAL/jobs")
            jdir.mkdir(parents=True, exist_ok=True)
            try:
                payload = json.loads((raw or b"{}").decode("utf-8"))
            except Exception:
                self._json(400, {"ok": False, "error": "Ungültiges JSON"}); return
            action = str(payload.get("action") or "save").strip().lower()
            name = str(payload.get("name") or "").strip()
            safe = _re.sub(r"[^A-Za-z0-9._-]", "_", Path(name).name) if name else ""
            if not safe:
                self._json(400, {"ok": False, "error": "Dateiname fehlt"}); return
            if not safe.endswith(".json"):
                safe += ".json"
            target = (jdir / safe).resolve()
            if not str(target).startswith(str(jdir.resolve()) + "/"):
                self._json(400, {"ok": False, "error": "Ungültiger Pfad"}); return
            if action == "save":
                content = payload.get("content", "")
                if not isinstance(content, str):
                    content = json.dumps(content, indent=2, ensure_ascii=False)
                stripped = content.strip()
                if len(stripped) < 2:
                    self._json(400, {"ok": False, "error": "Leerer Job-Inhalt wird nicht gespeichert"}); return
                try:
                    json.loads(stripped)
                except Exception as _je:
                    self._json(400, {"ok": False, "error": f"Ungültiges Job-JSON: {_je}"}); return
                target.write_text(content if content.endswith("\n") else content + "\n", encoding="utf-8")
                self._json(200, {"ok": True, "saved": safe}); return
            elif action == "rename":
                new_name = str(payload.get("new_name") or "").strip()
                new_safe = _re.sub(r"[^A-Za-z0-9._-]", "_", Path(new_name).name) if new_name else ""
                if not new_safe:
                    self._json(400, {"ok": False, "error": "Neuer Dateiname fehlt"}); return
                if not new_safe.endswith(".json"):
                    new_safe += ".json"
                new_target = (jdir / new_safe).resolve()
                if not str(new_target).startswith(str(jdir.resolve()) + "/"):
                    self._json(400, {"ok": False, "error": "Ungültiger Zielpfad"}); return
                if not target.is_file():
                    self._json(404, {"ok": False, "error": "Quelldatei nicht gefunden"}); return
                target.rename(new_target)
                self._json(200, {"ok": True, "renamed": new_safe}); return
            self._json(400, {"ok": False, "error": f"Unbekannte Aktion: {action}"}); return
        else:
            if not (self.command == "GET" and self.path == "/"): print(f"[404] {self.command} {self.path}", flush=True)
            self.send_response(404); self.end_headers()


    def handle(self):
        try:
            super().handle()
        except (BrokenPipeError, ConnectionResetError):
            pass

    def log_message(self, *args): pass




import math
import hashlib

def _jobs_dir():
    for cand in (globals().get("JOBS"), globals().get("JOB_DIR"), ROOT / "jobs"):
        if isinstance(cand, Path):
            cand.mkdir(parents=True, exist_ok=True)
            return cand
    d = ROOT / "jobs"
    d.mkdir(parents=True, exist_ok=True)
    return d

def _seed_unit(seed: int, tag: str) -> float:
    h = hashlib.sha256(f"{seed}:{tag}".encode("utf-8")).digest()
    return int.from_bytes(h[:8], "big") / float(1 << 64)

def _clamp(v, lo, hi):
    return max(lo, min(hi, v))

def build_coherent_job(mood: str = "theta_drift", duration_s: int = 3600, seed: int | None = None, modules: list | None = None) -> dict:
    try:
        from job_generator_v2 import pass4_validate_and_assemble
    except ImportError:
        import sys
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        from job_generator_v2 import pass4_validate_and_assemble
    return pass4_validate_and_assemble(mood=mood, duration_s=duration_s, seed=seed, base_modules=modules)


if __name__ == "__main__":
    host = os.environ.get("SYNAPS_BINAURAL_HOST", "0.0.0.0")
    port = 8096
    print(f"synaps-binaural webadmin on http://{host}:{port}")
    ThreadingHTTPServer((host, port), Handler).serve_forever()



