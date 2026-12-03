import json
import logging
import os
import re
import struct
from pathlib import Path
from urllib.parse import urlencode

import folder_paths
import comfy.sd
import comfy.utils
from aiohttp import web
from server import PromptServer

from . import prompt_translation  # register optional translation endpoint

EXTENSION_DIR = Path(__file__).resolve().parent
LOGGER = logging.getLogger("PromptLora")

LORA_PATTERN = re.compile(r'<lora:([^:>]+)(?::([0-9.\-]+))?(?::([0-9.\-]+))?>')

def _resolve_lora_path(filename):
    if not filename.lower().endswith(".safetensors"):
        filename += ".safetensors"
    path = folder_paths.get_full_path("loras", filename)
    if path and os.path.isfile(path):
        return path
    target_name = Path(filename).name.lower()
    target_stem = Path(filename).stem.lower()
    try:
        all_loras = folder_paths.get_filename_list("loras")
    except Exception:
        return None
    for rel_path in all_loras:
        if Path(rel_path).name.lower() == target_name or Path(rel_path).stem.lower() == target_stem:
            path = folder_paths.get_full_path("loras", rel_path)
            if path and os.path.isfile(path):
                return path
    return None

def _read_json_file(path):
    if not os.path.exists(path): return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except Exception: return {}

def _read_safetensors_metadata(filepath):
    try:
        with open(filepath, "rb") as f:
            len_bytes = f.read(8)
            if not len_bytes: return {}
            header_len = struct.unpack("<Q", len_bytes)[0]
            header_bytes = f.read(header_len)
            header = json.loads(header_bytes.decode("utf-8", errors="ignore"))
            meta = header.get("__metadata__", {})
            return meta if isinstance(meta, dict) else {}
    except Exception: return {}

def _read_lora_metadata(lora_file):
    base_path = os.path.splitext(lora_file)[0]
    data = {}
    data.update(_read_safetensors_metadata(lora_file))
    data.update(_read_json_file(base_path + ".metadata.json"))
    
    civitai_data = _read_json_file(base_path + ".civitai.info")
    if "trainedWords" in civitai_data:
        data["civitai_trained_words"] = civitai_data["trainedWords"]
    if "baseModel" in civitai_data:
        data["civitai_base_model"] = civitai_data["baseModel"]
    if "description" in civitai_data:
        data["civitai_description"] = civitai_data["description"]
    
    data.update(_read_json_file(base_path + ".json"))
    data.update(_read_json_file(base_path + ".sq_lora.json"))
    return data

def _trigger_words(metadata):
    value = metadata.get("activation text") or metadata.get("triggers")
    if not value and "civitai_trained_words" in metadata:
        value = metadata["civitai_trained_words"]
    if not value:
        value = (
            metadata.get("trigger_words") or metadata.get("activation_tags")
            or metadata.get("trainedWords") or metadata.get("trained_words")
            or metadata.get("activation_text") or metadata.get("modelspec.trigger_words")
        )
    if not value:
        freq = metadata.get("ss_tag_frequency")
        if isinstance(freq, str):
            try: freq = json.loads(freq)
            except Exception: pass
        if isinstance(freq, dict):
            tags = []
            for dataset in freq.values():
                if isinstance(dataset, dict):
                    sorted_tags = sorted(dataset.items(), key=lambda x: x[1], reverse=True)
                    tags.extend([k for k, v in sorted_tags if k not in ("[EOS]", "[BOS]")])
            if tags:
                return ", ".join(list(dict.fromkeys(tags))[:30])
    if not value: return ""
    if isinstance(value, str):
        value = value.strip()
        if value.startswith("[") and value.endswith("]"):
            try:
                parsed = json.loads(value.replace("'", '"'))
                if isinstance(parsed, list): return ", ".join(str(x).strip() for x in parsed if str(x).strip())
            except Exception: pass
        return value
    if isinstance(value, (list, tuple)):
        return ", ".join(str(item).strip() for item in value if str(item).strip())
    return ""

def _extract_category(filename):
    parent = os.path.dirname(filename)
    return parent.replace("\\", "/") if parent else ""

# Match local image and video previews without loading the LoRA itself.
_IMAGE_PREVIEWS = (".png", ".jpg", ".jpeg", ".webp", ".gif",
                   ".preview.png", ".preview.jpg", ".preview.jpeg", ".preview.webp", ".preview.gif")
