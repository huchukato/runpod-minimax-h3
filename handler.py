"""RunPod serverless handler for the MiniMax-H3 ComfyUI stack.

Boots ComfyUI once per worker, then each job picks a workflow template by name,
patches its widgets (prompt / camera_tag / duration / unet config), uploads any
input media, queues the prompt, and returns the produced media as base64.

Job input:
  {
    "workflow": "MiniMaxH3-Turbo-R2VA-GGUF.json",   # synced from ForgeHub at boot
    "prompt":   "...",                             # enhancer/directive text
    "config":   "prism_dmad_fl2va_r2va|triprism_dmad_fl2va_r2va|triprism_fl2va",
    "camera_tag": "[ORBIT]",                       # optional
    "seconds":  6,                                 # optional duration override
    "images":   ["https://... or base64"],         # optional, fills LoadImage nodes in id order
    "video":    "https://... or base64"            # optional, fills VHS_LoadVideo
  }
"""

import asyncio
import base64
import glob
import json
import os
import random
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
import urllib.parse
import uuid
from pathlib import Path

import runpod

import v2_patch as v2

COMFY_DIR = os.environ.get("COMFYUI_DIR", "/workspace/runpod-slim/ComfyUI")
COMFY_URL = "http://127.0.0.1:8188"
WORKFLOWS_DIR = Path(os.environ.get("WORKFLOWS_DIR", "/opt/workflows"))
JOB_TIMEOUT_S = int(os.environ.get("JOB_TIMEOUT_S", "1800"))

# Workflows boot-synced from the ForgeHub repo override the baked copies, so a
# workflow edit lands at the next cold boot without rebuilding the image.
FH_REPO = os.environ.get("FORGEHUB_REPO", "huchukato/ForgeHub")
FH_BRANCH = os.environ.get("FORGEHUB_BRANCH", "main")
FH_ENDPOINT = os.environ.get("FORGEHUB_ENDPOINT_NAME", "MiniMax H3")
WF_SYNC_DIR = Path(os.environ.get("WF_SYNC_DIR", "/tmp/forgehub-workflows"))
WF_SYNC_MANIFEST = WF_SYNC_DIR / ".manifest"

# Output delivery: base64 inline under these limits, S3 offload above them.
# RunPod's job-done callback drops results over ~20MB, so keep headroom.
INLINE_MAX = int(os.environ.get("OUTPUT_INLINE_MAX_MB", "10")) * 1024 * 1024
INLINE_BUDGET = int(os.environ.get("OUTPUT_INLINE_BUDGET_MB", "15")) * 1024 * 1024
S3_PREFIX = os.environ.get("S3_OUTPUT_PREFIX", "outputs")

# serverless-entrypoint.sh materializes ComfyUI and populates the volume in a
# background subshell so this worker registers immediately; ComfyUI boot waits
# for the prep-done marker it drops. Set COMFY_PREP_TIMEOUT_S=0 to skip the wait
# (e.g. running handler.py directly without the entrypoint).
PREP_DONE = os.environ.get("PREP_DONE", "/tmp/comfy-prep.done")
PREP_TIMEOUT_S = int(os.environ.get("COMFY_PREP_TIMEOUT_S", "900"))

# Config → unet filename needle + sampler values (mirrors chat_service.py _MINIMAX_CONFIGS)
MINIMAX_CONFIGS = {
    # PRISM DMAD/PDMD (Singularity x 10Eros + distill, no Sulphur): the benchmark
    # winner — sharpest video, best prompt adherence. 8 steps, euler/beta57, shift 12/3
    "prism_dmad_fl2va_r2va": {"unet": "PRISM_DMAD_PDMD_int8", "steps": 8, "sampler": "euler", "scheduler": "beta57",   "shift_video": 12.0, "shift_audio": 3.0, "lora": None, "tau": None, "sigma_off": True},
    # TriPRISM dmad_pdmd (Sulphur-3 x 10Eros x Singularity V2 + DMAD/PDMD + Realism baked):
    # the semi-real look, strongest on character-sheet refs. 8 steps, lcm/beta57
    # (recommended combo for the TriPRISM distilled merges, v1.2.0)
    "triprism_dmad_fl2va_r2va": {"unet": "TriPRISM_dmad",  "steps": 8, "sampler": "lcm", "scheduler": "beta57",   "shift_video": 12.0, "shift_audio": 3.0, "lora": None, "tau": None, "sigma_off": True},
    # 10Eros beta7 fix1: FL2VA base, 8-step turbo integrated, euler/simple, shift 12/3
    "10eros_fl2va_turbo": {"unet": "beta7_fix1",  "steps": 8, "sampler": "euler", "scheduler": "simple", "shift_video": 12.0, "shift_audio": 3.0, "lora": None, "tau": None},
    # TriPRISM dmad_pdmd (DMAD+PDMD + Realism baked): FL2VA backbone, 8 steps, lcm/beta57, shift 12/3
    "triprism_fl2va":     {"unet": "TriPRISM_dmad",   "steps": 8, "sampler": "lcm", "scheduler": "beta57", "shift_video": 12.0, "shift_audio": 3.0, "lora": None, "tau": None},
}

# Legacy preset names (pre-TriPRISM models) — aliases so clients still sending
# stale synced workflows keep working after the model swap.
CONFIG_ALIASES = {
    "turbofusion_r2va": "prism_dmad_fl2va_r2va",
    "prism_r2va_turbo": "prism_dmad_fl2va_r2va",
    "hybrid_fl2va_r2va_turbo": "triprism_fl2va",
}


def _http(path, payload=None, timeout=30):
    url = COMFY_URL + path
    try:
        if payload is None:
            return urllib.request.urlopen(url, timeout=timeout).read()
        req = urllib.request.Request(url, data=json.dumps(payload).encode(), headers={"Content-Type": "application/json"})
        return urllib.request.urlopen(req, timeout=timeout).read()
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="replace")[:2000]
        raise RuntimeError(f"ComfyUI {path} → HTTP {e.code}: {body}") from e


_BOOT_DONE = threading.Event()
_BOOT_ERR = None


def _boot_comfy():
    # Extra flags come from COMFYUI_EXTRA_ARGS (space-separated). Keep the
    # default empty: --fast/--use-sage-attention/--async-offload corrupt the
    # int8-convrot Qwen/MMh3 stacks (flat garbage output).
    cmd = [
        "python3", "main.py",
        "--listen", "127.0.0.1", "--port", "8188",
        "--disable-auto-launch",
        # triton kernels (kitchen) — safe on the int8-convrot stacks (NOT in the
        # corruption list, and the pods run these same models with it) — the
        # sage/fast/async-offload flags stay out, those corrupt the quantized
        # weights into flat garbage.
        "--enable-triton-backend",
    ] + os.environ.get("COMFYUI_EXTRA_ARGS", "").split()
    comfy_log = open("/workspace/comfy.log", "ab", buffering=0)
    proc = subprocess.Popen(cmd, cwd=COMFY_DIR, stdout=comfy_log, stderr=subprocess.STDOUT)
    deadline = time.time() + 600
    while time.time() < deadline:
        if proc.poll() is not None:
            raise RuntimeError("ComfyUI exited during boot")
        try:
            _http("/system_stats", timeout=5)
            return proc
        except Exception:
            time.sleep(2)
    raise RuntimeError("ComfyUI did not become ready in 600s")


def _sync_workflows():
    try:
        req = urllib.request.Request(
            f"https://api.github.com/repos/{FH_REPO}/git/trees/{FH_BRANCH}?recursive=1",
            headers={"Accept": "application/vnd.github+json", "User-Agent": "forgehub-worker"})
        tree = json.loads(urllib.request.urlopen(req, timeout=60).read())
        raw = lambda p: f"https://raw.githubusercontent.com/{FH_REPO}/{FH_BRANCH}/{urllib.parse.quote(p, safe='/')}"
        wanted = []
        for entry in sorted(tree.get("tree", []), key=lambda e: e["path"]):
            mp = entry["path"]
            if not (mp.startswith("workflows/") and mp.endswith(".meta.json")):
                continue
            meta = json.loads(urllib.request.urlopen(raw(mp), timeout=60).read())
            if meta.get("endpoint_name") == FH_ENDPOINT:
                rf = str(meta.get("remote_file") or "").strip()
                wanted.append(mp.rsplit("/", 1)[0] + "/" + rf if rf.endswith(".json")
                              else mp[:-len(".meta.json")] + ".json")
        WF_SYNC_DIR.mkdir(parents=True, exist_ok=True)
        names = set()
        for wp in wanted:
            name = Path(wp).name
            tmp = WF_SYNC_DIR / f"{name}.tmp"
            tmp.write_bytes(urllib.request.urlopen(raw(wp), timeout=120).read())
            os.replace(tmp, WF_SYNC_DIR / name)
            names.add(name)
        if WF_SYNC_MANIFEST.is_file():
            for stale in set(WF_SYNC_MANIFEST.read_text().split()) - names:
                (WF_SYNC_DIR / stale).unlink(missing_ok=True)
        WF_SYNC_MANIFEST.write_text("\n".join(sorted(names)) + "\n")
        print(f"[handler] workflow sync: {sorted(names)}", flush=True)
    except Exception as exc:
        print(f"[handler] workflow sync failed: {exc}", flush=True)


