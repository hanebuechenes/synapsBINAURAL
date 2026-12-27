#include <algorithm>
#include <array>
#include <cmath>
#include <cstdint>
#include <cstdlib>
#include <dlfcn.h>
#include <filesystem>
#include <fstream>
#include <iomanip>
#include <iostream>
#include <limits>
#include <map>
#include <memory>
#include <optional>
#include <sstream>
#include <string>
#include <vector>

#include "synaps_dsp.h"

namespace fs = std::filesystem;
namespace {
constexpr double kPi = 3.14159265358979323846;

using SynapsGetApiFn = const synaps_dsp_api_t* (*)();

struct RampPoint { double t_sec = 0.0; double beat_hz = 10.0; std::string curve = "cosine"; };
struct FxSlotCfg {
  std::string path;
  double wet = 0.65;
  double mod_depth = 0.30;
  double mod_rate_hz = 0.03;
  bool smart_morph = true;
  double morph_smooth_sec = 50.0;
  uint64_t morph_seed_offset = 0;
  std::map<std::string, double> param_overrides;
};
struct BinauralMorphCfg {
  bool enabled = false;
  double depth = 0.25;          // 0..1 (sinnvoll: 0.15..0.45)
  double smooth_sec = 120.0;    // Glättung über die Tracklänge
  double ramp_blend = 0.25;     // Anteil des Morphs auf beat_hz
  double beat_min_hz = 2.0;     // Delta/Theta-Untergrenze
  double beat_max_hz = 18.0;    // Alpha/Low-Beta-Obergrenze
  double base_min_hz = 120.0;
  double base_max_hz = 240.0;
  double drift_max_hz = 8.0;
  uint64_t seed_offset = 777;
};
struct AtmoSource {
  std::string type = "wav_loop";
  std::string path;
  double gain_db = -16.0;
  double pan = 0.0;
  double mod_depth = 0.35;
  double mod_rate_hz = 0.04;
  bool smart_morph = false;
  double morph_smooth_sec = 45.0;
  uint64_t morph_seed_offset = 0;
  std::map<std::string, double> param_overrides;
  std::vector<FxSlotCfg> fx_chain;
};
struct RenderConfig {
  std::string id = "bnr_local_01", title = "synapsLABS Binaural Render";
  uint64_t seed = 42091; double duration_sec = 1800.0; uint32_t sample_rate = 48000;
  double base_hz = 185.0, drift_hz = 6.0, drift_period_sec = 240.0; bool dc_block = true;
  BinauralMorphCfg binaural_morph;
  std::vector<RampPoint> beat_ramp; std::vector<AtmoSource> atmo_sources;
  std::vector<FxSlotCfg> master_fx;
  double binaural_gain_db = -19.5, target_lufs = -16.0, true_peak_db = -1.0, fade_in_sec = 12.0, fade_out_sec = 18.0;
  bool duck_binaural_on_peaks = true, register_render = false; std::string brain_url;
};
struct CliArgs {
  std::string config_path, recipe_id, brain_url = "http://127.0.0.1:8080", out_dir = "./out", move_to;
  uint32_t sample_rate_override = 0; double duration_override = 0.0, lufs_override = std::numeric_limits<double>::quiet_NaN(), preview_sec = 60.0;
  bool dry_run = false, emit_manifest = true, convert_flac = false, keep_wav = false;
};

std::optional<double> ext_d(const std::string& j, const std::string& k) {
  auto p = j.find("\"" + k + "\""); if (p == std::string::npos) return std::nullopt;
  p = j.find(':', p + k.size() + 2); if (p == std::string::npos) return std::nullopt;
  char* e = nullptr; double v = std::strtod(j.c_str() + p + 1, &e);
  return (e == j.c_str() + p + 1) ? std::nullopt : std::optional<double>(v);
}
std::optional<std::string> ext_s(const std::string& j, const std::string& k) {
  auto p = j.find("\"" + k + "\""); if (p == std::string::npos) return std::nullopt;
  p = j.find(':', p + k.size() + 2); p = j.find('"', p + 1); auto q = j.find('"', p + 1);
  return (p == std::string::npos || q == std::string::npos) ? std::nullopt : std::optional<std::string>(j.substr(p + 1, q - p - 1));
}
bool ext_b(const std::string& j, const std::string& k, bool d) {
  auto p = j.find("\"" + k + "\""); if (p == std::string::npos) return d;
  std::string t = j.substr(p, 48);
  if (t.find("true") != std::string::npos) return true;
  if (t.find("false") != std::string::npos) return false;
  return d;
}
BinauralMorphCfg parse_binaural_morph(const std::string& j) {
  BinauralMorphCfg bm;
  auto k = j.find("\"binaural_morph\""); if (k == std::string::npos) return bm;
  auto lb = j.find('{', k); if (lb == std::string::npos) return bm;
  auto rb = j.find('}', lb); if (rb == std::string::npos) return bm;
  std::string o = j.substr(lb, rb - lb + 1);
  bm.enabled = ext_b(o, "enabled", false);
  bm.depth = std::clamp(ext_d(o, "depth").value_or(0.25), 0.0, 1.0);
  bm.smooth_sec = std::clamp(ext_d(o, "smooth_sec").value_or(120.0), 15.0, 1800.0);
  bm.ramp_blend = std::clamp(ext_d(o, "ramp_blend").value_or(0.25), 0.0, 0.75);
  bm.beat_min_hz = std::clamp(ext_d(o, "beat_min_hz").value_or(2.0), 1.0, 35.0);
  bm.beat_max_hz = std::clamp(ext_d(o, "beat_max_hz").value_or(18.0), bm.beat_min_hz + 0.5, 40.0);
  bm.base_min_hz = std::clamp(ext_d(o, "base_min_hz").value_or(120.0), 80.0, 240.0);
  bm.base_max_hz = std::clamp(ext_d(o, "base_max_hz").value_or(240.0), bm.base_min_hz + 10.0, 360.0);
  bm.drift_max_hz = std::clamp(ext_d(o, "drift_max_hz").value_or(8.0), 0.0, 15.0);
  if (auto v = ext_d(o, "seed_offset")) bm.seed_offset = static_cast<uint64_t>(std::max(0.0, *v));
  return bm;
}
std::map<std::string, double> parse_overrides(const std::string& o) {
  std::map<std::string, double> out;
  auto k = o.find("\"param_overrides\""); if (k == std::string::npos) return out;
  auto lb = o.find('{', k), rb = o.find('}', lb);
  if (lb == std::string::npos || rb == std::string::npos) return out;
  std::string body = o.substr(lb + 1, rb - lb - 1);
  size_t pos = 0;
  while (pos < body.size()) {
    auto q1 = body.find('"', pos); if (q1 == std::string::npos) break;
    auto q2 = body.find('"', q1 + 1); if (q2 == std::string::npos) break;
    std::string key = body.substr(q1 + 1, q2 - q1 - 1);
    auto col = body.find(':', q2); if (col == std::string::npos) break;
    char* e = nullptr; double val = std::strtod(body.c_str() + col + 1, &e);
    if (e != body.c_str() + col + 1) out[key] = val;
    auto cm = body.find(',', col);
    if (cm == std::string::npos) break;
    pos = cm + 1;
  }
  return out;
}
std::vector<FxSlotCfg> parse_fx_array_from(const std::string& scope, const std::string& key) {
  std::vector<FxSlotCfg> out;
  auto k = scope.find("\"" + key + "\""); if (k == std::string::npos) return out;
  auto lb = scope.find('[', k); if (lb == std::string::npos) return out;
  int depth = 0; size_t rb = std::string::npos;
  for (size_t i = lb; i < scope.size(); ++i) {
    if (scope[i] == '[') ++depth;
    else if (scope[i] == ']') { --depth; if (depth == 0) { rb = i; break; } }
  }
  if (rb == std::string::npos) return out;
  std::string arr = scope.substr(lb + 1, rb - lb - 1);
  size_t pos = 0;
  while (pos < arr.size()) {
    auto ob = arr.find('{', pos); if (ob == std::string::npos) break;
    int bdepth = 0; size_t cb = std::string::npos;
    for (size_t i = ob; i < arr.size(); ++i) {
      if (arr[i] == '{') ++bdepth;
      else if (arr[i] == '}') { --bdepth; if (bdepth == 0) { cb = i; break; } }
    }
    if (cb == std::string::npos) break;
    std::string o = arr.substr(ob, cb - ob + 1);
    FxSlotCfg fx;
    fx.path = ext_s(o, "path").value_or("");
    fx.wet = std::clamp(ext_d(o, "wet").value_or(0.65), 0.0, 1.0);
    fx.mod_depth = std::clamp(ext_d(o, "mod_depth").value_or(0.30), 0.0, 1.0);
    fx.mod_rate_hz = std::max(0.0001, ext_d(o, "mod_rate_hz").value_or(0.03));
    fx.smart_morph = ext_b(o, "smart_morph", true);
    fx.morph_smooth_sec = std::max(2.0, ext_d(o, "morph_smooth_sec").value_or(50.0));
    if (auto v = ext_d(o, "morph_seed_offset")) fx.morph_seed_offset = static_cast<uint64_t>(std::max(0.0, *v));
    fx.param_overrides = parse_overrides(o);
    if (!fx.path.empty()) out.push_back(fx);
    pos = cb + 1;
  }
  return out;
}
std::vector<RampPoint> parse_ramp(const std::string& j) {
  std::vector<RampPoint> r; auto k = j.find("\"beat_ramp\""); if (k == std::string::npos) return r;
  auto lb = j.find('[', k), rb = j.find(']', lb); if (lb == std::string::npos || rb == std::string::npos) return r;
  std::string a = j.substr(lb + 1, rb - lb - 1); size_t pos = 0;
  while (pos < a.size()) {
    auto ob = a.find('{', pos), cb = a.find('}', ob); if (ob == std::string::npos || cb == std::string::npos) break;
    std::string o = a.substr(ob, cb - ob + 1);
    r.push_back({ext_d(o, "t_sec").value_or(0.0), ext_d(o, "beat_hz").value_or(10.0), ext_s(o, "curve").value_or("cosine")});
    pos = cb + 1;
  }
  return r;
}
std::vector<AtmoSource> parse_atmo(const std::string& j) {
  std::vector<AtmoSource> r; auto k = j.find("\"atmosphere\""); if (k == std::string::npos) return r;
  auto s = j.find("\"sources\"", k); if (s == std::string::npos) return r;
  auto lb = j.find('[', s); if (lb == std::string::npos) return r;
  int depth = 0; size_t rb = std::string::npos;
  for (size_t i = lb; i < j.size(); ++i) {
    if (j[i] == '[') ++depth;
    else if (j[i] == ']') { --depth; if (depth == 0) { rb = i; break; } }
  }
  if (rb == std::string::npos) return r;
  std::string a = j.substr(lb + 1, rb - lb - 1); size_t pos = 0;
  while (pos < a.size()) {
    auto ob = a.find('{', pos); if (ob == std::string::npos) break;
    int bdepth = 0; size_t cb = std::string::npos;
    for (size_t i = ob; i < a.size(); ++i) {
      if (a[i] == '{') ++bdepth;
      else if (a[i] == '}') { --bdepth; if (bdepth == 0) { cb = i; break; } }
    }
    if (cb == std::string::npos) break;
    std::string o = a.substr(ob, cb - ob + 1);
    AtmoSource src;
    src.type = ext_s(o, "type").value_or("wav_loop");
    src.path = ext_s(o, "path").value_or("");
    src.gain_db = ext_d(o, "gain_db").value_or(-16.0);
    src.pan = ext_d(o, "pan").value_or(0.0);
    src.mod_depth = std::clamp(ext_d(o, "mod_depth").value_or(0.35), 0.0, 1.0);
    src.mod_rate_hz = std::max(0.0001, ext_d(o, "mod_rate_hz").value_or(0.04));
    src.smart_morph = ext_b(o, "smart_morph", false);
    src.morph_smooth_sec = std::max(2.0, ext_d(o, "morph_smooth_sec").value_or(45.0));
    if (auto v = ext_d(o, "morph_seed_offset")) src.morph_seed_offset = static_cast<uint64_t>(std::max(0.0, *v));
    src.param_overrides = parse_overrides(o);
    src.fx_chain = parse_fx_array_from(o, "fx_chain");
    r.push_back(src);
    pos = cb + 1;
  }
  return r;
}
RenderConfig load_cfg(const std::string& p) {
  std::ifstream ifs(p); if (!ifs) throw std::runtime_error("Config fehlt: " + p);
  std::ostringstream ss; ss << ifs.rdbuf(); std::string j = ss.str();
  RenderConfig c;
  c.id = ext_s(j, "id").value_or(c.id); c.title = ext_s(j, "title").value_or(c.title);
  if (auto v = ext_d(j, "seed")) c.seed = static_cast<uint64_t>(*v);
  c.duration_sec = ext_d(j, "duration_sec").value_or(c.duration_sec);
  if (auto v = ext_d(j, "sample_rate")) c.sample_rate = static_cast<uint32_t>(*v);
  c.base_hz = ext_d(j, "base_hz").value_or(c.base_hz); c.drift_hz = ext_d(j, "drift_hz").value_or(c.drift_hz);
  c.drift_period_sec = ext_d(j, "drift_period_sec").value_or(c.drift_period_sec);
  c.dc_block = ext_b(j, "dc_block", c.dc_block);
  c.binaural_morph = parse_binaural_morph(j);
  c.beat_ramp = parse_ramp(j);
  if (c.beat_ramp.empty()) c.beat_ramp = {{0.0, 14.0, "cosine"}, {c.duration_sec, 6.0, "cosine"}};
  c.atmo_sources = parse_atmo(j);
  c.master_fx = parse_fx_array_from(j, "master_fx");
  c.binaural_gain_db = ext_d(j, "binaural_gain_db").value_or(c.binaural_gain_db);
  c.target_lufs = ext_d(j, "target_lufs").value_or(c.target_lufs);
  c.true_peak_db = ext_d(j, "true_peak_db").value_or(c.true_peak_db);
  c.fade_in_sec = ext_d(j, "fade_in_sec").value_or(c.fade_in_sec);
  c.fade_out_sec = ext_d(j, "fade_out_sec").value_or(c.fade_out_sec);
  c.duck_binaural_on_peaks = ext_b(j, "duck_binaural_on_peaks", c.duck_binaural_on_peaks);
  c.brain_url = ext_s(j, "brain_url").value_or(""); c.register_render = ext_b(j, "register_render", false);
  return c;
}
double eval_ramp(const std::vector<RampPoint>& r, double t) {
  if (r.empty()) return 10.0;
  if (t <= r.front().t_sec) return r.front().beat_hz;
  if (t >= r.back().t_sec) return r.back().beat_hz;
  for (size_t i = 0; i + 1 < r.size(); ++i) {
    if (t >= r[i].t_sec && t <= r[i + 1].t_sec) {
      double u = (t - r[i].t_sec) / std::max(1e-9, r[i + 1].t_sec - r[i].t_sec);
      double a = (r[i + 1].curve == "linear") ? u : 0.5 * (1.0 - std::cos(kPi * u));
      return r[i].beat_hz + (r[i + 1].beat_hz - r[i].beat_hz) * a;
    }
  }
  return r.back().beat_hz;
}
struct DcBlocker { double x1 = 0.0, y1 = 0.0; double proc(double x) { double y = x - x1 + 0.9995 * y1; x1 = x; y1 = y; return y; } };
struct StereoBuf { uint32_t sr = 48000; std::vector<float> L, R; };
std::optional<StereoBuf> load_wav(const std::string& p) {
  std::ifstream f(p, std::ios::binary); if (!f) return std::nullopt;
  char r[4], w[4]; uint32_t sz; f.read(r, 4); f.read(reinterpret_cast<char*>(&sz), 4); f.read(w, 4);
  if (std::string(r, 4) != "RIFF" || std::string(w, 4) != "WAVE") return std::nullopt;
  uint16_t fmt = 0, ch = 0, bits = 0; uint32_t sr = 48000; std::vector<uint8_t> pcm;
  while (f) {
    char id[4]; uint32_t csz = 0; if (!f.read(id, 4) || !f.read(reinterpret_cast<char*>(&csz), 4)) break;
    std::string tag(id, 4);
    if (tag == "fmt ") {
      f.read(reinterpret_cast<char*>(&fmt), 2); f.read(reinterpret_cast<char*>(&ch), 2); f.read(reinterpret_cast<char*>(&sr), 4);
      f.seekg(6, std::ios::cur); f.read(reinterpret_cast<char*>(&bits), 2);
      if (csz > 16) f.seekg(csz - 16, std::ios::cur);
    } else if (tag == "data") { pcm.resize(csz); f.read(reinterpret_cast<char*>(pcm.data()), csz); break; }
    else f.seekg(csz, std::ios::cur);
  }
  if (fmt != 1 || bits != 16 || ch == 0 || pcm.empty()) return std::nullopt;
  size_t n = pcm.size() / (ch * 2); StereoBuf b{sr, std::vector<float>(n), std::vector<float>(n)};
  const auto* s = reinterpret_cast<const int16_t*>(pcm.data());
  for (size_t i = 0; i < n; ++i) { b.L[i] = s[i * ch] / 32768.0f; b.R[i] = (ch > 1 ? s[i * ch + 1] : s[i * ch]) / 32768.0f; }
  return b;
}

uint64_t splitmix64(uint64_t x) {
  x += 0x9e3779b97f4a7c15ULL;
  x = (x ^ (x >> 30)) * 0xbf58476d1ce4e5b9ULL;
  x = (x ^ (x >> 27)) * 0x94d049bb133111ebULL;
  return x ^ (x >> 31);
}
double hash_unit(uint64_t seed, uint64_t k) {
  return static_cast<double>(splitmix64(seed ^ (k * 0x517cc1b727220a95ULL)) & 0xFFFFFFFFULL) / 4294967296.0;
}
double smooth_noise_1d(double x, uint64_t seed) {
  double i0 = std::floor(x), f = x - i0, u = f * f * (3.0 - 2.0 * f);
  uint64_t idx = static_cast<uint64_t>(std::llround(i0));
  double a = hash_unit(seed, idx) * 2.0 - 1.0, b = hash_unit(seed, idx + 1) * 2.0 - 1.0;
  return a + (b - a) * u;
}

struct ModParam {
  uint32_t index = 0;
  synaps_dsp_param_info_t info{};
  uint64_t p_seed = 0;
  double phase = 0.0, rate_hz = 0.03, depth = 0.35, arc_start = 0.5, arc_end = 0.5;
  bool writable = true;
};

struct SynapsDspModule {
  void* lib = nullptr;
  const synaps_dsp_api_t* api = nullptr;
  synaps_dsp_instance_t* inst = nullptr;
  synaps_dsp_io_spec_t io{};
  std::vector<ModParam> params;
  bool smart_morph = false;
  double mod_depth = 0.35, mod_rate_hz = 0.035, morph_smooth_sec = 45.0, wet = 1.0;
  std::map<std::string, double> param_overrides;
  double gain = 1.0, pl = 0.707, pr = 0.707;
  ~SynapsDspModule() {
    if (api && api->destroy && inst) api->destroy(inst);
    if (lib) dlclose(lib);
  }
};

std::unique_ptr<SynapsDspModule> load_dsp_common(const std::string& path, uint32_t sr, uint32_t max_block,
                                                 uint64_t seed, uint64_t seed_offset, bool smart_morph,
                                                 double mod_depth, double mod_rate_hz, double morph_smooth_sec,
                                                 double wet, double gain_db, double pan,
                                                 const std::map<std::string, double>& overrides) {
  void* lib = dlopen(path.c_str(), RTLD_NOW);
  if (!lib) { std::cerr << "[WARN] dlopen: " << path << " -> " << dlerror() << "\n"; return nullptr; }
  auto get_api = reinterpret_cast<SynapsGetApiFn>(dlsym(lib, "synaps_dsp_get_api"));
  if (!get_api) { std::cerr << "[WARN] no api: " << path << "\n"; dlclose(lib); return nullptr; }
  const synaps_dsp_api_t* api = get_api();
  if (!api || api->abi_major != SYNAPS_DSP_ABI_VERSION_MAJOR || !api->create || !api->destroy || !api->process) {
    dlclose(lib); return nullptr;
  }
  synaps_dsp_instance_t* inst = nullptr;
  if (api->create(static_cast<double>(sr), max_block, &inst) != SYNAPS_DSP_OK || !inst) { dlclose(lib); return nullptr; }
  if (api->reset) api->reset(inst, seed ^ (seed_offset * 0x9e3779b97f4a7c15ULL));

  synaps_dsp_io_spec_t io{}; io.audio_inputs = 2; io.audio_outputs = 2; io.max_block_size = max_block;
  if (api->get_io_spec) api->get_io_spec(inst, &io);

  auto mod = std::make_unique<SynapsDspModule>();
  mod->lib = lib; mod->api = api; mod->inst = inst; mod->io = io;
  mod->smart_morph = smart_morph; mod->mod_depth = mod_depth; mod->mod_rate_hz = mod_rate_hz;
  mod->morph_smooth_sec = morph_smooth_sec; mod->wet = std::clamp(wet, 0.0, 1.0);
  mod->param_overrides = overrides;
  mod->gain = std::pow(10.0, gain_db / 20.0);
  double ang = (pan + 1.0) * 0.25 * kPi; mod->pl = std::cos(ang); mod->pr = std::sin(ang);

  uint64_t mod_seed = seed ^ (seed_offset * 0x9e3779b97f4a7c15ULL);
  if (api->get_param_count && api->get_param_info) {
    uint32_t cnt = api->get_param_count(inst);
    for (uint32_t i = 0; i < cnt; ++i) {
      synaps_dsp_param_info_t info{};
      if (api->get_param_info(inst, i, &info) != SYNAPS_DSP_OK) continue;
      ModParam mp; mp.index = i; mp.info = info;
      mp.writable = (info.flags & (SYNAPS_DSP_PARAM_READONLY | SYNAPS_DSP_PARAM_TRIGGER)) == 0 && (info.max_val > info.min_val);
      mp.p_seed = splitmix64(mod_seed ^ (static_cast<uint64_t>(i + 1) * 0x27d4eb2d165667c5ULL));
      mp.phase = hash_unit(mp.p_seed, 1) * 2.0 * kPi;
      mp.rate_hz = mod_rate_hz * (0.45 + 1.15 * hash_unit(mp.p_seed, 2));
      mp.depth = mod_depth;
      mp.arc_start = 0.25 + 0.50 * hash_unit(mp.p_seed, 3);
      mp.arc_end   = 0.20 + 0.55 * hash_unit(mp.p_seed, 4);
      mod->params.push_back(mp);
    }
  }
  return mod;
}

void modulate_module_params(SynapsDspModule& m, double t_sec, double progress,
                            double carrier_hz, double beat_norm, double drift_norm) {
  if (!m.api || !m.api->set_param) return;
  for (auto& p : m.params) {
    if (!p.writable) continue;
    std::string id(p.info.id);
    auto ov_it = m.param_overrides.find(id);
    if (ov_it != m.param_overrides.end() && !m.smart_morph) {
      double v = std::clamp(ov_it->second, static_cast<double>(p.info.min_val), static_cast<double>(p.info.max_val));
      m.api->set_param(m.inst, p.index, static_cast<float>(v));
      continue;
    }
    double val = p.info.default_val;
    if (m.smart_morph) {
      double macro = p.arc_start + (p.arc_end - p.arc_start) * (0.5 - 0.5 * std::cos(kPi * progress));
      double slow_n = smooth_noise_1d(t_sec / std::max(4.0, m.morph_smooth_sec), p.p_seed);
      double fast_lfo = std::sin(2.0 * kPi * p.rate_hz * t_sec + p.phase);
      double track_wave = std::sin(2.0 * kPi * progress * (1.0 + std::floor(hash_unit(p.p_seed, 7) * 3.0)) + p.phase);
      double u = std::clamp(macro + p.depth * (0.45 * slow_n + 0.25 * fast_lfo + 0.15 * track_wave + 0.15 * beat_norm), 0.05, 0.95);
      if (p.info.curve == SYNAPS_DSP_CURVE_LOG || p.info.curve == SYNAPS_DSP_CURVE_EXP) {
        double lo = std::max(1e-3, static_cast<double>(p.info.min_val));
        double hi = std::max(lo * 1.01, static_cast<double>(p.info.max_val));
        val = lo * std::pow(hi / lo, u);
      } else {
        val = p.info.min_val + u * (p.info.max_val - p.info.min_val);
      }
      if (id.find("feedback") != std::string::npos || id.find("reso") != std::string::npos) {
        val = std::min(val, static_cast<double>(p.info.min_val) + 0.65 * (p.info.max_val - p.info.min_val));
      }
      if (id == "level") val = std::clamp(val, 0.45, 0.88);
      if (ov_it != m.param_overrides.end()) {
        double bias = std::clamp(ov_it->second, static_cast<double>(p.info.min_val), static_cast<double>(p.info.max_val));
        val = 0.5 * (val + bias);
      }
    } else {
      double lfo = std::sin(2.0 * kPi * p.rate_hz * t_sec + p.phase);
      if (id == "world") val = std::clamp(std::floor(progress * 4.0), static_cast<double>(p.info.min_val), static_cast<double>(p.info.max_val));
      else if (id == "base_hz") val = std::clamp(carrier_hz * 0.5 + 10.0 * drift_norm * p.depth, static_cast<double>(p.info.min_val), static_cast<double>(p.info.max_val));
      else {
        double u = std::clamp(0.5 + 0.5 * p.depth * (0.65 * lfo + 0.25 * beat_norm + 0.10 * drift_norm), 0.0, 1.0);
        val = p.info.min_val + u * (p.info.max_val - p.info.min_val);
      }
    }
    if ((p.info.flags & SYNAPS_DSP_PARAM_INTEGER) != 0) val = std::round(val);
    else if (p.info.step_val > 1e-6f) val = p.info.min_val + std::round((val - p.info.min_val) / p.info.step_val) * p.info.step_val;
    val = std::clamp(val, static_cast<double>(p.info.min_val), static_cast<double>(p.info.max_val));
    m.api->set_param(m.inst, p.index, static_cast<float>(val));
  }
}

void process_dsp_chain(std::vector<std::unique_ptr<SynapsDspModule>>& chain,
                       std::vector<float>& bufL, std::vector<float>& bufR,
                       uint32_t sr, const RenderConfig& cfg, bool is_fx_insert) {
  constexpr uint32_t kBlock = 1024;
  size_t total = bufL.size();
  for (auto& m : chain) {
    if (!m) continue;
    uint32_t n_in = std::max<uint32_t>(1, m->io.audio_inputs);
    uint32_t n_out = std::max<uint32_t>(1, m->io.audio_outputs);
    std::vector<std::vector<float>> in_bufs(n_in, std::vector<float>(kBlock, 0.0f));
    std::vector<std::vector<float>> out_bufs(n_out, std::vector<float>(kBlock, 0.0f));
    std::vector<const float*> in_ptrs(n_in, nullptr);
    std::vector<float*> out_ptrs(n_out, nullptr);
    for (uint32_t c = 0; c < n_in; ++c) in_ptrs[c] = in_bufs[c].data();
    for (uint32_t c = 0; c < n_out; ++c) out_ptrs[c] = out_bufs[c].data();

    for (size_t off = 0; off < total; off += kBlock) {
      double t = static_cast<double>(off) / sr;
      double progress = std::clamp(t / std::max(1.0, cfg.duration_sec), 0.0, 1.0);
      double beat = eval_ramp(cfg.beat_ramp, t);
      double beat_norm = std::clamp((beat - 2.0) / 14.0, 0.0, 1.0) * 2.0 - 1.0;
      double drift_norm = (cfg.drift_period_sec > 0.0) ? std::sin(2.0 * kPi * t / cfg.drift_period_sec) : 0.0;
      double carrier_hz = std::max(60.0, cfg.base_hz + cfg.drift_hz * drift_norm);
      modulate_module_params(*m, t, progress, carrier_hz, beat_norm, drift_norm);

      uint32_t n = static_cast<uint32_t>(std::min<size_t>(kBlock, total - off));
      for (uint32_t c = 0; c < n_in; ++c) {
        for (uint32_t j = 0; j < n; ++j) {
          if (m->io.audio_inputs == 0) in_bufs[c][j] = 0.0f;
          else in_bufs[c][j] = (c % 2 == 0) ? bufL[off + j] : bufR[off + j];
        }
      }
      for (uint32_t c = 0; c < n_out; ++c) std::fill(out_bufs[c].begin(), out_bufs[c].end(), 0.0f);

      synaps_dsp_process_ctx_t ctx{};
      ctx.audio_in = (m->io.audio_inputs > 0) ? in_ptrs.data() : nullptr;
      ctx.audio_out = out_ptrs.data();
      ctx.num_frames = n;
      ctx.sample_rate = static_cast<double>(sr);

      if (m->api->process(m->inst, &ctx) == SYNAPS_DSP_OK) {
        const float* rL = out_bufs[0].data();
        const float* rR = (n_out > 1) ? out_bufs[1].data() : rL;
        for (uint32_t j = 0; j < n; ++j) {
          float dryL = bufL[off + j], dryR = bufR[off + j];
          float wetL = static_cast<float>((rL[j] * m->pl - rR[j] * 0.15 * m->pr) * m->gain);
          float wetR = static_cast<float>((rR[j] * m->pr - rL[j] * 0.15 * m->pl) * m->gain);
          if (is_fx_insert) {
            bufL[off + j] = static_cast<float>(dryL * (1.0 - m->wet) + wetL * m->wet);
            bufR[off + j] = static_cast<float>(dryR * (1.0 - m->wet) + wetR * m->wet);
          } else {
            bufL[off + j] = wetL;
            bufR[off + j] = wetR;
          }
        }
      }
    }
  }
}

bool write_wav(const fs::path& p, uint32_t sr, const std::vector<float>& L, const std::vector<float>& R, size_t start, size_t n) {
  fs::create_directories(p.parent_path()); std::ofstream f(p, std::ios::binary); if (!f) return false;
  uint32_t br = sr * 4, dsz = static_cast<uint32_t>(n * 4), rsz = 36 + dsz;
  auto u32 = [&](uint32_t v) { f.write(reinterpret_cast<const char*>(&v), 4); };
  auto u16 = [&](uint16_t v) { f.write(reinterpret_cast<const char*>(&v), 2); };
  f.write("RIFF", 4); u32(rsz); f.write("WAVEfmt ", 8); u32(16); u16(1); u16(2); u32(sr); u32(br); u16(4); u16(16); f.write("data", 4); u32(dsz);
  for (size_t i = 0; i < n; ++i) {
    int16_t sl = static_cast<int16_t>(std::lrint(std::clamp(L[start + i], -1.0f, 1.0f) * 32767.0f));
    int16_t sr_ = static_cast<int16_t>(std::lrint(std::clamp(R[start + i], -1.0f, 1.0f) * 32767.0f));
    f.write(reinterpret_cast<const char*>(&sl), 2); f.write(reinterpret_cast<const char*>(&sr_), 2);
  }
  return true;
}
double db2lin(double db) { return std::pow(10.0, db / 20.0); }
std::string sha256_cmd(const fs::path& p) {
  FILE* pipe = popen(("sha256sum \"" + p.string() + "\" 2>/dev/null").c_str(), "r");
  if (!pipe) return "unavailable"; std::array<char, 128> b{}; std::string out;
  while (fgets(b.data(), b.size(), pipe)) out += b.data(); pclose(pipe);
  auto sp = out.find(' '); return sp == std::string::npos ? "unavailable" : out.substr(0, sp);
}
void brain_post(const std::string& base, const std::string& path, const std::string& json) {
  if (base.empty()) return; std::string u = base; if (u.back() == '/') u.pop_back();
  std::system(("curl -sS -X POST -H 'Content-Type: application/json' -d '" + json + "' '" + u + path + "' >/dev/null 2>&1 &").c_str());
}
void move_copy_replace(const fs::path& src, const fs::path& dst_dir) {
  if (!fs::exists(src)) return;
  fs::create_directories(dst_dir);
  fs::path dst = dst_dir / src.filename();
  std::error_code ec;
  fs::rename(src, dst, ec);
  if (ec) { fs::copy_file(src, dst, fs::copy_options::overwrite_existing); fs::remove(src); }
}
} // namespace