_VIDEO_PREVIEWS = (".preview.mp4", ".preview.webm", ".mp4", ".webm")
_VIDEO_TYPES = {".mp4": "video/mp4", ".webm": "video/webm"}


def _find_preview(full_path, suffixes=_VIDEO_PREVIEWS + _IMAGE_PREVIEWS):
    stem = Path(full_path).with_suffix("")
    for extension in suffixes:
        candidate = Path(str(stem) + extension)
        if candidate.is_file():
            return candidate
    return None


def _preview_fields(filename, full_path):
    asset = _find_preview(full_path)
    sig = _promptlora_stat_signature(asset) if asset else None
    if not sig:
        return {"preview_url": "", "preview_type": "", "poster_url": ""}
    is_video = asset.suffix.lower() in _VIDEO_TYPES
    query = urlencode({"name": filename, "v": sig[0]})
    poster = _find_preview(full_path, _IMAGE_PREVIEWS) if is_video else None
    poster_sig = _promptlora_stat_signature(poster) if poster else None
    poster_query = urlencode({"name": filename, "media": "image",
                              "v": poster_sig[0] if poster_sig else 0})
    return {
        "preview_url": "/promptlora/preview?" + query,
        "preview_type": "video" if is_video else "image",
        "poster_url": "/promptlora/preview?" + poster_query if poster_sig else "",
    }


# _PROMPTLORA_METADATA_CACHE_V1
import asyncio
import threading

_PROMPTLORA_METADATA_CACHE = {}
_PROMPTLORA_LIST_LOCK = threading.Lock()
_PROMPTLORA_SIDECARS = (".metadata.json", ".civitai.info", ".json", ".sq_lora.json")


def _promptlora_stat_signature(path):
    try:
        stat = os.stat(path)
        return (stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size)
    except OSError:
        return None


def _promptlora_cached_metadata(full_path, model_signature):
    base_path = os.path.splitext(full_path)[0]
    signature = (model_signature,) + tuple(
        _promptlora_stat_signature(base_path + suffix)
        for suffix in _PROMPTLORA_SIDECARS
    )
    cached = _PROMPTLORA_METADATA_CACHE.get(full_path)
    if cached is not None and cached[0] == signature:
        return cached[1], cached[2]
    metadata = _read_lora_metadata(full_path)
    tags = _trigger_words(metadata)
    _PROMPTLORA_METADATA_CACHE[full_path] = (signature, metadata, tags)
    return metadata, tags


def _promptlora_build_list():
    # Serialize scans so overlapping manager requests share one cache.
    with _PROMPTLORA_LIST_LOCK:
        results = []
        seen = set()
        filenames = folder_paths.get_filename_list("loras")
        for filename in sorted(filenames, key=str.lower):
            if not filename.lower().endswith(".safetensors"):
                continue
            full_path = folder_paths.get_full_path("loras", filename)
            if not full_path:
                continue
            model_signature = _promptlora_stat_signature(full_path)
            if model_signature is None or not os.path.isfile(full_path):
                continue
            seen.add(full_path)
            metadata, tags = _promptlora_cached_metadata(full_path, model_signature)
            results.append({
                "name": filename, "title": Path(filename).stem,
                "category": _extract_category(filename), "tags": tags,
                **_preview_fields(filename, full_path),
                "mtime": model_signature[0] / 1_000_000_000,
                "file_size": round(model_signature[2] / (1024 * 1024), 2),
                "raw_meta": metadata,
            })
        for path in list(_PROMPTLORA_METADATA_CACHE):
            if path not in seen:
                del _PROMPTLORA_METADATA_CACHE[path]
        return results


@PromptServer.instance.routes.get("/promptlora/loras")
async def smart_prompt_lora_list(request):
    try:
        results = await asyncio.to_thread(_promptlora_build_list)
        return web.json_response({"loras": results})
    except Exception as exc:
        LOGGER.exception("Failed to list LoRAs")
        return web.json_response({"error": f"Error: {exc}"}, status=500)