def _wait_prep():
    deadline = time.time() + PREP_TIMEOUT_S
    while not os.path.exists(PREP_DONE) and time.time() < deadline:
        time.sleep(2)


def _boot_in_bg():
    # ComfyUI boots on a daemon thread so the runpod handler is live (and the
    # `health` action answers) even while ComfyUI is still starting — or on
    # machines where it can't start at all (e.g. Hub test pods without the
    # network volume). Real jobs wait on _BOOT_DONE via _ensure_comfy().
    global _BOOT_ERR
    try:
        _sync_workflows()
        _wait_prep()
        _boot_comfy()
    except Exception as exc:
        _BOOT_ERR = exc
        print(f"[handler] ComfyUI boot failed: {exc}", flush=True)
    finally:
        _BOOT_DONE.set()


async def _ensure_comfy():
    await asyncio.to_thread(_BOOT_DONE.wait)
    if _BOOT_ERR is not None:
        raise RuntimeError(f"ComfyUI failed to boot: {_BOOT_ERR} (see /workspace/comfy.log)")


def _media_bytes(value):
    if isinstance(value, str):
        value = value.strip().strip("\"“”'")
        if value.startswith("http"):
            return urllib.request.urlopen(value, timeout=120).read()
        return base64.b64decode(value.encode("ascii", "ignore"))
    return base64.b64decode(value)