int main(int argc, char** argv) {
  try {
    CliArgs args;
    for (int i = 1; i < argc; ++i) {
      std::string a = argv[i];
      auto next = [&]() -> std::string { if (i + 1 >= argc) throw std::runtime_error("Wert fehlt: " + a); return argv[++i]; };
      if (a == "--config") args.config_path = next();
      else if (a == "--recipe-id") args.recipe_id = next();
      else if (a == "--brain-url") args.brain_url = next();
      else if (a == "--out-dir") args.out_dir = next();
      else if (a == "--move-to") args.move_to = next();
      else if (a == "--sample-rate") args.sample_rate_override = static_cast<uint32_t>(std::stoul(next()));
      else if (a == "--duration-override") args.duration_override = std::stod(next());
      else if (a == "--lufs-target") args.lufs_override = std::stod(next());
      else if (a == "--preview-sec") args.preview_sec = std::stod(next());
      else if (a == "--dry-run-report") args.dry_run = true;
      else if (a == "--no-manifest") args.emit_manifest = false;
      else if (a == "--flac") args.convert_flac = true;
      else if (a == "--keep-wav") args.keep_wav = true;
    }
    RenderConfig cfg;
    if (!args.config_path.empty()) cfg = load_cfg(args.config_path);
    else if (!args.recipe_id.empty()) {
      fs::path tmp = fs::temp_directory_path() / ("synaps_recipe_" + args.recipe_id + ".json");
      std::string u = args.brain_url; if (u.back() == '/') u.pop_back();
      if (std::system(("curl -fsSL '" + u + "/v1/binaural/recipes/" + args.recipe_id + "' -o '" + tmp.string() + "'").c_str()) == 0 && fs::exists(tmp)) cfg = load_cfg(tmp.string());
      else cfg.id = args.recipe_id;
    } else { std::cerr << "Nutzung: synaps_binaural_render --config profile.json [--out-dir ./out] [--flac]\n"; return 1; }
    if (args.sample_rate_override > 0) cfg.sample_rate = args.sample_rate_override;
    if (args.duration_override > 0.0) cfg.duration_sec = args.duration_override;
    if (!std::isnan(args.lufs_override)) cfg.target_lufs = args.lufs_override;
    if (cfg.brain_url.empty()) cfg.brain_url = args.brain_url;

    const uint32_t sr = cfg.sample_rate;
    const size_t total = static_cast<size_t>(cfg.duration_sec * sr);
    if (args.dry_run) { std::cout << "DRY-RUN " << cfg.id << " " << total << " frames @ " << sr << " Hz\n"; return 0; }
    if (cfg.register_render) brain_post(cfg.brain_url, "/v1/binaural/renders", "{\"id\":\"" + cfg.id + "\",\"status\":\"rendering\"}");

    struct LoadedAtmo { StereoBuf b; double g, pl, pr; };
    std::vector<LoadedAtmo> atmo;
    constexpr uint32_t kBlock = 1024;

    std::vector<float> binL(total, 0.0f), binR(total, 0.0f);
    double pL = 0.0, pR = 0.0, dP = 0.0;
    const double bGain = db2lin(cfg.binaural_gain_db);
    const uint64_t bmSeed = splitmix64(cfg.seed ^ (cfg.binaural_morph.seed_offset * 0x9e3779b97f4a7c15ULL));
    double curBeat = eval_ramp(cfg.beat_ramp, 0.0);
    double curBase = cfg.base_hz;
    double curDrift = cfg.drift_hz;

    for (size_t i = 0; i < total; ++i) {
      double t = static_cast<double>(i) / sr;
      if (i % 256 == 0) {
        double prog = std::clamp(t / std::max(1.0, cfg.duration_sec), 0.0, 1.0);
        double rampBeat = eval_ramp(cfg.beat_ramp, t);
        double beat = rampBeat;
        double base = cfg.base_hz;
        double drift = cfg.drift_hz;

        if (cfg.binaural_morph.enabled) {
          const auto& bm = cfg.binaural_morph;
          double nBeat = smooth_noise_1d(t / bm.smooth_sec, bmSeed ^ 11ULL);
          double nBase = smooth_noise_1d(t / (bm.smooth_sec * 1.35), bmSeed ^ 29ULL);
          double nDrift = smooth_noise_1d(t / (bm.smooth_sec * 1.70), bmSeed ^ 53ULL);
          double arc = 0.5 - 0.5 * std::cos(kPi * prog);

          double morphBeat = std::clamp(
              rampBeat + bm.depth * nBeat * 3.2,
              bm.beat_min_hz, bm.beat_max_hz);
          beat = rampBeat * (1.0 - bm.ramp_blend) + morphBeat * bm.ramp_blend;
          beat = std::clamp(beat, bm.beat_min_hz, bm.beat_max_hz);

          double baseArc = bm.base_min_hz + (bm.base_max_hz - bm.base_min_hz) * (0.35 + 0.35 * arc);
          double targetBase = std::clamp(
              0.65 * cfg.base_hz + 0.35 * baseArc + bm.depth * nBase * 28.0,
              bm.base_min_hz, bm.base_max_hz);
          base = cfg.base_hz * (1.0 - bm.depth * 0.65) + targetBase * (bm.depth * 0.65);

          drift = std::clamp(
              cfg.drift_hz * (1.0 + bm.depth * 0.55 * nDrift),
              0.0, bm.drift_max_hz);
        }
        curBeat = beat;
        curBase = base;
        curDrift = drift;
      }

      double carr = std::max(60.0, curBase + (cfg.drift_period_sec > 0.0 ? curDrift * std::sin(dP) : 0.0));
      double fL = std::max(20.0, carr - 0.5 * curBeat), fR = std::max(20.0, carr + 0.5 * curBeat);
      binL[i] = static_cast<float>(std::sin(pL) * bGain);
      binR[i] = static_cast<float>(std::sin(pR) * bGain);
      pL += 2.0 * kPi * fL / sr; if (pL > 2.0 * kPi) pL -= 2.0 * kPi;
      pR += 2.0 * kPi * fR / sr; if (pR > 2.0 * kPi) pR -= 2.0 * kPi;
      if (cfg.drift_period_sec > 0.0) { dP += 2.0 * kPi / (cfg.drift_period_sec * sr); if (dP > 2.0 * kPi) dP -= 2.0 * kPi; }
    }

    std::vector<float> dspSumL(total, 0.0f), dspSumR(total, 0.0f);
    for (size_t si = 0; si < cfg.atmo_sources.size(); ++si) {
      const auto& s = cfg.atmo_sources[si];
      if (s.path.empty()) continue;
      if (s.type == "dsp_so" || s.type == "module_so" || s.type == "synaps_dsp") {
        auto src_mod = load_dsp_common(s.path, sr, kBlock, cfg.seed, s.morph_seed_offset + si * 101,
                                       s.smart_morph, s.mod_depth, s.mod_rate_hz, s.morph_smooth_sec,
                                       1.0, s.gain_db, s.pan, s.param_overrides);
        if (!src_mod) continue;
        std::vector<float> srcL(total, 0.0f), srcR(total, 0.0f);
        std::vector<std::unique_ptr<SynapsDspModule>> one; one.push_back(std::move(src_mod));
        process_dsp_chain(one, srcL, srcR, sr, cfg, false);
        if (!s.fx_chain.empty()) {
          std::vector<std::unique_ptr<SynapsDspModule>> fxs;
          for (size_t fi = 0; fi < s.fx_chain.size(); ++fi) {
            const auto& fc = s.fx_chain[fi];
            auto fm = load_dsp_common(fc.path, sr, kBlock, cfg.seed, 50000 + si * 1000 + fc.morph_seed_offset + fi * 13,
                                       fc.smart_morph, fc.mod_depth, fc.mod_rate_hz, fc.morph_smooth_sec,
                                       fc.wet, 0.0, 0.0, fc.param_overrides);
            if (fm) fxs.push_back(std::move(fm));
          }
          process_dsp_chain(fxs, srcL, srcR, sr, cfg, true);
        }
        for (size_t i = 0; i < total; ++i) { dspSumL[i] += srcL[i]; dspSumR[i] += srcR[i]; }
      } else {
        if (auto w = load_wav(s.path)) { double ang = (s.pan + 1.0) * 0.25 * kPi; atmo.push_back({*w, db2lin(s.gain_db), std::cos(ang), std::sin(ang)}); }
      }
    }

    std::vector<float> outL(total, 0.0f), outR(total, 0.0f);
    double env = 0.0;
    for (size_t i = 0; i < total; ++i) {
      double aL = dspSumL[i], aR = dspSumR[i];
      for (auto& s : atmo) {
        size_t n = s.b.L.size(); if (!n) continue; size_t idx = i % n;
        double l = s.b.L[idx], r = s.b.R[idx], xf = std::min<size_t>(n / 8, static_cast<size_t>(0.05 * sr));
        if (xf > 0 && idx >= n - xf) { double m = static_cast<double>(idx - (n - xf)) / xf, w = idx - (n - xf); l = l * (1.0 - m) + s.b.L[w] * m; r = r * (1.0 - m) + s.b.R[w] * m; }
        aL += (l * s.pl - r * 0.15 * s.pr) * s.g; aR += (r * s.pr - l * 0.15 * s.pl) * s.g;
      }
      double duck = 1.0;
      if (cfg.duck_binaural_on_peaks) { double pk = std::max(std::abs(aL), std::abs(aR)); env = (pk > env) ? env * 0.999 + pk * 0.001 : env * 0.99995; duck = std::clamp(1.0 - env * 0.6, 0.35, 1.0); }
      outL[i] = static_cast<float>(aL + static_cast<double>(binL[i]) * duck);
      outR[i] = static_cast<float>(aR + static_cast<double>(binR[i]) * duck);
    }

    if (!cfg.master_fx.empty()) {
      std::vector<std::unique_ptr<SynapsDspModule>> mfx;
      for (size_t fi = 0; fi < cfg.master_fx.size(); ++fi) {
        const auto& fc = cfg.master_fx[fi];
        auto fm = load_dsp_common(fc.path, sr, kBlock, cfg.seed, 900000 + fc.morph_seed_offset + fi * 29,
                                   fc.smart_morph, fc.mod_depth, fc.mod_rate_hz, fc.morph_smooth_sec,
                                   fc.wet, 0.0, 0.0, fc.param_overrides);
        if (fm) mfx.push_back(std::move(fm));
      }
      process_dsp_chain(mfx, outL, outR, sr, cfg, true);
    }

    DcBlocker dcL, dcR;
    for (size_t i = 0; i < total; ++i) {
      double t = static_cast<double>(i) / sr;
      double mL = outL[i], mR = outR[i];
      if (cfg.dc_block) { mL = dcL.proc(mL); mR = dcR.proc(mR); }
      double fade = 1.0;
      if (cfg.fade_in_sec > 0.0 && t < cfg.fade_in_sec) fade *= 0.5 * (1.0 - std::cos(kPi * (t / cfg.fade_in_sec)));
      double rem = cfg.duration_sec - t;
      if (cfg.fade_out_sec > 0.0 && rem < cfg.fade_out_sec) fade *= 0.5 * (1.0 - std::cos(kPi * std::clamp(rem / cfg.fade_out_sec, 0.0, 1.0)));
      outL[i] = static_cast<float>(mL * fade); outR[i] = static_cast<float>(mR * fade);
    }

    double ssq = 0.0; for (size_t i = 0; i < total; ++i) ssq += static_cast<double>(outL[i]) * outL[i] + static_cast<double>(outR[i]) * outR[i];
    double rms = std::sqrt(ssq / std::max<size_t>(1, total * 2));
    double lufs = 20.0 * std::log10(std::max(1e-12, rms)) - 0.691;
    double adj = (rms > 1e-9) ? db2lin(cfg.target_lufs - lufs) : 1.0, ceil = db2lin(cfg.true_peak_db), peak = 0.0;
    for (size_t i = 0; i < total; ++i) {
      double l = outL[i] * adj, r = outR[i] * adj, pk = std::max(std::abs(l), std::abs(r));
      if (pk > ceil) { double s = ceil / pk; l *= s; r *= s; pk = ceil; }
      peak = std::max(peak, pk); outL[i] = static_cast<float>(l); outR[i] = static_cast<float>(r);
    }
    fs::path outDir(args.out_dir), master = outDir / (cfg.id + "_master.wav"), prev = outDir / (cfg.id + "_preview.wav");
    if (!write_wav(master, sr, outL, outR, 0, total)) throw std::runtime_error("Write failed");
    write_wav(prev, sr, outL, outR, 0, std::min<size_t>(total, static_cast<size_t>(args.preview_sec * sr)));
    fs::path finalM = master;
    if (args.convert_flac) {
      fs::path fl = outDir / (cfg.id + "_master.flac");
      if (std::system(("ffmpeg -y -loglevel error -i '" + master.string() + "' '" + fl.string() + "'").c_str()) == 0) {
        finalM = fl;
        if (!args.keep_wav) fs::remove(master);
      }
    }
    std::string shaM = sha256_cmd(finalM), shaP = sha256_cmd(prev);
    fs::path manifest = outDir / (cfg.id + ".manifest.json");
    if (args.emit_manifest) {
      std::ofstream mf(manifest);
      mf << "{\n  \"id\": \"" << cfg.id << "\",\n  \"seed\": " << cfg.seed << ",\n  \"master_file\": \"" << finalM.filename().string()
         << "\",\n  \"master_sha256\": \"" << shaM << "\",\n  \"preview_file\": \"" << prev.filename().string()
         << "\",\n  \"preview_sha256\": \"" << shaP << "\",\n  \"approx_lufs\": " << std::fixed << std::setprecision(2) << lufs << "\n}\n";
    }
    if (!args.move_to.empty()) {
      fs::path dstDir(args.move_to);
      move_copy_replace(finalM, dstDir);
      if (args.emit_manifest) move_copy_replace(manifest, dstDir);
      finalM = dstDir / finalM.filename();
      shaM = sha256_cmd(finalM);
    }
    if (cfg.register_render) brain_post(cfg.brain_url, "/v1/binaural/renders/" + cfg.id + "/metrics", "{\"id\":\"" + cfg.id + "\",\"status\":\"done\",\"sha256\":\"" + shaM + "\"}");
    std::cout << "[OK] " << finalM << " sha256=" << shaM << "\n";
    return 0;
  } catch (const std::exception& e) { std::cerr << "[ERR] " << e.what() << "\n"; return 1; }
}