@PromptServer.instance.routes.post("/promptlora/save_metadata")
async def smart_prompt_lora_save_metadata(request):
    try:
        data = await request.json()
        lora_name = data.get("name")
        if not lora_name: return web.json_response({"error": "No name"}, status=400)
        
        full_path = folder_paths.get_full_path("loras", lora_name)
        if not full_path or not os.path.isfile(full_path):
            return web.json_response({"error": "LoRA not found"}, status=404)
            
        base_path = os.path.splitext(full_path)[0]
        json_path = base_path + ".json"
        
        meta = _read_json_file(json_path)
        if "activation_text" in data: meta["activation text"] = str(data["activation_text"])
        if "preferred_weight" in data: 
            try: meta["preferred weight"] = float(data["preferred_weight"])
            except: pass
        if "negative_text" in data: meta["negative text"] = str(data["negative_text"])
        if "notes" in data: meta["notes"] = str(data["notes"])
        
        with open(json_path, "w", encoding="utf-8") as f:
            json.dump(meta, f, indent=4, ensure_ascii=False)
            
        return web.json_response({"status": "success"})
    except Exception as e:
        return web.json_response({"error": str(e)}, status=500)

def _resolve_preview(filename, media):
    if not filename or filename not in folder_paths.get_filename_list("loras"):
        return None
    full_path = folder_paths.get_full_path("loras", filename)
    if not full_path or not os.path.isfile(full_path):
        return None
    return _find_preview(full_path, _IMAGE_PREVIEWS if media == "image"
                         else _VIDEO_PREVIEWS + _IMAGE_PREVIEWS)


@PromptServer.instance.routes.get("/promptlora/preview")
async def smart_prompt_lora_preview(request):
    filename = request.query.get("name", "")
    media = request.query.get("media", "")
    if media not in ("", "image"):
        raise web.HTTPBadRequest(text="Invalid media type")
    asset = await asyncio.to_thread(_resolve_preview, filename, media)
    if not asset:
        raise web.HTTPNotFound()
    content_type = _VIDEO_TYPES.get(asset.suffix.lower())
    headers = {"Content-Type": content_type} if content_type else {}
    sig = await asyncio.to_thread(_promptlora_stat_signature, asset)
    if sig and request.query.get("v") == str(sig[0]):
        headers["Cache-Control"] = "private, max-age=86400, immutable"
    return web.FileResponse(asset, headers=headers)


class PromptLoraNode:
    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "model": ("MODEL",),
                "clip": ("CLIP",),
                "prompt": ("STRING", {"default": "", "multiline": True, "dynamicPrompts": True}),
            }
        }

    RETURN_TYPES = ("MODEL", "CONDITIONING")
    RETURN_NAMES = ("MODEL", "CONDITIONING")
    FUNCTION = "execute"
    CATEGORY = "conditioning"

    def execute(self, model, clip, prompt):
        matches = LORA_PATTERN.findall(prompt)
        clean_prompt = LORA_PATTERN.sub('', prompt).strip()
        clean_prompt = re.sub(r',\s*,', ',', clean_prompt)
        clean_prompt = re.sub(r'^\s*,\s*|\s*,\s*$', '', clean_prompt).strip()
        
        result_model = model
        result_clip = clip

        for match in matches:
            filename = match[0].strip()
            model_weight = float(match[1]) if match[1] else 1.0
            clip_weight = float(match[2]) if match[2] else model_weight

            if model_weight == 0 and clip_weight == 0: continue

            lora_file = _resolve_lora_path(filename)
            if not lora_file:
                LOGGER.warning(f"[PromptLora] LoRA not found: {filename}")
                continue

            try:
                lora = comfy.utils.load_torch_file(lora_file, safe_load=True)
                result_model, result_clip = comfy.sd.load_lora_for_models(result_model, result_clip, lora, model_weight, clip_weight)
                LOGGER.info(f"[PromptLora] Applied LoRA: {filename} (M:{model_weight}, C:{clip_weight})")
            except Exception as exc:
                LOGGER.error(f"[PromptLora] Failed to apply '{filename}': {exc}")

        LOGGER.info(f"[PromptLora] Final prompt (without LoRA tags): {clean_prompt}")
        tokens = result_clip.tokenize(clean_prompt)
        conditioning = result_clip.encode_from_tokens_scheduled(tokens)

        return (result_model, conditioning)

# Keep node identifiers stable for existing workflows.
NODE_CLASS_MAPPINGS = {"PromptLora": PromptLoraNode}
NODE_DISPLAY_NAME_MAPPINGS = {"PromptLora": "PromptLora"}
WEB_DIRECTORY = "./web"
__all__ = ["NODE_CLASS_MAPPINGS", "NODE_DISPLAY_NAME_MAPPINGS", "WEB_DIRECTORY"]