def _upload(filename, data):
    boundary = uuid.uuid4().hex
    body = (
        f"--{boundary}\r\nContent-Disposition: form-data; name=\"image\"; filename=\"{filename}\"\r\n"
        f"Content-Type: application/octet-stream\r\n\r\n"
    ).encode() + data + f"\r\n--{boundary}--\r\n".encode()
    req = urllib.request.Request(
        COMFY_URL + "/upload/image", data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    resp = json.loads(urllib.request.urlopen(req, timeout=300).read())
    return resp.get("name", filename)


def _load_workflow(name):
    """Workflow templates must be saved in ComfyUI *API format* (Export API),
    where every node is keyed by id and inputs carry widget names — the UI
    format's positional widgets_values can't be patched reliably."""
    dirs = [d for d in ([WF_SYNC_DIR, WORKFLOWS_DIR] if WF_SYNC_MANIFEST.is_file() else [WORKFLOWS_DIR]) if d.is_dir()]
    for base in dirs:
        path = base / name
        if not path.is_file():
            path = base / f"{name}.json"
        if path.is_file():
            break
    else:
        raise RuntimeError(f"workflow template not found: {name} (available: {sorted(p.name for d in dirs for p in d.glob('*.json'))})")
    wf = json.loads(path.read_text())
    if "nodes" in wf:
        raise RuntimeError(f"{name} is a UI-format graph; re-export it with 'Export API' so widgets are named")
    return wf


def _comfy_route(path, payload, timeout=300):
    """POST to a ComfyUI HTTP route and return the JSON body, or {} on any failure.

    Used for the Director's QwenVL routes (analyze/enhance) — they run inside the
    ComfyUI process this handler booted, so localhost is all it takes. A route that
    is missing (older image without the Director node) degrades to {} and the
    caller falls back to the raw text.
    """
    try:
        return json.loads(_http(path, payload, timeout=timeout))
    except Exception as exc:
        print(f"[handler] {path} failed: {exc}", flush=True)
        return {}


def _job_style_text(job):
    """The form's Video style option rides as a job field: the "[TAG] - " prefix
    strips off the same way the prompt-prepend path does."""
    style_raw = str(job.get("style") or "").strip()
    return re.sub(r"^\[[^\]]*\]\s*-\s*", "", style_raw) if style_raw and style_raw != "None" else ""


def _director_timeline(job):
    """Build the Director's timeline_data from the ForgeHub form, or None.

    The form gives the charsheet (images[0]), the segment ideas one per line in
    `prompt`, an optional style prose in `global_prompt`, and `seconds` split evenly
    across the ideas. The subject description comes from the form or is auto-generated
    by the Analyze route; each idea is then expanded by the Enhance route — the same
    built-in QwenVL the canvas buttons use — when `enhance` is on (default).

    The charsheet travels INSIDE the timeline (subjects[0].images as b64) — the
    Director's API graph has no LoadImage; that is how load_ref_image_tensors reads it.
    """
    ideas = [l.strip() for l in str(job.get("prompt") or "").splitlines() if l.strip()]
    if not ideas:
        return None

    char_b64 = ""
    images = job.get("images") or []
    if images:
        raw = _media_bytes(images[0])
        if raw:
            char_b64 = base64.b64encode(raw).decode()

    # The resolved style text opens the global prompt — the enhance's style
    # context and the compiled prompt's first lines carry it.
    global_prompt = "\n".join(x for x in (_job_style_text(job), str(job.get("global_prompt") or "")) if x.strip())

    seconds = int(job.get("seconds") or 10)
    per = max(1, round(seconds / len(ideas)))

    subject_desc = (job.get("subject_description") or "").strip()
    retention = ""
    if not subject_desc and char_b64:
        res = _comfy_route("/minimax_director/analyze_character", {
            "image_b64": char_b64, "char_index": 0, "kind": "person",
            "provider": "qwenvl", "base_url": "", "model": "",
        })
        if res.get("status") == "success":
            subject_desc = res.get("description") or ""
            retention = res.get("retention_note") or ""

    fps = 24
    segments = []
    cursor = 0
    for idea in ideas:
        text = idea
        if job.get("enhance", True) and char_b64:
            res = _comfy_route("/minimax_director/enhance_segment", {
                "image_b64": char_b64, "segment_text": idea,
                "global_prompt": global_prompt,
                "provider": "qwenvl", "base_url": "", "model": "",
            })
            if res.get("status") == "success" and (res.get("text") or "").strip():
                text = res["text"].strip()
        segments.append({
            "id": uuid.uuid4().hex, "start": cursor * fps, "length": per * fps,
            "prompt": text, "type": "text", "isEndFrame": False,
        })
        cursor += per

    total = cursor * fps
    ref_raw = str(job.get("reference_mode") or "REF2VA")
    ref_mode = "OFF" if ref_raw.strip().lower().startswith("off") else "REF2VA"
    tdata = {
        "mainTrackEnabled": True, "audioTrackEnabled": True, "motionTrackEnabled": True,
        "propHeight": 90, "globalPropHeight": 126,
        "showFilenames": False, "showPromptZones": True,
        "overrideAudio": False, "inpaint_audio": True,
        "global_prompt": global_prompt,
        "retake_global_prompt": "",
        "overall_soundscape": job.get("overall_soundscape") or "",
        "non_diegetic_music": job.get("non_diegetic_music") or "",
        "prompt_override": "", "prompt_override_on": False,
        "retakeMode": False, "retakeStart": 0, "retakeLength": 0,
        "retakePrompt": "", "retakeStrength": 1, "retakeVideo": None,
        "normalStartFrame": 0, "normalDurationFrames": total,
        "reference_mode": ref_mode, "prompt_format": "minimax",
        "analyzeProvider": "qwenvl", "analyzeBaseUrl": "", "analyzeModel": "",
        "summary": job.get("summary") or "", "task_type_override": "",
        "subjectSlotCount": 1,
        "subjects": [{
            "description": subject_desc, "retentionNote": retention,
            "images": ([{"b64": char_b64}] if char_b64 else []),
        }],
        "segments": segments, "motionSegments": [], "audioSegments": [],
    }
    return json.dumps(tdata), total


def _patch(prompt, job):
    director_nodes = [n for n in prompt.values()
                      if n.get("class_type") == "MiniMaxH3DirectorCS"]
    # Two Director flows: Native (the timeline owns the text — build it from the
    # form) and Storyboard (the in-graph QwenVL feeds external_prompt and the refs
    # ride the ref_images socket — the existing heuristics cover it; only the
    # window follows `seconds`). Injecting a timeline into the Storyboard would
    # double the references (subject b64 + socket), so it gets window-only.
    native_director = any(
        not isinstance(n.get("inputs", {}).get("external_prompt"), list)
        for n in director_nodes)
    director = _director_timeline(job) if native_director else None
    director_tdata, director_total = director if director else (None, 0)
    # The Director graphs carry their own two unets; the config preset's unet
    # needle would rewrite both to one model — keep the preset's sampler/LoRA
    # parts but blind the needle.
    # Meta selects may send pretty-tagged values ("[PRISM DMAD FL2VA R2VA] - prism_dmad_fl2va_r2va")
    # — strip the display tag before the lookup; plain keys still resolve directly.
    req = re.sub(r"^\[[^\]]*\]\s*-\s*", "", str(job.get("config") or "")) or None
    cfg = req and (MINIMAX_CONFIGS.get(req) or MINIMAX_CONFIGS.get(CONFIG_ALIASES.get(req)))
    if director_nodes and cfg:
        cfg = {**cfg, "unet": None}
    base = re.sub(r"[^\w.-]+", "-", str(job.get("job_name") or f"job_{uuid.uuid4().hex[:8]}")).strip("-")
    images = [_upload(f"{base}_{i}.png", _media_bytes(v)) for i, v in enumerate(job.get("images") or [])]
    video_name = None
    if job.get("video"):
        video_name = _upload(f"{base}.mp4", _media_bytes(job["video"]))
    audio_name = None
    if job.get("audio"):
        audio_name = _upload(f"{base}.wav", _media_bytes(job["audio"]))
    # V2: explicit media_targets bind uploads to exact nodes; the sequential
    # loop below only covers the kinds left unbound (legacy jobs: none bound).
    bound_kinds = v2.apply_media_targets(prompt, job.get("media_targets"), images, video_name, audio_name)

    def _find_file(kind, needle):
        """Locate a model file under the volume + local model dirs."""
        hits = sorted(
            h for pat in (f"/runpod-volume/models/{kind}/**/*", f"{COMFY_DIR}/models/{kind}/**/*")
            for h in glob.glob(pat, recursive=True)
            if needle.lower() in Path(h).name.lower())
        # "fl2va"/"ref2va" needles must not grab 10Eros files which also contain them
        if needle.lower() in ("fl2va", "ref2va"):
            hits = [h for h in hits if "eros" not in Path(h).name.lower()] or hits
        return Path(hits[0]).name if hits else None

    def _strlist(v):
        if isinstance(v, str):
            return [s.strip() for s in re.split(r"[\n,]+", v) if s.strip()]
        return [str(x) for x in v] if isinstance(v, (list, tuple)) else []

    # NG Director multi-reference: the connector autogrows context_image.image_N
    # inputs (up to 15) — clone the context node per extra upload and apply the
    # per-reference names/descriptions the app sends alongside the images.
    ctx_ids = [nid for nid, n in prompt.items() if n.get("class_type") == "NGContextImage"]
    conn = next((n for n in prompt.values() if n.get("class_type") == "NGContextConnector"), None)
    if ctx_ids and conn is not None:
        names, descs = _strlist(job.get("context_names")), _strlist(job.get("context_descriptions"))
        for i in range(len(ctx_ids), min(len(images), 15)):
            nid = f"__ctx{i}"
            while nid in prompt:
                nid += "_"
            node = json.loads(json.dumps(prompt[ctx_ids[-1]]))
            node["inputs"]["name"] = names[i] if i < len(names) and names[i] else f"ref{i + 1}"
            node["inputs"]["context_id"] = f"ctx_{nid.replace('_', '')}"
            prompt[nid] = node
            conn["inputs"][f"context_image.image_{i}"] = [nid, 0]
            ctx_ids.append(nid)
        for i, nid in enumerate(ctx_ids):
            inp = prompt[nid]["inputs"]
            if i < len(names) and names[i]:
                inp["name"] = names[i]
            if i < len(descs) and descs[i]:
                inp["description"] = descs[i]

    img_idx = 0
    drop_lora = None
    sigma_off = {}
    for nid, node in prompt.items():
        ct = node.get("class_type", "")
        inp = node.get("inputs", {})

        if ("LoadImage" in ct or ct == "NGContextImage") and "images" not in bound_kinds:
            if img_idx < len(images):
                inp["image"] = images[img_idx]
                if "LoadImageMiniState" in inp:
                    inp["LoadImageMiniState"] = images[img_idx]
                if "LoadImagePixState" in inp:
                    try:
                        state = json.loads(inp["LoadImagePixState"])
                        state["orig_name"] = images[img_idx]
                        inp["LoadImagePixState"] = json.dumps(state)
                    except Exception:
                        inp.pop("LoadImagePixState", None)
                img_idx += 1
        elif "LoadVideo" in ct and video_name and "video" not in bound_kinds:
            # core LoadVideo takes "file"; VHS_LoadVideo takes "video"
            inp["file" if ct == "LoadVideo" else "video"] = video_name
        if ct == "MiniMaxH3DirectorCS" and director_nodes:
            # Native: inject the form-built timeline. Storyboard: leave the baked
            # one (its refs come from the socket). Either way the window follows
            # the timeline's total, or `seconds` when no timeline was built.
            if director_tdata is not None:
                inp["timeline_data"] = director_tdata
            total = director_total or (int(job["seconds"]) * 24 if job.get("seconds") else 0)
            if total:
                for wkey, val in (("start_frame", 0), ("end_frame", total),
                                  ("duration_frames", total),
                                  ("start_second", 0), ("duration_seconds", total / 24)):
                    if wkey in inp:
                        inp[wkey] = val
            if director_tdata is not None:
                continue
        if director_tdata is None and job.get("prompt") is not None and "prompt" in inp and not isinstance(inp["prompt"], list):
            inp["prompt"] = job["prompt"]
        if director_tdata is None and job.get("prompt") is not None and ct == "WildcardProcessor":
            inp["text"] = job["prompt"]
            inp["populated_text"] = job["prompt"]
        if director_tdata is None and job.get("prompt") is not None and ct == "PrimitiveStringMultiline" \
                and "value" in inp and not isinstance(inp.get("value"), list):
            inp["value"] = job["prompt"]
        if director_tdata is None and job.get("camera_tag") and "camera_tag" in inp:
            inp["camera_tag"] = job["camera_tag"]
        if director_tdata is None and job.get("vl_preset"):
            for wkey in ("preset_prompt", "enhancement_style"):
                if wkey in inp:
                    inp[wkey] = job["vl_preset"]
        if director_tdata is None and "passthrough" in inp:
            inp["passthrough"] = job.get("enhance") is False
        # Storyboard: the QwenVL feeds external_prompt, so the style directive
        # cannot ride the global prompt — a StringConcatenate node prepends it
        # verbatim to the compiled prompt instead of letting the VLM weave it in.
        if director_nodes and director_tdata is None and ct == "StringConcatenate" \
                and "string_a" in inp and not isinstance(inp["string_a"], list):
            inp["string_a"] = _job_style_text(job)
        if director_tdata is None and job.get("seconds"):
            sec = int(job["seconds"])
            if "duration" in inp:
                inp["duration"] = f"{sec}s"
            elif "length" in inp and not isinstance(inp["length"], list):
                inp["length"] = sec * 24
            elif "value" in inp and ct.startswith("Primitive"):
                inp["value"] = sec
        if ct == "PixaromaDuration" and job.get("seconds"):
            try:
                state = json.loads(inp.get("DurationState") or "{}")
            except Exception:
                state = {}
            state["seconds"] = int(job["seconds"])
            inp["DurationState"] = json.dumps(state)
        if ct == "PixaromaLongestSide":
            size_raw = str(job.get("image_size") or job.get("video_size") or job.get("longest_side") or "").strip()
            if size_raw:
                try:
                    state = json.loads(inp.get("LongestSideState") or "{}")
                except Exception:
                    state = {}
                if size_raw.lower().startswith("auto"):
                    state["ratio"] = "keep"
                else:
                    m = re.match(r"(\d+)\s*x\s*(\d+)(?:\s*\(([^)]+)\))?", size_raw)
                    if m:
                        w, h = int(m.group(1)), int(m.group(2))
                        state["size"] = max(w, h)
                        state["ratio"] = m.group(3) or f"{w}:{h}"
                    else:
                        try:
                            state["size"] = int(size_raw)
                        except ValueError:
                            pass
                inp["LongestSideState"] = json.dumps(state)
        if ct == "PixaromaLoadAudio" and audio_name:
            try:
                state = json.loads(inp.get("LoadAudioState") or "{}")
            except Exception:
                state = {}
            state["file"] = audio_name
            if job.get("seconds"):
                state["length"] = int(job["seconds"])
            inp["LoadAudioState"] = json.dumps(state)
        if ct == "PixaromaFindReplace" and "FindReplaceState" in inp:
            # Each rule's [TOKEN] maps to the job param of the same name —
            # [WORDS] -> words — which ForgeHub already wildcard-expanded.
            try:
                state = json.loads(inp["FindReplaceState"])
            except Exception:
                state = {}
            for rule in state.get("rules") or []:
                key = str(rule.get("find") or "").strip("[]").lower()
                if key and job.get(key):
                    rule["replace"] = str(job[key])
            inp["FindReplaceState"] = json.dumps(state)
        if "lora_name" in inp:
            cur_lora = str(inp.get("lora_name", "")).lower()
            if any(k in cur_lora for k in ("realism", "character_swap", "cinematic")):
                # Style LoRA slot (Singularity recipe): job.lora =
                # none | char_swap | cinematic. Disabled/missing → drop the
                # node entirely below (ComfyUI validates lora_name even at
                # strength 0), so mark it for removal.
                sel = job.get("lora") or "none"
                if sel == "realism":
                    sel = "none"
                drop_lora = nid
                if sel != "none":
                    needle = {"char_swap": "character_swap", "cinematic": "cinematic"}.get(sel, sel)
                    found = _find_file("loras", needle)
                    if not found:
                        raise RuntimeError(f"Style LoRA '{sel}' not found on the volume")
                    inp["lora_name"] = found
                    try:
                        strength = min(max(float(job.get("lora_strength") or 1.0), 0.0), 2.0)
                    except (TypeError, ValueError):
                        strength = 1.0
                    for skey in ("strength_model", "strength_clip"):
                        if skey in inp:
                            inp[skey] = strength
            elif cfg is not None:
                if cfg["lora"]:
                    found = _find_file("loras", cfg["lora"])
                    if found:
                        inp["lora_name"] = found
                        for skey in ("strength_model", "strength_clip"):
                            if skey in inp:
                                inp[skey] = 1.0
                else:
                    for skey in ("strength_model", "strength_clip"):
                        if skey in inp:
                            inp[skey] = 0.0
        elif cfg is not None and cfg.get("unet") and "unet_name" in inp:  # MiniMax H3 generator/enhancer node
            needle = cfg["unet"]
            if needle.lower() not in str(inp.get("unet_name", "")).lower():
                found = _find_file("unet", needle) or _find_file("diffusion_models", needle)
                if found:
                    inp["unet_name"] = found
            for wkey, ckey in (("steps", "steps"), ("sampler_name", "sampler"), ("scheduler", "scheduler"),
                               ("shift_video", "shift_video"), ("shift_audio", "shift_audio")):
                if wkey in inp and not isinstance(inp[wkey], list):
                    inp[wkey] = cfg[ckey]
            if cfg.get("tau") and "tau" in inp:
                inp["tau"] = cfg["tau"]
        if cfg is not None:
            # Sampler/step/shift values live on dedicated nodes, not on the
            # unet loader — patch them by class_type or the preset would only
            # swap weights/LoRA while the template settings silently win.
            if ct == "KSamplerSelect" and "sampler_name" in inp:
                inp["sampler_name"] = cfg["sampler"]
            elif ct == "BasicScheduler":
                for wkey in ("steps", "scheduler"):
                    if wkey in inp:
                        inp[wkey] = cfg[wkey]
            elif ct == "NGH3Director":
                # The NG Director carries sampling on its own widgets, not on
                # dedicated nodes — the preset lands here instead.
                for wkey, ckey in (("steps", "steps"), ("sampler_name", "sampler"), ("scheduler", "scheduler"),
                                   ("shift_video", "shift_video"), ("shift_audio", "shift_audio")):
                    if wkey in inp and not isinstance(inp[wkey], list):
                        inp[wkey] = cfg[ckey]
            elif ct == "MiniMaxH3SigmaShift":
                if cfg.get("sigma_off"):
                    # API format ignores UI bypass modes — physically remove
                    # the node and rewire its consumers to its model source.
                    sigma_off[nid] = inp.get("model")
                else:
                    for wkey in ("shift_video", "shift_audio"):
                        if wkey in inp:
                            inp[wkey] = cfg[wkey]
    if sigma_off:
        for nid in sigma_off:
            del prompt[nid]
        for n in prompt.values():
            for k, v in n.get("inputs", {}).items():
                if isinstance(v, list) and v and v[0] in sigma_off:
                    n["inputs"][k] = sigma_off[v[0]]
    # LoadImage nodes left on the template filename (fewer uploads than loaders —
    # e.g. single-image edits with an optional image2) would fail validation;
    # drop them and unlink their consumers instead.
    uploaded = set(images)
    dead = [nid for nid, n in prompt.items()
            if ("LoadImage" in n.get("class_type", "") or n.get("class_type") == "NGContextImage")
            and n.get("inputs", {}).get("image") not in uploaded]
    # Same for reference video loaders left on their template value when the
    # job carries no video (R2VA recipes have an optional ref_videos input).
    dead += [nid for nid, n in prompt.items()
             if "LoadVideo" in n.get("class_type", "")
             and n.get("inputs", {}).get("file" if n.get("class_type") == "LoadVideo" else "video") != video_name]
    if dead:
        while dead:
            for nid in dead:
                del prompt[nid]
            emptied = []
            for nid, n in prompt.items():
                for k in [k for k, v in n.get("inputs", {}).items()
                          if isinstance(v, list) and v and v[0] in dead]:
                    del n["inputs"][k]
                if not n["inputs"]:
                    emptied.append(nid)
            # Cascade: nodes left with zero inputs after unlinking (e.g. a
            # PixaromaImageInfo whose only input was a dropped loader) would
            # fail validation on required inputs — drop them too.
            dead = emptied
    if drop_lora is not None:
        # Rewire the dropped style LoRA's consumers to its model source.
        src = prompt[drop_lora].get("inputs", {}).get("model")
        del prompt[drop_lora]
        if isinstance(src, list):
            for n in prompt.values():
                for k, v in n.get("inputs", {}).items():
                    if isinstance(v, list) and v and v[0] == drop_lora:
                        n["inputs"][k] = src
    # Post-processing toggles: the graph chain is  save.images <- rife.frames
    # <- upscale.images <- VAEDecode.  upscale=false rewires rife.frames to the
    # decoder output; rife=false rewires save.images to rife's own source.
    upscaler = next((n for n in prompt.values() if "upscaler_trt_model" in n.get("inputs", {})), None)
    rife = next((n for n in prompt.values() if "rife_trt_model" in n.get("inputs", {})), None)
    rife_id = next((k for k, v in prompt.items() if v is rife), None) if rife else None
    def _frames_input(n):
        return n.get("inputs", {}).get("video_frames") or n.get("inputs", {}).get("images")
    saver_id = next((k for k, n in prompt.items()
                     if rife_id is not None
                     and isinstance(_frames_input(n), list)
                     and _frames_input(n)
                     and _frames_input(n)[0] == rife_id), None)
    saver = prompt.get(saver_id) if saver_id else None
    if not job.get("upscale", True) and upscaler is not None and rife is not None:
        rife["inputs"]["frames"] = upscaler["inputs"]["images"]
    if not job.get("rife", True) and rife is not None and saver is not None:
        if "video_frames" in saver["inputs"]:
            # Pixaroma 48fps save on raw frames would duplicate the 24fps save —
            # drop the whole post branch (saver, rife, upscaler, model loaders)
            upscaler_id = next((k for k, v in prompt.items() if v is upscaler), None)
            drop = {saver_id, rife_id, upscaler_id}
            for node in (upscaler, rife):
                if node:
                    for key in ("upscaler_trt_model", "rife_trt_model"):
                        ref = node["inputs"].get(key)
                        if isinstance(ref, list) and ref:
                            drop.add(ref[0])
            for k in drop:
                prompt.pop(k, None)
        else:
            saver["inputs"]["images"] = rife["inputs"]["frames"]
            # The VHS saver bakes 48 (the RIFE'd rate) — halve it. The Director's
            # CreateVideo takes fps as a LINK from the Director's own frame_rate
            # output, which is already the pre-RIFE rate: leave it alone.
            if "frame_rate" in saver["inputs"] and not isinstance(saver["inputs"]["frame_rate"], list):
                saver["inputs"]["frame_rate"] = saver["inputs"]["frame_rate"] // int(rife["inputs"].get("multiplier", 2) or 2)
    # Upscaler model / target overrides — the loader node feeds "upscaler_trt_model".
    upscaler_loader = next((n for n in prompt.values()
                            if n.get("class_type", "").endswith("LoadUpscalerTensorrtModel")), None)
    if upscaler_loader is not None and job.get("upscale_model"):
        upscaler_loader["inputs"]["model"] = job["upscale_model"]
    if upscaler is not None and job.get("upscale_target"):
        upscaler["inputs"]["resize_to"] = job["upscale_target"]
    # Output size: "1344x768" rewrites the size/latent state and syncs the
    # Qwen encoder's reference resolution to the long edge. The new Pixaroma
    # helper nodes (Sizes/Dropdown) replace the old PixaromaResolution node.
    # Dropdowns feeding a TextEncodeQwenImage21 "resolution" input only —
    # other PixaromaDropdown nodes may control unrelated widgets.
    enc_ids = {nid for nid, n in prompt.items()
               if n.get("class_type", "").startswith("TextEncodeQwenImage21")}
    dropdown_ids = set()
    for nid in enc_ids:
        res = prompt[nid].get("inputs", {}).get("resolution")
        if isinstance(res, list) and res and str(res[0]) in prompt:
            dropdown_ids.add(str(res[0]))
    job_size_raw = str(job.get("video_size") or job.get("image_size") or "")
    if job_size_raw.strip().lower().startswith("auto"):
        # "auto": the PVR keeps its baked behavior (use_image_aspect drives it);
        # the Director's canvas derives from the first timeline image (0x0).
        for node in prompt.values():
            if node.get("class_type") == "MiniMaxH3DirectorCS":
                inp = node.setdefault("inputs", {})
                inp["custom_width"], inp["custom_height"] = 0, 0
    m = re.match(r"(\d+)\s*x\s*(\d+)", job_size_raw)
    if m:
        w, h = int(m.group(1)), int(m.group(2))
        for nid, node in prompt.items():
            ct = node.get("class_type", "")
            inp = node.get("inputs", {})
            if ct == "PixaromaResolution":
                try:
                    state = json.loads(inp.get("ResolutionState") or "{}")
                except Exception:
                    state = {}
                state["w"], state["h"] = w, h
                inp["ResolutionState"] = json.dumps(state)
            elif ct == "PixaromaSizes":
                try:
                    state = json.loads(inp.get("SizesState") or "{}")
                except Exception:
                    state = {}
                state["w"], state["h"] = w, h
                inp["SizesState"] = json.dumps(state)
            elif ct == "EmptyLatentImagePresets":
                pw, ph = (w, h) if w >= h else (h, w)
                ratios = {
                    (1024, 1024): "1:1",
                    (1152, 896): "1.286:1",
                    (1216, 832): "1.46:1",
                    (1344, 768): "1.75:1",
                    (1536, 640): "2.4:1",
                }
                ratio = ratios.get((pw, ph))
                if ratio:
                    inp["dimensions"] = f"{pw} x {ph} ({ratio})"
                    inp["invert"] = h > w
            elif ct == "PixaromaDropdown" and str(nid) in dropdown_ids and inp.get("DropdownState"): 
                try:
                    state = json.loads(inp["DropdownState"])
                except Exception:
                    continue
                if state.get("type") == "int":
                    state["value"] = str(max(w, h))
                    inp["DropdownState"] = json.dumps(state)
            elif ct.startswith("TextEncodeQwenImage21") and isinstance(inp.get("resolution"), int):
                inp["resolution"] = max(w, h)
            elif ct == "MiniMaxH3DirectorCS":
                # the Director's own canvas: custom_width/height are its size widgets
                inp["custom_width"], inp["custom_height"] = w, h
            elif ct == "NGH3Director":
                inp["width"], inp["height"] = w, h
            elif ct == "ComfyUI-PerfectVideoResolution":
                # explicit size beats the tier labels: _parse_resolution falls
                # through to _parse_size for a "WxH" value. use_image_aspect off —
                # a picked size is literal; "auto" never reaches this branch.
                inp["resolution"] = f"{w}x{h}"
                inp["use_image_aspect"] = False
    # Explicit encoder resolution (job["resolution"]) overrides the
    # image_size-derived value on the PixaromaDropdown / direct int input.
    res_override = job.get("resolution")
    if res_override:
        try:
            res_value = str(int(res_override))
        except (TypeError, ValueError):
            res_value = str(res_override)
        for nid in dropdown_ids:
            inp = prompt[nid].setdefault("inputs", {})
            try:
                state = json.loads(inp.get("DropdownState") or "{}")
            except Exception:
                continue
            state["value"] = res_value
            inp["DropdownState"] = json.dumps(state)
        for nid in enc_ids:
            inp = prompt[nid].setdefault("inputs", {})
            if isinstance(inp.get("resolution"), int):
                inp["resolution"] = int(res_value)
    # Per-job seed: baked seeds would repeat identical results across jobs.
    # An explicit job["seed"] pins every seed consumer to the same value.
    job_seed = job.get("seed")
    if job_seed is None:
        job_seed = random.randrange(0, 2**32)
    for node in prompt.values():
        inp = node.get("inputs", {})
        class_type = node.get("class_type", "")
        node_seed = job_seed % (2**32)
        if class_type == "PixaromaSeed":
            inp["seed"] = node_seed
            try:
                state = json.loads(inp.get("SeedState") or "{}")
            except Exception:
                state = {}
            state["runSeed"] = node_seed
            inp["SeedState"] = json.dumps(state)
            continue
        for skey in ("seed", "noise_seed"):
            if isinstance(inp.get(skey), int) and not isinstance(inp.get(skey), bool):
                inp[skey] = node_seed
    # %date:fmt% tokens are resolved by the ComfyUI frontend only for widget
    # values — an API-format prompt reaches the nodes literally (VHS then saves
    # the raw token into the filename and /view 404s). Expand here with the
    # same field codes as Pixaroma's _expand_date_tokens.
    v2.replace_media_placeholders(prompt, images, video_name, audio_name)
    v2.prune_unfed_loaders(prompt, images, video_name, audio_name,
                           aggressive=bool(job.get("prune_unfed_loaders")))
    return v2.expand_date_tokens(prompt)


# --- Director NG ops ---------------------------------------------------------

_NG_PACK = os.path.join(COMFY_DIR, "custom_nodes", "ComfyUI-MiniMaxH3-Director-Enhanced")
# The NG AI routes take a ProviderConfig dict; qwenvl runs in-process (GGUF/HF
# via the QwenVL-Mod loader) — no server, no key.
_NG_PROVIDER = {
    "schema_version": 2, "provider": "qwenvl", "base_url": "",
    "model": "GGUF: qwen35-9b-heretic-forge-Q6_K.gguf",
    "api_key_env": "",
    "vision": True, "audio": False, "timeout_seconds": 600, "max_tokens": 2048,
    "keep_alive": 0, "temperature": 0.3, "top_p": 0.9, "top_k": 40,
    "min_p": 0.0, "frequency_penalty": 0.0, "presence_penalty": 0.0,
    "seed": 0, "fixed_seed": False,
}


def _strlist(v):
    if isinstance(v, str):
        return [s.strip() for s in re.split(r"[\n,]+", v) if s.strip()]
    return [str(x) for x in v] if isinstance(v, (list, tuple)) else []


def _ng_contexts(job):
    """Upload job images and build the {media, widgets} context cards the NG
    routes expect (same shape the editor's readContexts produces)."""
    names = _strlist(job.get("context_names"))
    descs = _strlist(job.get("context_descriptions"))
    contexts = []
    for i, value in enumerate(job.get("images") or []):
        fname = _upload(f"ngref_{i}.png", _media_bytes(value))
        name = names[i] if i < len(names) and names[i] else f"ref{i + 1}"
        widgets = {
            "image": fname, "name": name, "context_id": f"ctx_{name}",
            "description": descs[i] if i < len(descs) else "",
            "content": "character", "usage": "reference", "preserve": "high",
            "content_roles": '["character"]', "usage_roles": '["reference"]',
            "color": "#a774f2", "context_options": "", "subject_ids": "",
        }
        contexts.append({"media": "image", "widgets": widgets})
    return contexts


async def _director_ai(job):
    """"Make H3 prompt" server-side: analyze undescribed references, then the
    /ng/build_plan call the panel's button makes. Returns the shots document,
    sound/music and the analyzed descriptions for the form."""
    contexts = await asyncio.to_thread(_ng_contexts, job)
    provider = dict(_NG_PROVIDER)
    if str(job.get("ai_model") or "").strip():
        provider["model"] = str(job["ai_model"]).strip()
    analyzed = {}
    for entry in contexts:
        w = entry["widgets"]
        if str(w.get("description") or "").strip():
            analyzed[w["name"]] = w["description"]
            continue
        out = json.loads(await asyncio.to_thread(
            _http, "/ng/analyze", {"media": "image", "widgets": w, "provider": provider}, 600))
        if not out.get("ok"):
            return {"error": out.get("error") or "analyze failed"}
        sug = out.get("suggestion") or {}
        w["description"] = sug.get("description") or ""
        for k in ("content", "usage"):
            if sug.get(k):
                w[k] = sug[k]
        analyzed[w["name"]] = w["description"]
    director = {
        "idea": str(job.get("idea") or ""),
        "project_seconds": float(job.get("project_seconds") or job.get("seconds") or 20),
        "width": int(job.get("width") or 768), "height": int(job.get("height") or 1344),
        "mode": "ref2va" if contexts else "fl2va",
        "chunk_seconds": 0, "shots": str(job.get("shots") or ""),
        "soundscape": str(job.get("soundscape") or ""), "music": str(job.get("music") or ""),
    }
    quick = {
        "direction": str(job.get("direction") or "auto"),
        "speech": str(job.get("speech") or "none"),
        "language": str(job.get("language") or "English"),
        "preset": str(job.get("preset") or ""),
    }
    out = json.loads(await asyncio.to_thread(
        _http, "/ng/build_plan",
        {"director": director, "contexts": contexts, "provider": provider, "quick": quick}, 600))
    if not out.get("ok"):
        return {"error": out.get("error") or "build_plan failed"}
    sugg = out.get("suggestion") or {}
    # The planner can also return AI-written context descriptions keyed by name.
    if isinstance(sugg.get("descriptions"), dict):
        analyzed.update({k: v for k, v in sugg["descriptions"].items() if v})
    return {"suggestion": sugg, "descriptions": analyzed}


def _director_plan(job):
    """CPU-only shot/chunk preview: the pack's own planner (parse_shots +
    plan_project), no AI and no render — the pack lives in custom_nodes.
    Imported through a synthetic parent package because its modules use
    relative imports (`from ... import minimax_plan`)."""
    import types
    if "ngpack" not in sys.modules:
        pkg = types.ModuleType("ngpack")
        pkg.__path__ = [_NG_PACK]
        sys.modules["ngpack"] = pkg
    from ngpack.ng.core.chunks import ContinuityPlan
    from ngpack.ng.core.context import ContextItem, DirectorContext
    from ngpack.ng.core.frames import frames_to_seconds, seconds_to_frames
    from ngpack.ng.core.project import plan_project
    from ngpack.ng.core.shots import auto_shots, parse_shots
    names, descs = _strlist(job.get("context_names")), _strlist(job.get("context_descriptions"))
    items = tuple(ContextItem(id=f"ctx_{name}", name=name, media="image", source=f"{name}.png",
                              description=descs[i] if i < len(descs) else "")
                  for i, name in enumerate(names))
    director = DirectorContext(
        idea=str(job.get("idea") or ""),
        project_seconds=float(job.get("project_seconds") or job.get("seconds") or 20),
        width=int(job.get("width") or 768), height=int(job.get("height") or 1344),
        mode="ref2va", shots_text=str(job.get("shots") or ""),
        soundscape=str(job.get("soundscape") or ""), music=str(job.get("music") or ""),
        items=items)
    continuity = ContinuityPlan(mode="video_audio", video_frames=22, audio_frames=24)
    project = plan_project(director, float(job.get("chunk_seconds") or 0), continuity)
    final = project.context
    total = seconds_to_frames(final.project_seconds)
    shots = (parse_shots(final.shots_text, total)[0] if str(final.shots_text or "").strip()
             else auto_shots(final.idea, total))
    return {
        "shots": [{"index": s.index, "id": s.id,
                   "start_s": round(frames_to_seconds(s.start_f), 2),
                   "end_s": round(frames_to_seconds(s.end_f), 2),
                   "text": s.text} for s in shots],
        "chunks": [{"index": c.index,
                    "start_s": round(frames_to_seconds(c.story_start_f), 2),
                    "end_s": round(frames_to_seconds(c.story_end_f), 2)}
                   for c in project.plan.chunks],
        "issues": [{"code": i.code, "text": i.text, "ref": i.ref} for i in project.issues],
        "prompts": [c.to_dict() for c in project.compiled],
        "output": project.output,
    }


def _apply_node_params(prompt, params):
    """Apply generic {node_id:widget} patches, after the MMH3 presets."""
    for key, value in (params or {}).items():
        node_id, _, widget = key.rpartition(":")
        node = prompt.get(node_id)
        if isinstance(node, dict) and widget:
            node.setdefault("inputs", {})[widget] = value
    return prompt


def _interrupt_prompt(prompt_id):
    """Best-effort ComfyUI abort for a cancelled job: dequeue if pending,
    interrupt if mid-flight."""
    for path, payload in (("/queue", {"delete": [prompt_id]}), ("/interrupt", {})):
        try:
            _http(path, payload, timeout=5)
        except Exception as exc:
            print(f"[handler] {path} failed during cancel: {exc}", flush=True)



async def _watch_progress(job, client_id, prompt, ctx, reporter=None):
    """ComfyUI ws → RunPod progress updates: per-node step % folded into
    graph-wide progress (executed nodes / total nodes), forwarded to the job
    status as {pct, stage, step, of, done, total}. Binary ws frames and
    kj_preview_override events feed the live-preview reporter when present.
    Dies quietly if the ws can't connect — execution itself is unaffected."""
    import aiohttp
    ws_url = COMFY_URL.replace("http", "ws", 1) + f"/ws?clientId={client_id}"
    total = len(prompt)
    node_class = {nid: n.get("class_type", "") for nid, n in prompt.items()}
    done, stage, step, of, last = 0, "", 0, 0, 0.0
    try:
        async with aiohttp.ClientSession() as sess:
            async with sess.ws_connect(ws_url, heartbeat=30) as ws:
                async for msg in ws:
                    if msg.type == aiohttp.WSMsgType.BINARY:
                        if reporter is not None:
                            parsed = v2.parse_comfy_binary_preview(msg.data)
                            if parsed is not None:
                                data, mime, media = parsed
                                reporter.submit(data, mime_type=mime, media_type=media,
                                                meta={"stage": stage or "sampling",
                                                      "step": step or None, "of": of or None,
                                                      "message": "Preview"})
                        continue
                    if msg.type != aiohttp.WSMsgType.TEXT:
                        continue
                    try:
                        ev = json.loads(msg.data)
                    except ValueError:
                        continue
                    data = ev.get("data") or {}
                    et = ev.get("type")
                    pid = data.get("prompt_id")
                    if pid is not None and pid != ctx.get("prompt_id"):
                        continue
                    if et == "executing":
                        stage = node_class.get(data.get("node"), "")
                    elif et == "executed":
                        done += 1
                    elif et == "execution_cached":
                        done += len(data.get("nodes") or [])
                    elif et == "progress":
                        step, of = data.get("value") or 0, data.get("max") or 0
                    elif et == "kj_preview_override" and reporter is not None:
                        if data.get("step") == 0 and reporter.seq > 0:
                            continue
                        b64_data = (data.get("image") or data.get("b64")
                                    or data.get("video_b64") or data.get("image_b64") or data.get("data"))
                        raw = None
                        if isinstance(b64_data, str) and b64_data:
                            try:
                                raw = base64.b64decode(b64_data)
                            except Exception:
                                raw = None
                        elif data.get("filename"):
                            params = urllib.parse.urlencode({
                                "filename": data["filename"], "subfolder": data.get("subfolder", ""),
                                "type": data.get("type", "temp")})
                            try:
                                raw = await asyncio.to_thread(_http, f"/view?{params}", None, 30)
                            except Exception:
                                raw = None
                        if raw:
                            mime, media = v2.detect_media_mime(raw, data.get("mime") or data.get("mime_type"))
                            meta = {"stage": "sampling", "node_type": stage or None,
                                    "step": data.get("step"), "of": data.get("total"),
                                    "message": "Preview"}
                            if data.get("step") is not None and data.get("total"):
                                meta["pct"] = min(100, max(0, round(int(data["step"]) / max(1, int(data["total"])) * 100)))
                            reporter.submit(raw, mime_type=mime, media_type=media, meta=meta)
                        continue
                    elif et == "minimax_h3_preview" and reporter is not None:
                        frames = data.get("frames")
                        raw = None
                        if isinstance(frames, list) and frames:
                            try:
                                raw = base64.b64decode(frames[-1])
                            except Exception:
                                raw = None
                        if raw:
                            meta = {"stage": "sampling", "node_type": stage or None,
                                    "step": data.get("step"), "of": data.get("total_steps"),
                                    "message": "Preview"}
                            if data.get("step") is not None and data.get("total_steps"):
                                meta["pct"] = min(100, max(0, round(int(data["step"]) / max(1, int(data["total_steps"])) * 100)))
                            reporter.submit(raw, mime_type="image/jpeg", media_type="image", meta=meta)
                        continue
                    else:
                        continue
                    now = time.time()
                    if now - last < 0.5:
                        continue
                    last = now
                    frac = step / of if of else 0
                    runpod.serverless.progress_update(job, {
                        "pct": round(min((done + frac) / total * 100, 99.9), 1),
                        "stage": stage, "step": step, "of": of,
                        "done": done, "total": total})
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        print(f"[handler] progress watcher ended: {exc}", flush=True)


async def _queue_and_wait(prompt, job):
    # Async + awaited sleeps: the runpod SDK stops a job by cancelling its
    # task, so the CancelledError can only be delivered at an await — a sync
    # handler would freeze the event loop and never see the stop signal.
    client_id = uuid.uuid4().hex
    ctx = {"prompt_id": None}
    reporter = v2.PreviewReporter(
        lambda payload, force=False: runpod.serverless.progress_update(job, payload),
        lambda filename, data: _emit_file(filename, data, job, [0]))
    watcher = asyncio.ensure_future(_watch_progress(job, client_id, prompt, ctx, reporter))
    resp = json.loads(await asyncio.to_thread(
        _http, "/prompt", {"prompt": prompt, "client_id": client_id}, 60))
    ctx["prompt_id"] = prompt_id = resp["prompt_id"]
    deadline = time.time() + JOB_TIMEOUT_S
    try:
        while time.time() < deadline:
            hist = json.loads(await asyncio.to_thread(_http, f"/history/{prompt_id}", None, 30))
            entry = hist.get(prompt_id)
            if entry and entry.get("status", {}).get("status_str") == "error":
                msgs = [str(m) for m in entry.get("status", {}).get("messages", [])]
                raise RuntimeError(f"ComfyUI job failed: {' | '.join(msgs)[:800]}")
            if entry and entry.get("status", {}).get("completed"):
                return entry
            await asyncio.sleep(3)
    except asyncio.CancelledError:
        # Even if this await gets cancelled again, the orphan thread still
        # completes and ComfyUI gets interrupted.
        await asyncio.to_thread(_interrupt_prompt, prompt_id)
        raise
    finally:
        watcher.cancel()
    raise TimeoutError(f"prompt {prompt_id} exceeded {JOB_TIMEOUT_S}s")


def _s3_cfg(job):
    cfg = job.get("s3Config") or (job.get("input") or {}).get("s3Config")
    if isinstance(cfg, dict) and cfg.get("endpointUrl") and cfg.get("accessId"):
        return cfg
    return None


def _s3_client(cfg):
    import boto3
    from botocore.config import Config
    host = urllib.parse.urlparse(cfg["endpointUrl"]).netloc
    region = cfg.get("region") or host.split(".", 1)[0].removeprefix("s3api-") or "us-east-1"
    return boto3.client(
        "s3",
        endpoint_url=cfg["endpointUrl"],
        aws_access_key_id=cfg["accessId"],
        aws_secret_access_key=cfg["accessSecret"],
        region_name=region,
        config=Config(s3={"addressing_style": "path"}),
    )


def _emit_file(filename, data, job, inline_used):
    """Small outputs inline as b64; large ones upload to the job's s3Config
    storage (e.g. the RunPod network volume S3 API) and return a presigned URL."""
    oversized = len(data) > INLINE_MAX or inline_used[0] + len(data) > INLINE_BUDGET
    s3c = _s3_cfg(job)
    if oversized and s3c:
        try:
            key = f"{S3_PREFIX}/{job.get('id', 'job')}/{filename}"
            client = _s3_client(s3c)
            client.put_object(Bucket=s3c["bucketName"], Key=key, Body=data)
            url = client.generate_presigned_url(
                "get_object",
                Params={"Bucket": s3c["bucketName"], "Key": key},
                ExpiresIn=int(os.environ.get("S3_URL_TTL_S", "3600")),
            )
            print(f"[handler] {filename} -> s3://{s3c['bucketName']}/{key} ({len(data)/1e6:.1f}MB)", flush=True)
            return {"filename": filename, "url": url}
        except Exception as e:
            print(f"[handler] s3 upload failed for {filename}: {e} — falling back to inline", flush=True)
    elif oversized:
        print(f"[handler] {filename}: {len(data)/1e6:.1f}MB over inline limit, no s3Config — result may be dropped by RunPod", flush=True)
    inline_used[0] += len(data)
    return {"filename": filename, "b64": base64.b64encode(data).decode()}


def _prune_volume_outputs(max_age_s=86400):
    """Drop stale volume output dirs — ForgeHub downloads right after the job."""
    root = Path("/runpod-volume") / S3_PREFIX
    cutoff = time.time() - max_age_s
    try:
        for d in root.iterdir():
            if d.is_dir() and d.stat().st_mtime < cutoff:
                shutil.rmtree(d, ignore_errors=True)
    except Exception:
        pass


def _collect_new_files(since_ts, job, inline_used):
    """Fallback: anything written under ComfyUI's output dir since the job ran."""
    out_dir = Path(COMFY_DIR) / "output"
    try:
        files = sorted(p for p in out_dir.rglob("*") if p.is_file() and p.stat().st_mtime >= since_ts)
    except Exception:
        return []
    out = []
    for p in files:
        if p.suffix.lower() not in (".png", ".jpg", ".jpeg", ".webp", ".mp4", ".webm", ".gif", ".wav", ".mp3", ".flac"):
            continue
        out.append(_emit_file(p.name, p.read_bytes(), job, inline_used))
    return out


def _collect_outputs(history_entry, prompt, job, inline_used):
    out, texts = [], {}
    for node_id, node_out in (history_entry.get("outputs") or {}).items():
        print(f"[handler] output node {node_id}: keys={list(node_out.keys())}", flush=True)
        for key in ("images", "gifs", "videos"):
            for item in node_out.get(key, []) or []:
                params = urllib.parse.urlencode({
                    "filename": item["filename"],
                    "subfolder": item.get("subfolder", ""),
                    "type": item.get("type", "output"),
                })
                data = _http(f"/view?{params}", timeout=300)
                out.append(_emit_file(item["filename"], data, job, inline_used))
        src = (prompt or {}).get(node_id, {}).get("inputs", {}).get("source")
        if not isinstance(src, list):  # only ShowText-style nodes carry live text
            continue
        for t in node_out.get("text", []) or []:  # ShowText nodes → prompt trace
            src_ct = (prompt or {}).get(str(src[0]), {}).get("class_type", "")
            label = "Wildcards expanded" if "Wildcard" in src_ct else "Final prompt (QwenVL)"
            texts[label] = t if isinstance(t, str) else str(t)
    return out, texts


# ── LoRA management ops (bypass the ComfyUI queue) ────────────────────────────
LORAS_DIR = "/runpod-volume/models/loras"


def _lora_list():
    out = []
    if os.path.isdir(LORAS_DIR):
        for name in sorted(os.listdir(LORAS_DIR)):
            p = os.path.join(LORAS_DIR, name)
            if os.path.isfile(p):
                st = os.stat(p)
                out.append({"name": name, "size": st.st_size, "mtime": int(st.st_mtime)})
    return out


def _lora_delete(inputs):
    name = os.path.basename(str(inputs.get("name") or ""))
    target = os.path.join(LORAS_DIR, name)
    if not name:
        raise RuntimeError("missing lora name")
    if not os.path.isfile(target):
        return {"deleted": name, "already_gone": True}
    os.remove(target)
    return {"deleted": name}


def _lora_repo(inputs):
    res = json.loads(_http("/api/huggingface/repo_tree", {
        "repo_id": inputs.get("repo") or "huchukato/garage",
        "path": inputs.get("path") or "loras",
        "revision": inputs.get("revision") or "main",
    }, timeout=60))
    return res


def _lora_download(inputs):
    url = (inputs.get("url") or "").strip()
    if not url:
        raise RuntimeError("lora_download: missing 'url'")
    payload = {"model_url_or_id": url, "model_type": "lora",
               "save_root": LORAS_DIR, "num_connections": 8}
    if inputs.get("filename"):
        payload["custom_filename"] = inputs["filename"]
    res = json.loads(_http("/api/huggingface/download", payload, timeout=60))
    dl_id = res.get("download_id")
    if not dl_id:
        raise RuntimeError(f"download rejected: {res}")
    deadline = time.time() + float(inputs.get("timeout", 480))
    while time.time() < deadline:
        time.sleep(3)
        st = json.loads(_http("/api/huggingface/status", timeout=30))
        for it in st.get("history", []):
            if it.get("id") != dl_id:
                continue
            if it.get("status") == "completed":
                return {"status": "completed", "id": dl_id}
            raise RuntimeError(f"download {it.get('status')}: {it.get('error')}")
    raise RuntimeError("download timed out")


# ── Diffusion-model management ops (bypass the ComfyUI queue) ────────────────
# The loader nodes resolve names across both dirs — list dedupes on name.
DM_DIRS = ("/runpod-volume/models/diffusion_models", "/runpod-volume/models/unet")
DM_SAVE_DIR = "/runpod-volume/models/diffusion_models"


def _dm_list():
    out, seen = [], set()
    for d in DM_DIRS:
        if os.path.isdir(d):
            for name in sorted(os.listdir(d)):
                p = os.path.join(d, name)
                if os.path.isfile(p) and name not in seen:
                    seen.add(name)
                    st = os.stat(p)
                    out.append({"name": name, "size": st.st_size, "mtime": int(st.st_mtime)})
    return out


def _dm_delete(inputs):
    name = os.path.basename(str(inputs.get("name") or ""))
    if not name:
        raise RuntimeError("missing diffusion model name")
    for d in DM_DIRS:
        target = os.path.join(d, name)
        if os.path.isfile(target):
            os.remove(target)
            return {"deleted": name}
    return {"deleted": name, "already_gone": True}


def _dm_download(inputs):
    url = (inputs.get("url") or "").strip()
    if not url:
        raise RuntimeError("dm_download: missing 'url'")
    payload = {"model_url_or_id": url, "model_type": "diffusion_models",
               "save_root": DM_SAVE_DIR, "num_connections": 8}
    if inputs.get("filename"):
        payload["custom_filename"] = inputs["filename"]
    res = json.loads(_http("/api/huggingface/download", payload, timeout=60))
    dl_id = res.get("download_id")
    if not dl_id:
        raise RuntimeError(f"download rejected: {res}")
    deadline = time.time() + float(inputs.get("timeout", 480))
    while time.time() < deadline:
        time.sleep(3)
        st = json.loads(_http("/api/huggingface/status", timeout=30))
        for it in st.get("history", []):
            if it.get("id") != dl_id:
                continue
            if it.get("status") == "completed":
                return {"status": "completed", "id": dl_id}
            raise RuntimeError(f"download {it.get('status')}: {it.get('error')}")
    raise RuntimeError("download timed out")


def _swap_diffusion_model(prompt, dm):
    # inputs.diffusion_model = unet filename on the volume → rewrite every
    # unet_name (generators AND Director's dual-unet graphs share the input).
    if not dm:
        return prompt
    for n in prompt.values():
        inp = n.get("inputs")
        if isinstance(inp, dict) and "unet_name" in inp:
            inp["unet_name"] = dm
    return prompt


# ── LoRA chain injection ──────────────────────────────────────────────────────
# inputs.loras = [{name, weight}] → insert a LoraLoader (or LoraLoaderModelOnly
# when no CLIP chain exists) right after the model/clip loaders, rewiring the
# consumers. No lora → prompt returned untouched.

_LORA_CT = ("LoraLoader", "LoraLoaderModelOnly", "LoraLoaderOnly")
_MODEL_ROOTS = {
    "CheckpointLoaderSimple", "CheckpointLoader", "unCLIPCheckpointLoader",
    "UNETLoader", "UNETLoaderGGUF", "UnetLoaderGGUF", "UNETLoaderGGUFAdvanced",
    "DiffusionModelLoader", "UNETLoaderQwenImage",
}
_CLIP_ROOTS = {
    "CLIPLoader", "CLIPLoaderGGUF", "DualCLIPLoader", "DualCLIPLoaderGGUF",
    "TripleCLIPLoader", "TripleCLIPLoaderGGUF", "QuadrupleCLIPLoader",
}


def _inject_loras(prompt, loras):
    if not loras:
        return prompt

    def is_lora_ct(ct):
        return "lora" in str(ct).lower()

    def consumers(nid, slot):
        return [(m, key) for m, node in prompt.items()
                for key, v in (node.get("inputs") or {}).items()
                if isinstance(v, list) and len(v) == 2 and v[0] == nid and v[1] == slot]

    def chain_end(root, in_key, out_slot):
        cur, seen = root, set()
        while cur[0] not in seen:
            seen.add(cur[0])
            nxt = [m for m, key in consumers(*cur)
                   if key == in_key and is_lora_ct(prompt[m].get("class_type", ""))]
            if not nxt:
                return cur
            cur = (nxt[0], out_slot)
        return cur

    model_roots = [nid for nid, n in prompt.items()
                   if n.get("class_type") in _MODEL_ROOTS]
    clip_roots = []
    for nid, n in prompt.items():
        ct = n.get("class_type", "")
        if ct in _CLIP_ROOTS:
            clip_roots.append((nid, 0))
        elif ct in {"CheckpointLoaderSimple", "CheckpointLoader", "unCLIPCheckpointLoader"}:
            clip_roots.append((nid, 1))
    if not model_roots:
        return prompt

    n = 0
    for mroot in model_roots:
        m_end = chain_end((mroot, 0), "model", 0)
        c_end = chain_end(clip_roots[0], "clip", 1) if clip_roots else None
        prev_m, prev_c = m_end, c_end
        last_id = None
        for entry in loras:
            if isinstance(entry, str):
                name, weight = entry, 1.0
            else:
                name = entry.get("name") or entry.get("lora_name")
                weight = float(entry.get("weight", entry.get("strength", 1.0)))
            if not name:
                continue
            n += 1
            nid = f"__lora{n}"
            while nid in prompt:
                nid += "_"
            if c_end:
                prompt[nid] = {"class_type": "LoraLoader", "inputs": {
                    "model": list(prev_m), "clip": list(prev_c),
                    "lora_name": name,
                    "strength_model": weight, "strength_clip": weight}}
                prev_m, prev_c = (nid, 0), (nid, 1)
            else:
                prompt[nid] = {"class_type": "LoraLoaderModelOnly", "inputs": {
                    "model": list(prev_m), "lora_name": name,
                    "strength_model": weight}}
                prev_m = (nid, 0)
            last_id = nid
        if not last_id:
            continue
        for m, key in consumers(*m_end):
            if m != last_id and not m.startswith("__lora"):
                prompt[m]["inputs"][key] = [last_id, 0]
        if c_end:
            for m, key in consumers(*c_end):
                if m != last_id and not m.startswith("__lora"):
                    prompt[m]["inputs"][key] = [last_id, 1]
    return prompt


async def handler(job):
    print(f"[handler] job {job.get('id')} received", flush=True)
    inputs = job.get("input") or {}
    if inputs.get("action") == "health":
        # Hub smoke test: answers 200 without touching ComfyUI or models, so it
        # also works on an endpoint deployed without the network volume.
        return {
            "status": "ok",
            "comfyui": "failed" if _BOOT_ERR else ("ready" if _BOOT_DONE.is_set() else "booting"),
            "comfyui_error": str(_BOOT_ERR) if _BOOT_ERR else None,
            "workflows": sorted({p.name for d in (WF_SYNC_DIR, WORKFLOWS_DIR) for p in d.glob("*.json")}),
            "volume_mounted": os.path.isdir("/runpod-volume"),
        }
    op = inputs.get("op")
    if op == "lora_list":
        return {"loras": _lora_list()}
    if op == "lora_delete":
        return _lora_delete(inputs)
    if op == "lora_repo":
        await _ensure_comfy()
        return await asyncio.to_thread(_lora_repo, inputs)
    if op == "lora_download":
        await _ensure_comfy()
        return await asyncio.to_thread(_lora_download, inputs)
    if op == "dm_list":
        return {"diffusion_models": _dm_list()}
    if op == "dm_delete":
        return _dm_delete(inputs)
    if op == "dm_download":
        await _ensure_comfy()
        return await asyncio.to_thread(_dm_download, inputs)
    if op == "director_plan":
        return await asyncio.to_thread(_director_plan, inputs)
    if op == "director_ai":
        # The /ng routes are served by ComfyUI itself — it must be up.
        await _ensure_comfy()
        return await _director_ai(inputs)
    if op == "chat":
        # /qwenvl/chat is served by ComfyUI's QwenVL-Mod — it must be up.
        await _ensure_comfy()
        return json.loads(await asyncio.to_thread(
            _http, "/qwenvl/chat", {
                "backend": str(inputs.get("backend") or "gguf"),
                "model": str(inputs.get("model") or ""),
                "messages": inputs.get("messages") or [],
                "options": inputs.get("options") or {},
                "images": inputs.get("images") or [],
                "video": inputs.get("video") or [],
                "directives": inputs.get("directives") or {},
                "graph": inputs.get("graph") or {"nodes": []},
            }, 600))
    if op == "complete":
        # /qwenvl/complete is the mod's plain completion lane (system + prompt),
        # served by the same ComfyUI QwenVL-Mod — it must be up.
        await _ensure_comfy()
        return json.loads(await asyncio.to_thread(
            _http, "/qwenvl/complete", {
                "backend": str(inputs.get("backend") or "gguf"),
                "model": str(inputs.get("model") or ""),
                "prompt": str(inputs.get("prompt") or ""),
                "system": str(inputs.get("system") or ""),
                "options": inputs.get("options") or {},
                "images": inputs.get("images") or [],
                "video": inputs.get("video") or [],
            }, 600))
    # Any real workload needs ComfyUI — wait for the background boot first.
    await _ensure_comfy()
    _prune_volume_outputs()
    # _patch uploads input media (blocking, up to minutes for video) — run it
    # off-thread so a cancel signal can still be delivered during uploads.
    if isinstance(inputs.get("prompt_graph"), dict):
        # Raw API-format graph shipped inside the job (ForgeHub mode): the same
        # _patch applies — media upload, config preset, unet/lora needle, prompt.
        prompt = await asyncio.to_thread(_patch, inputs["prompt_graph"], inputs)
    else:
        wf = _load_workflow(inputs.get("workflow") or "")
        prompt = await asyncio.to_thread(_patch, wf, inputs)
    prompt = _apply_node_params(prompt, inputs.get("params"))
    # Panel pick wins over the config preset's unet needle AND any raw param.
    prompt = _swap_diffusion_model(prompt, inputs.get("diffusion_model"))
    prompt = _inject_loras(prompt, inputs.get("loras"))
    # V2 preflight + live preview injection — one /object_info fetch for both.
    try:
        obj_info = v2.fetch_object_info(_http)
    except Exception as exc:
        print(f"[handler] preflight skipped — /object_info unavailable: {exc}", flush=True)
        obj_info = None
    if obj_info is not None:
        v2.preflight_validate(prompt, obj_info)
    prompt = v2.inject_live_preview(prompt, inputs.get("live_preview"), obj_info)
    print(f"[handler] queuing prompt ({len(prompt)} nodes)", flush=True)
    started = time.time()
    comfy_log = Path("/workspace/comfy.log")
    log_mark = comfy_log.stat().st_size if comfy_log.is_file() else 0
    history = await _queue_and_wait(prompt, job)
    print(f"[handler] comfy execution took {time.time() - started:.1f}s", flush=True)
    inline_used = [0]
    outputs, texts = await asyncio.to_thread(_collect_outputs, history, prompt, job, inline_used)
    try:  # surface ComfyUI warnings/errors from this job in the worker log
        with open(comfy_log, "rb") as f:
            f.seek(log_mark)
            interesting = [l for l in f.read().decode(errors="replace").splitlines()
                           if re.search(r"warn|error|missing|unexpected|fail|dtype|clip|traceback", l, re.I)]
            for l in interesting[-40:]:
                print(f"[comfy] {l}", flush=True)
    except Exception:
        pass
    if not outputs:
        outputs = _collect_new_files(started, job, inline_used)
        print(f"[handler] fallback sweep — {len(outputs)} file(s) in output/", flush=True)
    print(f"[handler] done — {len(outputs)} output(s)", flush=True)
    return {"outputs": outputs, "texts": texts}


if __name__ == "__main__":
    threading.Thread(target=_boot_in_bg, daemon=True).start()
    runpod.serverless.start({"handler": handler})
