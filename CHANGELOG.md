# Changelog

## v1.4.7

- Models: `h3_character_swap_v1.5` removed from `models-deprecated.txt` — it was re-added to the manifest for the Character Swap recipe but the GC pass still deleted it on every cold boot
- Branding: Ko-fi badge aligned to shields.io for-the-badge style

## v1.4.6

- Models: `minimax_h3_fl2v_turbo_8step` LoRA dropped from the manifest — PRISM checkpoints are already distilled, the turbo pass was redundant (~2 GB saved on boot)

## v1.4.5

- `media_put` / `media_delete` ops — chunked media upload to the shared network volume (`/runpod-volume/fh-uploads`, offset-written, 2-day TTL sweep). Works around RunPod's 10MiB job-body cap: large videos no longer need to fit in the request
- `vol:<name>` media scheme — `images`/`video`/`audio` job values can reference a file staged via `media_put` instead of base64/https

## v1.4.4

- `akatz-ai/h3-relay` nodes baked in — enables the Character-Swap-Relay workflow (SAM3 mask + windowed ref2va passes)
- Models: `h3_character_swap_v1.5` + `minimax_h3_fl2v_turbo_8step` LoRAs added to the manifest

## v1.4.3

- `/api/view` prefixed endpoints (unprefixed `/view` is deprecated upstream)

## v1.4.2

- Prompt-trace label renamed to "Qwen Forge Prompt" (was "Final prompt (QwenVL)")

## v1.4.1

- ForgeEnhance mode now selectable via `post_processing` job param (passthrough / upscale / rife / upscale_rife); legacy `upscale`/`rife` bools still honored
- Saver pruning keeps only the fps-matching PixaromaSaveVideo — the base-fps saver used to re-stamp RIFE'd frames at 24fps and desync audio (half-speed video)

## v1.4.0

Forge workflows end-to-end — the whole MMH3 stack migrated to the Forge nodes:

- **Workflows**: T2VA / I2VA / FL2VA / Singularity-R2VA / Director-NG-R2VA / Image-T2I / Image-Edit / CharSheet / RelayVSR-Upscale-x2 (renamed from RelayVSR-x2-MiniMaxH3). Picture-Talk and Director-Legacy retired.
- **Post chain**: TRT upscaler+RIFE nodes → single `ForgeEnhance` (RelayVSR x2 diffusion upscale + RIFE v4.26 48fps). `upscale`/`rife` job flags now map to its `mode`; with RIFE off the fps-multiplied saver is dropped instead of double-speeding the output.
- **Model presets**: `prism_dmad_fl2va_r2va` + `triprism_dmad_fl2va_r2va` (TriPRISM stays on serverless volumes); `10eros`/`hybrid`/legacy names resolve to PRISM via aliases.
- **Live preview**: baked `NGH3Preview` nodes are first-class — `live_preview:false` bypasses them, `{preview_fps, max_resolution}` tune them; `ModelPreviewOverrideKJ` stays as fallback for graphs without NGH3.
- **Node params**: `state.inner` dot-paths patch inside Pixaroma `*State` JSON blobs (e.g. `206:SaveVideoState.format`).
- **Manifest**: +`sam3.1_multiplex_fp16`, `4xUltrasharp`, `rife_v4.26`, `pimpmypony_pmpReforged`; −TRT engines, onnx/rife, ultralytics bbox, sams, old H3 LoRAs (all moved to `models-deprecated.txt` for volume GC).
- **Image**: dropped VHS, Easy-Use, Impact-Pack/Subpack, KJNodes, *-TensorRT-Auto, Civicomfy-era leftovers; added `ComfyUI-ForgePack`; entrypoint lost the SAM `weights_only` patch, the TRT-engine volume redirect and gained the `frame_interpolation` model path.

## v1.3.14

