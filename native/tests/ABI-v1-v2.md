# ALH native C ABI (v2 + v1 compatibility) — integration notes

ABI version: `ALH_ABI_VERSION = 2` (unchanged). Existing v2 and v1 symbols keep
their signatures and semantics; `alh_set_flags` is added to the v1 surface so
v1-only callers (e.g. the mobile `AlhFlowService`) can turn dedup off.

## Exported symbols (13)

`alh_create`, `alh_reconfigure`, `alh_reset_sequence`, `alh_destroy`,
`alh_interp_planes`, `alh_stats`, `alh_tier_fingerprint`, `alh_build_tag`,
`alh_interp_pair`, `alh_set_tier`, `alh_set_threads`, **`alh_set_flags`**,
`alh_reset`.

`native/build.ps1` asserts exactly this list via the Android version script;
`alh_set_flags` is the only added symbol (old callers are unaffected).

## v2 (context API)

```c
AlhCtx* alh_create(const AlhConfig* cfg);
int     alh_reconfigure(AlhCtx* ctx, const AlhConfig* cfg);
void    alh_reset_sequence(AlhCtx* ctx);   // new clip: clears temporal/calibration state
void    alh_destroy(AlhCtx* ctx);
int     alh_interp_planes(AlhCtx* ctx,
                          const uint8_t* y0, const uint8_t* u0, const uint8_t* v0,
                          const uint8_t* y1, const uint8_t* u1, const uint8_t* v1,
                          int n_out, const float* times,
                          uint8_t* out, size_t out_cap);
const AlhStats* alh_stats(const AlhCtx* ctx);
uint32_t        alh_tier_fingerprint(int tier);
const char*     alh_build_tag(void);
```

- `AlhConfig.tier`: 0 Lite / 1 Standard / 2 Pro.
- `AlhConfig.flags`: bitwise OR of `ALH_F_*`; `0` = use tier presets.
  - `ALH_F_DEDUP_ON = 1<<0`, `ALH_F_DEDUP_OFF = 1<<1` (OFF wins if both set)
  - `ALH_F_SCENE_ON = 1<<2`, `ALH_F_SCENE_OFF = 1<<3`
  - `ALH_F_DETAIL_ON = 1<<4`, `ALH_F_DETAIL_OFF = 1<<5`
  - `ALH_F_PROGRESS_LOG = 1<<6` (library logging, default off)
- `AlhConfig.dedup_thr`: `> 0` fixed near-duplicate bound; `<= 0` automatic.
- `alh_interp_planes` output: `n_out` packed YUV420p frames; **`out_cap` is in
  bytes** and must be `>= n_out * (w*h*3/2)`; otherwise `ALH_ERR_CAP`.
- One `AlhCtx` is single-threaded; use one ctx per concurrent stream.
  `alh_reset_sequence` clears temporal buffers/calibration but keeps config.

## v1 (process-wide default context)

```c
int  alh_interp_pair(const uint8_t* f0, const uint8_t* f1,
                     int w, int h, int nframes,
                     uint8_t* out, int out_cap);
void alh_set_tier(int tier);
void alh_set_threads(int n);
void alh_set_flags(int flags);   // NEW backward-compatible entry
void alh_reset(void);
```

- `alh_interp_pair`: input `f0`/`f1` are contiguous YUV420p frames (`nframes` is
  the legacy frame count, output is `nframes-1` uniform intermediate frames);
  **`out_cap` is a frame count, not bytes** (legacy contract). Actual output is
  `min(nframes-1, out_cap)` frames; returns frames written (`0` allowed) or a
  negative `ALH_ERR_*`. W/H must be even and within kernel limits.
- `alh_set_tier(0..2)`, `alh_set_threads(n)`, `alh_set_flags(ALH_F_*)` affect
  subsequent `alh_interp_pair` calls on the process default context. They
  persist across `alh_reset()` (which only resets temporal state/session
  buffers), exactly like the existing tier/threads setters.
- **Turning dedup off in v1**: call `alh_set_flags(ALH_F_DEDUP_OFF)` once before
  interpolation; pass `ALH_F_DEDUP_ON` or `0` (tier preset default = on) to
  restore. Default `flags=0` preserves old behavior (`dedup` follows tier
  preset). This does not change `alh_interp_pair`'s signature, cap units or the
  v2 ABI.
- `alh_reset()` clears temporal history; pre-existing v1 behavior unchanged.

## CLI compatibility

`alhift --tier=lite|std|pro [--dedup=0|1|--no-dedup] ...` maps `--dedup` to the
same kernel flag; legacy positional `opt` bit `4096` retains its old meaning
(dedup on) unless `--dedup=0` is also supplied.
