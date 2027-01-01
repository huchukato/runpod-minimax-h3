![MiniMax H3 — one model to rule them all](https://raw.githubusercontent.com/huchukato/runpod-minimax-h3/main/media/banner.jpg)

# MiniMax H3 Turbo — ComfyUI Serverless Worker

[![Runpod](https://api.runpod.io/badge/huchukato/runpod-minimax-h3)](https://get.runpod.io/huchukato-wrk-mmh3?sid1=github)
[![Discord](https://img.shields.io/discord/1578889783093231737?style=for-the-badge&logo=discord&logoColor=white&label=Discord&color=5865F2)](https://discord.gg/kFJ26Hvazm) <a href="https://ko-fi.com/S6S21U9QDE"><img src="https://img.shields.io/badge/Support%20me%20on%20Ko--fi-FF5E5B?style=for-the-badge&logo=kofi&logoColor=white" alt="ko-fi"></a>

A production-ready [Runpod Serverless](https://docs.runpod.io/serverless/overview) worker running **MiniMax H3** (PRISM / TriPRISM INT8 ConvRot) on ComfyUI — text/image/first-last-frame/reference-to-video **with audio**, the **NG Director** multi-scene storyboard, **H3-Image stills** (T2I + Edit), **ForgeEnhance** post chain (RelayVSR x2 diffusion upscale + RIFE 48fps), wildcards and an uncensored Qwen3-VL enhancer. Built for [ForgeHub](https://github.com/huchukato/ForgeHub), but the endpoint speaks plain Runpod API.

## Deploy

1. **Storage first**: create a [network volume](https://console.runpod.io/user/storage) (≥160GB) in a datacenter with 96GB Pro GPUs — e.g. `US-NE-1`.
2. Click **Deploy** → endpoint → **Edit** → set **Max workers = 1** + attach your volume. Cold start is heavy (~122GB of models on first boot), so keep one warm worker — Runpod's default of 3 cold workers loses every time. No volume = every job fails on missing models.
3. Call it via the Runpod API or ForgeHub below — workflows, wildcards, job queue and outputs included; paste your API key and it detects the endpoint by itself.

[![Download ForgeHub](https://raw.githubusercontent.com/huchukato/runpod-minimax-h3/main/media/forgehub-release.jpeg)](https://github.com/huchukato/ForgeHub/releases/latest)

## Workflows included

| Workflow | Description |
| --- | --- |
| `MiniMaxH3-T2VA.json` | Text → video + audio |
| `MiniMaxH3-I2VA.json` | Image → video + audio |
| `MiniMaxH3-FL2VA.json` | First/last frame → video + audio |
| `MiniMaxH3-Singularity-R2VA.json` | Reference images → video + audio (Singularity fusion — up to 3 ref images + ref video) |
| `MiniMaxH3-Director-NG-R2VA.json` | **NG Director**: refs + idea/shots timeline → multi-scene storyboard with audio; per-reference contexts, AI analyze/build routes |
| `MiniMaxH3-CharSheet.json` | **Turnaround sheet**: reference picture → one REF2VA orbit → stitched 6-view character sheet + orbit video |
| `MiniMaxH3-Image-Txt2Img.json` | **H3-Image T2I**: text → still (QwenVL enhancer presets, wildcards, native res up to 16MP) |
| `MiniMaxH3-Image-Edit.json` | **H3-Image Edit**: source image(s) + instruction → edited still |
| `MiniMaxH3-RelayVSR-Upscale-x2.json` | **Video x2 upscale**: RelayVSR 1-step DiT + Flash VAE — any clip, exact 2x, audio passthrough |
| `MiniMaxH3-Character-Swap.json` | **Character swap**: source video + ref image → swap the masked person (SAM3 track + h3-relay windows), keeps scene/other people/original audio |

## Requirements

- **GPU**: 96GB class (`BLACKWELL_96` pool). The 32B text encoder + video DiT + RelayVSR need the headroom.
- **Network volume**: ≥160GB at `/runpod-volume`. Models auto-download from `models-manifest.txt` (~122GB). Disable with `VOLUME_AUTOPOPULATE=false`.
- **CUDA**: 13.0+ hosts.

## Model stack (auto-provisioned)

- Video DiTs: `PRISM_DMAD_PDMD_int8` (Singularity x 10Eros + DMAD/PDMD distill) + `Sulphur3_10ErosMax_SingularityV2_TriPRISM_dmad_pdmd_realism_int8_convrot` — 8-step distilled, pick per job via `config`
- H3-Image: `minimax_h3_image_pruned_int8_convrot` DiT + `minimax_h3_image_vae_fp16` VAE (`Comfy-Org/MiniMax-H3-Image`)
- Text encoder: `qwen3vl_32b_heretic_minimax_h3_nvfp4` (Momoking)
- VAEs: video fp16 + audio fp32, `taeh3` preview, `relayvsr_flash_vae_x2_fp32`
- ForgeEnhance: `relayvsr_x2_lightx2v_int8_convrot` (x2 upscale) + `rife_v4.26` (48fps interpolation) + `4xUltrasharp_4xUltrasharpV10`
- Detailer/aux: `sam3.1_multiplex_fp16`, `pimpmypony_pmpReforged`, `birefnet_v2_dis5k_bf16` (CharSheet cutout)
- LoRAs: `h3_character_swap_v1.5` (character swap) + `minimax_h3_fl2v_turbo_8step` (FL2V turbo)
- Enhancer LLM: `qwen35-9b-heretic-forge-Q6_K` GGUF + mmproj (QwenVL enhancer + the NG Director's AI routes)

## Job input

```json
{
  "input": {
    "workflow": "MiniMaxH3-I2VA.json",
    "prompt": "she turns from the window, hair catching the golden light",
    "seconds": 6,
    "images": ["<base64 or https>"],
    "config": "prism_dmad_fl2va_r2va",
    "image_size": "1344x768",
    "upscale": true,
    "rife": true
  }
}
```

- `config` presets — `prism_dmad_fl2va_r2va` or `triprism_dmad_fl2va_r2va` — swap DiT/sampler/shift (legacy names still accepted as aliases)
- `post_processing` — `passthrough` / `upscale` (RelayVSR x2) / `rife` (48fps interp) / `upscale_rife` — the ForgeEnhance node mode; legacy `upscale`/`rife` bools still honored. With RIFE off the fps-multiplied saver is dropped (it would only double the speed)
- `image_size` / `video_size` — `auto` (PVR follows the input) or explicit `WxH` (`1344x768`, `1184x864`, …)
- `enhance` / `vl_preset` — QwenVL caption expansion; `enhance: false` flips the node's `passthrough`
- `seed`, `live_preview` — per-job seed; live preview rides the baked `NGH3Preview` node (disabling bypasses it)
- **RelayVSR** (`MiniMaxH3-RelayVSR-Upscale-x2.json`): `video` = input clip; output is exactly 2x, audio passthrough, MP4 out (H.264 / H.265 10-bit via the baked save state)
- **CharSheet** (`MiniMaxH3-CharSheet.json`): `images` = 1 reference; output is the stitched sheet + orbit video. Sampler widgets are patchable via `parameters` as `278:<widget>`
- **Character Swap** (`MiniMaxH3-Character-Swap.json`): `video` = source performance, `images` = 1 character ref, `prompt` = swap instruction (`<Video 1>`/`<Picture 1>` refs). `parameters` extras: `subject:text` (SAM3 who-to-mask), `prepare:resolution` (480/768), `select:selection`/`select:index`, `expand_mask:expansion_px`, `adapter:strength_model`
- `"action": "health"` — status + workflow list, no generation
- **Large media** (>~7MB, RunPod's 10MiB job-body cap): stage via `{"op": "media_put", "name": "clip.mp4", "offset": N, "data": "<b64 chunk>"}` (offset-written on the shared volume) then pass `vol:clip.mp4` as the media value; `{"op": "media_delete", "name"}` removes it

## Custom nodes baked in

`ComfyUI-ForgePack` (ForgeEnhance / RelayVSR / RIFE) · `ComfyUI-QwenVL-Mod` · `ComfyUI-MiniMaxH3-Director-Enhanced` (NG Director + NGH3Preview) · `ComfyUI-CharSheet` · `ComfyUI-TagForge` · `ComfyUI-PerfectVideoResolution` · `ComfyUI-Pixaroma` · `ComfyUI-HuggingFace` · `h3-relay` (Character-Swap-Relay windowing)

## Companion stack

- 🖼 Image sibling: [huchukato/runpod-qwen21](https://github.com/huchukato/runpod-qwen21) (Qwen Image 2.1 T2I/Edit + Pony)
- 🎬 Video sibling: [huchukato/runpod-ltx-25](https://github.com/huchukato/runpod-ltx-25) (LTX-2.5 + Director)
- 🏠 App: [ForgeHub](https://github.com/huchukato/ForgeHub) — one UI for all endpoints
- 📦 Templates + provisioning: [ComfyUI-Garage](https://github.com/huchukato/ComfyUI-Garage)
- 🤗 QwenVL presets + wildcards sync from Garage at boot

*MIT licensed — MiniMax H3 weights are subject to their own license.*