MMH3 workflows drop VideoHelperSuite: video output is now saved by `PixaromaSaveVideo` (raw 24fps + RIFE'd 48fps as two separate mp4s). The post-processing detector now matches the saver's `video_frames` input (Pixaroma) besides `images` (VHS legacy — unmigrated workflows still work), and `rife=false` drops the entire post branch (saver, RIFE, upscaler, model loaders) instead of rewiring — the 48fps save on raw frames would just duplicate the 24fps one. `upscale=false` rewiring unchanged.

## v1.3.13

Fix: `background_removal` was missing from the entrypoint's `extra_model_paths.yaml` — populate downloaded birefnet onto the volume but ComfyUI never saw the folder, so the CharSheet RMBG node failed preflight with "missing model".

## v1.3.12

BiRefNet background removal model in the manifest — `background_removal/birefnet_v2_dis5k_bf16.safetensors` (Comfy-Org/BiRefNet-v2, ~600MB) auto-provisions on the endpoint, so the CharSheet workflow's RMBG input stage (cutout the reference before the orbit) runs server-side.

## v1.3.11

ComfyUI-CharSheet v0.1.1 baked into the image — the `CharSheetTurnaround` node runs server-side, so the ForgeHub "MiniMaxH3-CharSheet" workflow (reference picture → one REF2VA orbit → stitched 6-view sheet + video) works on the endpoint.

## v1.3.10

Live preview also accepts the NG Director's own preview events: `minimax_h3_preview` ws messages (H3 Live Preview node, TAEHV frames) were dropped by the same prompt-id filter — the watcher now only discards events that carry a *different* prompt_id, and forwards the latest NG preview frame to the job status.

## v1.3.9

Fix live preview: `kj_preview_override` ws events carry no `prompt_id` and were dropped by the prompt filter before reaching the preview reporter — video live previews (ModelPreviewOverrideKJ) now actually stream to ForgeHub.

## v1.3.8

Live preview: `ModelPreviewOverrideKJ` + taehv (`taeh3.safetensors`) injected in-memory into the sampler chain (auto mode — grouped by model link, inputs built from object_info, non-destructive) and preview frames stream to the job status as throttled `preview` objects (keep-latest, 1/s, inline ≤512KB else S3 offload). Both ComfyUI binary ws frames and `kj_preview_override` events are captured. Config via `job.live_preview` ({enabled, mode, target_node_id, taehv_model, preview_frames, preview_fps, max_resolution}) — default auto, `enabled: false` opts out. ForgeHub's job card shows the video while it generates; cancel mid-job works as before.

## v1.3.7

V2 media patching (ported from IVIAI, credited to Marcos Monteiro): `v2_patch.py` adds explicit `media_targets` bindings (`{"images": ["<node_id>:<widget>"]}` — uploads patch the declared nodes, NGContextImage included, instead of walking loaders in id order), `{{media:images[i]}}/{{media:video}}/{{media:audio}}` placeholders inside any string widget (timeline_data included), unfed-loader pruning (empty-value always; opt-in `prune_unfed_loaders` for job-fed graphs), and an `/object_info` preflight that fails the job with a clean message when the graph references missing custom nodes or model files. The inline `%date:` expansion moved to the shared module (identical behavior). Legacy sequential assignment stays the default — old jobs are unaffected.

## v1.3.6

handler: live execution progress — `_watch_progress` opens a ComfyUI `/ws` channel alongside each job and forwards node/step progress to `runpod.serverless.progress_update` as {pct, stage, step, of, done, total}. Job status polls now carry a real percent (graph nodes done + current node progress), so ForgeHub can show an actual progress bar instead of a shimmer.

## v1.3.5

handler: new `complete` op — proxies the ComfyUI `/qwenvl/complete` route (QwenVL-Mod), a plain system+prompt completion lane for ForgeHub Prompt Assist / `review_output`. Distinct from `chat`, which keeps the ComfyUI copilot protocol.

## v1.3.4

handler: `chat` op now forwards `graph` (workflow snapshot) to `/qwenvl/chat` — the route requires it; defaults to an empty node list so graph-less callers (ForgeHub Prompt Assist, `review_output`) work.

## v1.3.3

handler: new `chat` op — forwards Prompt Assist chat requests to the in-worker ComfyUI's `/qwenvl/chat` route (QwenVL-Mod, Heretic Forge GGUF + mmproj on the volume). Lets ForgeHub use our own VL model as the Prompt Assist backend — sees reference images, uncensored, no external LLM key.

## v1.3.2

populate: `mmproj-BF16.gguf` sat in both the manifest and the deprecated list — every cold boot GC deleted it then populate re-downloaded it. Removed from deprecated; the GC now also skips any entry still present in the manifest so the collision can't recur.

## v1.3.1

Node pack cache-bust: the Hub builder was reusing the cached `dl … main` layer, so images kept shipping whatever QwenVL-Mod / Director-Enhanced commit was cloned the first time that layer ran (jobs failed with `Value not in list: GGUF: qwen35-9b-heretic-forge-Q6_K.gguf` — the baked catalog predated it). `ADD` of each repo's commits.atom feed busts the layer only when the repo actually moves. Worker boot now logs every custom_nodes commit.

## v1.3.0

`director_plan` returns the compiled render-part prompts (`prompts[]`) — the actual H3 text each chunk will render with — and now builds context items from `context_names`/`context_descriptions` so `@ref` mentions resolve to the real names in previews.

## v1.2.9

Enhancer LLM swapped to our own finetune — `qwen35-9b-heretic-forge-Q6_K.gguf` (manifest + `director_ai` default provider), `mmproj-BF16.gguf` now fetched from `huchukato/qwen35-9b-heretic-forge-GGUF`; both old DavidAU files moved to `models-deprecated.txt` so existing volumes GC them.

## v1.2.8

QwenVL-Mod bump: `_invoke` no longer unwraps a JSON answer when `response_format` asks for `json_object` — the cleaner's `strip_json_wrappers` extracted the `content` key and destroyed NG `/ng/analyze` suggestions ("provider's answer was not readable JSON"). GGUF analyze/plan now returns the model's object intact.

## v1.2.7

`director_ai` provider fixed to `ProviderConfig` schema v2 (the `/ng/*` routes rejected the node-serialized dict) and switched to the volume's GGUF (`GGUF: Qwen3.5-9B-...-Q6_K.gguf`) instead of an HF download — plus an `ai_model` job override to swap the model without a release.

## v1.2.6

NG Director multi-reference: extra uploads clone the `NGContextImage` node and wire the connector's autogrow `context_image.image_N` inputs (up to 15), with `context_names`/`context_descriptions` applied per index — the app can now send several refs and name them for `@name` mentions in idea/shots. Manifest: `vae_approx/taeh3.safetensors` (the tiny preview VAE `NGContextConnector.preview_vae` expects).

## v1.2.5

MiniMaxH3-Director-NG-R2VA support (NG Director): uploaded `images` land on `NGContextImage.image`, the `image_size`/`video_size` WxH pick lands on `NGH3Director.width/height`, the `config` preset patches the NG Director's own `steps`/`sampler_name`/`scheduler`/`shift_*` widgets, and generic `node:<id>:<widget>` params already cover its text fields. Two new ops: `director_plan` (CPU-only shot/chunk preview via the pack's `plan_project`) and `director_ai` (server-side "Make H3 prompt" — relays to the pack's `/ng/analyze` + `/ng/build_plan` routes with the in-process qwenvl provider, returns the shots document + analyzed context descriptions).

## v1.2.4

`PixaromaLongestSide` now also reads `image_size`/`video_size` — the ForgeHub aspect-ratio picker maps onto `size` (long edge) + `ratio` (`keep` on `auto`, the `(ratio)` tag otherwise). Plain `longest_side` ints still work.

## v1.2.3

Patch support for the new ForgeHub Picture-Talk recipes: `audio` uploads land on `PixaromaLoadAudio` (`LoadAudioState.file`, with `length` following `seconds`), `seconds` now rewrites `PixaromaDuration.DurationState`, `longest_side` rewrites `PixaromaLongestSide.LongestSideState.size`, and each `PixaromaFindReplace` rule's `[TOKEN]` reads the job param of the same name (`[WORDS]` → `words`, …) — ForgeHub expands `__wildcards__` in those fields before shipping the job.

## v1.2.2

`prism_dmad_fl2va_r2va` moves to `euler`/`beta57`: beta57 won or tied every round-2 scene on the MMH3 checkpoints and PRISM_DMAD is a DMAD/PDMD distill like the TriPRISM merges, so the lift should transfer (unverified on this specific checkpoint — but beta never beat it anywhere). Sampler stays `euler`: the lcm requirement was a TriPRISM audio quirk, PRISM_DMAD's generated audio is strongest in the distill group as-is.

Volume ops download external URLs: the baked ComfyUI-HuggingFace node (1.1.5) accepts direct links from any host — Civitai `api/download` and Civitai model-page links (`?modelVersionId=` + optional `&token=`) included — so `lora_download`/`ckpt_download` can pull gated Civitai LoRAs straight to the network volume.

## v1.2.1

Presets move to `beta57` end-to-end: `triprism_dmad_fl2va_r2va` and `triprism_fl2va` go `lcm`/`beta57` (the recommended combo for the TriPRISM distilled merges — lcm is required for coherent generated audio on those checkpoints), `prism_dmad_fl2va_r2va` goes `euler`/`beta57` (beta57 won or tied every round-2 scene; lcm was a TriPRISM-only audio fix). 8 steps and shift 12/3 unchanged; `10eros_fl2va_turbo` keeps euler/simple.

## v1.2.0

Director node 1.3.2 now ships the `beta57` scheduler (vendored — stock `beta` schedule at alpha=0.5/beta=0.7, same definition as RES4LYF's, no external pack needed). Rebuild pulls it into the image; benchmarking shows a consistent ~10–25% sharpness lift over `beta` on the MMH3 checkpoints, and `lcm`+`beta57` is the recommended combo for the TriPRISM distilled merges.

## v1.1.20

Diffusion-model picker + idempotent deletes. New volume ops `dm_list`/`dm_delete`/`dm_download` on `models/diffusion_models` (+ `unet` fallback, deduped by name) — same pattern as the lora/ckpt ops, `dm_list`/`dm_delete` run without ComfyUI, `dm_download` goes through the HF node. Jobs can pass `diffusion_model` to swap the base model: every `unet_name` input in the graph is rewritten AFTER the config preset and node params, so the pick always wins (covers Director's dual-unet graphs too). Also makes `lora_delete` idempotent — deleting an already-absent file returns `already_gone: true` instead of erroring, so stale lists and retries don't 502.

## v1.1.19

LoRA management + injection: ships the ComfyUI-HuggingFace node in custom_nodes and handler ops to manage the volume's loras dir — `lora_list`/`lora_delete` hit `/runpod-volume/models/loras` directly (no ComfyUI cold start), `lora_repo`/`lora_download` go through the node's API (HF repo browse + download onto the volume). Jobs can now also pass `loras: [{name, weight}]` — the handler injects a LoraLoader/LoraLoaderModelOnly chain after the model loaders and rewires consumers, so any workflow gains optional LoRA support without baking loader nodes into the graph.

Also fixes the 404 on the 2xLexicaRRDBNet TensorRT upscaler: the manifest URL was missing the `2x3x512x512` shape segment, so populate always failed on it (issue #1). The DavidAU GGUF failures reported in the same issue resolved themselves upstream — the repo was briefly unavailable and now resolves fine.

## v1.1.18

Fix deprecated-model GC never running on deployed workers: `models-deprecated.txt` was not copied into the image, so the allowlist GC silently skipped every boot. populate now also warns when the list is missing and removes orphan `.tmp`/`.tmp_hf_*` partials whose target file left the manifest — the stale files that filled the 250GB shared volume get freed on the next cold boot.


## v1.0.0

Lazy ComfyUI boot + restrict Hub test to CUDA 13.x hosts
hub.json: listing title
MiniMax H3 Turbo serverless worker — initial Hub release


## v1.0.1

_(no changes)_


## v1.0.2

readme: absolute image urls so they render on the Hub listing
Add missing LoraLoaderModelOnly to R2VA/T2VA/FL2VA templates; r2va_native uses ref_lora; install libgl1/libglib for VHS cv2 import
Move ForgeHub CTA under the intro
Drop redundant ForgeHub link from companion stack (CTA banner below)
Replace ForgeHub CTA with slim 3.6:1 banner
Slim ForgeHub CTA banner (960x404, 103KB)
Cap ForgeHub CTA banner at 640px
Add ForgeHub download CTA banner
Fix missing threading import breaking worker startup


## v1.0.3

Singularity R2VA stack + README update


## v1.0.4

handler: drop disabled/missing style LoRA node and dead LoadVideo; bypass ModelPreviewOverrideKJ in R2VA workflows


## v1.0.5

add Singularity launch banners, new README hero


## v1.0.6

readme: fix storage link (console.runpod.io/user/storage)
readme: step-by-step deploy (network volume + max workers)
hub.json: drop endpointType LB so only Serverless endpoint deploy is offered


## v1.0.7

fix config presets never applying + official turbo sampler + timing


## v1.0.8

Sync with serverless repo: TagForge v2.3.0 pin, dynmc wildcard, Singularity handler presets, VHS save_metadata wf
Manifest: garage detectors + TRT engines (non-Sharp upscaler)


## v1.0.9

S3 offload for large outputs (s3Config -> presigned URL, ~20MB gateway cap) + boto3
Rebuild: pull QwenVL-Mod e186a98 (comfy dialogue syntax, <d>[Lang], soundscape fix)
Fix Face Detailer chain in entrypoint


## v1.0.10

Hub test: RTX 4090 -> RTX 5090 (4090 capacity exhausted, MIG fallback fails fitness check)


## v1.0.11

_(no changes)_


## v1.0.13

Split model manifests per endpoint; drop 10Eros/TenStrip/pmpIncaseStyle/extra upscalers
Rebuild: pull QwenVL-Mod 5615fae (Garage preset sync, ensure_minimax_music/dialogue, R2VA id=r2va + --NAME-- markers)


## v1.0.14

Disable xet in volume populate: chunk cache overflows 30GB container disk (EDQUOT)


## v1.0.16

handler: cascade dead-input cleanup — nodes left with zero inputs after loader removal (PixaromaImageInfo) get dropped too; enables true T2VA (0 images) on Singularity workflow
fix empty-prompt path: patch prompt widget whenever key present (empty clears baked prompt), empty baked prompt in Singularity-R2VA like Turbo workflows — restores image-only I2VA behavior
Wildcards: drop removed vid/act.yaml, add mmh3/* set (camera/music/nsfw/style/vfx)
Rebuild: pull QwenVL-Mod 21a279b (deterministic section vars, leaked-tag resolver, paraphrased VO wrap)


## v1.0.17

_(no changes)_


## v1.0.18

_(no changes)_


## v1.0.19

handler: boot-sync workflows from ForgeHub + fix %date%/urlencode output lookup
Dockerfile: drop baked wildcard wget — wildcards ship via TagForge boot-sync from Garage


## v1.1.20

baked fallback: the two Director API workflows (with the TensorRT post chain) — the boot-sync covers v1.0.20, these land in the next image build
rife=false toggle: don't divide a linked fps — the Director's CreateVideo takes frame_rate as a link already carrying the pre-RIFE rate
Director in ForgeHub: _director_timeline builds the timeline from the form (ideas one per line, auto-Analyze, per-segment Enhance via the in-process QwenVL routes) — Native flow injects it, Storyboard flow keeps its baked timeline and only follows seconds; config preset skipped on Director graphs (two unets); Dockerfile: MiniMaxH3-Director node


## v1.0.21

image_size patches the Director's canvas too (custom_width/height) — the resolution selector for the Director workflows


## v1.1.0

hub test: back to the 5090 — the Hub's test deployer rejects MIG slice ids (INVALID_INPUT) and the 5090 is the only CUDA-13-capable type with stock right now
hub test: the smoke test's GPU is a MIG 24GB slice — the health action touches no models, and the 5090/A40/A6000 pools are in a supply drought (the v1.0.21 test burned on deployment, not on the image)
revert: the easy fullLoader branch was in the wrong handler — Pony jobs run on the qwen21 endpoint, the branch belongs there
image_size: the easy fullLoader branch — the Pony workflow's resolution picker (space-format SDXL buckets + latent w/h)
video_size: the resolution job field the mmh3 metas send (image_size kept as fallback — the RecipeForm's SizePicker owns that key for the qwen21 workflows)
image_size auto: the Director's canvas derives from the first timeline image (custom 0x0) — the PVR keeps its baked use_image_aspect behavior
image_size: explicit sizes drive the PVR node too (resolution=WxH parses as an explicit size, use_image_aspect off) — the Director-style resolution selector for the Singularity workflow


## v1.1.1

remove the Hub smoke test entirely — every test deployment burned on the GPU supply drought; the image is validated by the live endpoint's health check instead
skip the Hub smoke test: rename tests.json -> tests_.json — the validator allocates the test GPU at deploy time and the supply drought burned two releases in a row; the image content is proven by the v1.0.20 health check on the live endpoint. Reversible by renaming back when the supply returns.


## v1.1.2

the Video style dropdown composes into the built timeline's global prompt (the enhance's style context + the compiled prompt's opening) — the ideas stay segments
baked fallback: the Director Native with the turbo sampler baked
the References switch reaches the built timeline (REF2VA / OFF) — OFF runs the fl2va fallback path text-only
baked fallback: the Director Native with the LoRA slots + the compiled-prompt ShowText
config preset on Director graphs: keep the sampler/LoRA parts, blind the unet needle (the graph carries its own two unets — the turbo preset now drives the ref2v_turbo LoRA slot and the 6-step euler/beta sampler)
README: the Director workflows (Native multi-segment + Storyboard single idea), the Director job fields, video_size resolution control and the Director node in the baked list


## v1.1.3

Storyboard style prepend via StringConcatenate + handler writes the directive into string_a
baked fallback: the Director Storyboard with the turbo sampler + the LoRA slots


## v1.1.4

tests.json: align with ltx-25 (4090, no autopopulate env)
restore Hub smoke test — RunPod may require tests.json for indexing now
handler: passthrough follows the enhance flag in both directions
Hub title: MiniMax H3 - Video & Audio Generation
README: quick start now says Max workers = 1 (Runpod deploy default is 3; one warm worker with queued jobs beats N cold starts on this stack)
Director node: renamed repo ComfyUI-MiniMaxH3-Director-Enhanced in Dockerfile clone + README node list


## v1.1.5

boot: --enable-triton-backend (safe on int8-convrot, pods run it)
hybrid config: _turbo suffix (distills fused in)
configs: user-facing presets prism_r2va_turbo / 10eros_fl2va_turbo / hybrid_fl2va_r2va with per-model sampling
serverless mmh3: PRISM (R2VA) + 10Eros beta7 (FL2VA), no turbo LoRAs, no taeh3, no native FL2VA/v1.3; Storyboard wf removed, workflows rewired
drop Director-Storyboard from workflow list


## v1.1.6

drop baked workflows-api (ForgeHub sync is the only source)
chore: update models-manifest.txt with correct LoRA style URLs
chore: update hub.json to v1.1.6 with changelog and manifest cleanup


## v1.1.7

manifest: 10Eros → Minimax-H3-Hybrid-DMAD-PDMD int8 (TenStrip repo renamed; hybrid covers fl2va+ref2va in one checkpoint)
mmh3: cinematic LoRA download + job.lora=cinematic + lora_strength param (0-2, default 1.0)
Drop empty HF_TOKEN env var (warning noise; all manifest models are public)



## v1.1.8

RelayVSR x2 video upscale: new ForgeHub workflow (VHS_LoadVideo → RelayVSRConditioning/KSampler/VSRDecode → VHS_VideoCombine) + manifest entries for the x2 DiT (4.81GB) and Flash VAE
handler: core LoadVideo input key is "file" (was "video" — VHS_LoadVideo keeps "video"); workflow sync honors meta.remote_file so one json can serve several endpoints


## v1.1.10

handler: workflow sync URL-encodes repo paths (filenames with spaces broke the whole sync)
(retry of the Hub release — v1.1.9 test hit a worker init timeout)

## v1.1.9

MiniMax H3-Image stills: T2I + Edit workflows exposed via ForgeHub (QwenVL_Unified enhancer presets "MiniMax › H3-Image T2I/Edit")
manifest + pod provisioning: minimax_h3_image_pruned_int8_convrot DiT + minimax_h3_image_vae_fp16 VAE (Comfy-Org/MiniMax-H3-Image)
handler: job.prompt now reaches PrimitiveStringMultiline nodes (H3-Image graphs feed QwenVL through it)

## v1.1.12

manifest: fix QwenVL GGUF repo name (DavidAU/...-Uncensored-... — populate failed on every boot)
manifest: fix RIFE TRT engine URL (missing _sim_fp16_large_ segment → 404) + add rife425 ONNX source so the node's stale-engine auto-rebuild can run
handler: _media_bytes tolerates smart quotes/whitespace in media payloads (UnicodeEncodeError 'ascii' crash)

## v1.1.13

entrypoint: drop the hardcoded sam_vit_b byte-size check (repair for a historical corrupt download — all volumes already repaired; hardcoded sizes drift and can force pointless re-downloads)

## v1.1.14

manifest: swap video DiTs to the OliviaRossi TriPRISM merges — `Sulphur3_10ErosMax_SingularityV2_TriPRISM_TurboFusion_realism_int8_convrot` (R2VA) and `..._TriPRISM_dmad_pdmd_realism_int8_convrot` (FL2VA); distillation + Realism baked, no external turbo LoRAs
handler: config presets renamed — `turbofusion_r2va` (ex prism_r2va_turbo) and `triprism_fl2va` (ex hybrid_fl2va_r2va_turbo); legacy names kept as aliases so stale synced workflows keep working; unet needles updated to the new filenames; config lookup strips the "[Tag] - " display prefix (ForgeHub metas send pretty-tagged preset values)
populate: deprecated-model GC — files listed in models-deprecated.txt are removed from the volume after populate (explicit allowlist, runs inside the flock); existing volumes self-clean the old PRISM/Hybrid DiTs (~40 GB) on next cold boot

## v1.1.15

populate: deprecated-model GC now runs BEFORE the populate pass — a full volume self-heals (frees the old models' space, then downloads the replacements); previously the GC ran after populate, so a volume too small for old+new models could never complete the swap (Disk quota exceeded loop)
populate: hf partial downloads are kept on failure and resumed on the next pass instead of being wiped (no more 21GB re-downloads from zero)
