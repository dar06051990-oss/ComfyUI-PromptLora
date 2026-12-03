"""PLaMo local translation using official llama.cpp binaries, isolated from torch."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import logging
import os
from pathlib import Path
import platform
import re
import secrets
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import zipfile
import requests
from aiohttp import web
import folder_paths
from server import PromptServer

REPO = "pfnet/plamo-3-translate-0.8b-GGUF"
MODEL_NAME = "plamo-3-translate-0.8b-Q4_K_M.gguf"
ROOT = Path(folder_paths.models_dir) / "promptlora" / "plamo-3-translate-0.8b"
MODEL = ROOT / MODEL_NAME
RUNTIME = ROOT / "llama.cpp"
LOG = logging.getLogger("PromptLora.plamo")
LOCK = threading.Lock()
STATE_LOCK = threading.Lock()
STATE = {"installing": False, "stage": "", "bytes": 0, "total": 0, "error": ""}
LANG = {"zh-CN": "zh-hans"}

def update(**kw):
    with STATE_LOCK:
        STATE.update(kw)

def ready_model():
    try:
        if MODEL.stat().st_size < 500_000_000:
            return False
        with MODEL.open("rb") as f:
            return f.read(4) == b"GGUF"
    except OSError:
        return False

def executable(device):
    binary = "llama-server.exe" if os.name == "nt" else "llama-server"
    directory = RUNTIME / ("vulkan" if device == "cuda" else "cpu")
    return next(directory.rglob(binary), None) if directory.is_dir() else None

def status():
    with STATE_LOCK:
        data = dict(STATE)
    data.update(model_ready=ready_model(), cpu_ready=bool(executable("cpu")),
                gpu_ready=bool(executable("cuda")), busy=LOCK.locked(), path=str(ROOT),
                auto_install=os.name == "nt" and platform.machine().lower() in ("amd64", "x86_64"))
    return data

def download(url, path, stage):
    update(stage=stage, bytes=0, total=0)
    with requests.get(url, stream=True, timeout=(15,120)) as response:
        response.raise_for_status()
        total = int(response.headers.get("Content-Length",0))
        update(total=total)
        count = 0
        with path.open("wb") as file:
            for chunk in response.iter_content(chunk_size=1024*1024):
                if chunk:
                    file.write(chunk)
                    count += len(chunk)
                    update(bytes=count)
        if total and count != total:
            raise RuntimeError("Incomplete download")

def install(device):
    try:
        ROOT.mkdir(parents=True, exist_ok=True)
        if not ready_model():
            partial = MODEL.with_suffix(".gguf.part")
            download(f"https://huggingface.co/{REPO}/resolve/main/{MODEL_NAME}",partial,"Downloading PLaMo (~573 MB)")
            with partial.open("rb") as f:
                if f.read(4)!=b"GGUF" or partial.stat().st_size<500_000_000:
                    raise RuntimeError("Invalid GGUF model download")
            partial.replace(MODEL)
        if not executable(device):
            if os.name!="nt" or platform.machine().lower() not in ("amd64","x86_64"):
                raise RuntimeError("Automatic runtime installation is available for Windows x64 only")
            response=requests.get("https://api.github.com/repos/ggml-org/llama.cpp/releases/tags/b12957",timeout=(10,30))
            response.raise_for_status()
            kind="vulkan" if device=="cuda" else "cpu"
            pattern=r"llama-b12957-bin-win-"+kind+r"-x64\.zip"
            matches=[a for a in response.json().get("assets",[]) if re.fullmatch(pattern,a["name"])]
            if not matches:
                raise RuntimeError("Official Windows x64 runtime archive not found")
            asset=matches[0]
            target=RUNTIME/kind
            RUNTIME.mkdir(parents=True,exist_ok=True)
            with tempfile.TemporaryDirectory(dir=RUNTIME) as temp:
                temp=Path(temp)
                archive=temp/"runtime.zip"
                download(asset["browser_download_url"],archive,"Downloading llama.cpp "+kind)
                digest=asset.get("digest")
                if digest and digest.startswith("sha256:"):
                    import hashlib
                    h=hashlib.sha256()
                    with archive.open("rb") as f:
                        for chunk in iter(lambda:f.read(1024*1024),b""):
                            h.update(chunk)
                    if h.hexdigest()!=digest[7:]:
                        raise RuntimeError("Runtime checksum mismatch")
                dest=temp/"extracted"
                dest.mkdir()
                update(stage="Extracting runtime")
                with zipfile.ZipFile(archive) as z:
                    for m in z.infolist():
                        if not (dest/m.filename).resolve().is_relative_to(dest.resolve()):
                            raise RuntimeError("Unsafe runtime archive")
                    z.extractall(dest)
                if not list(dest.rglob("llama-server.exe")):
                    raise RuntimeError("llama-server.exe missing from archive")
                if target.exists():
                    shutil.rmtree(target)
                dest.replace(target)
        update(stage="Ready",error="")
    except Exception as exc:
        LOG.warning("PLaMo installation failed: %s",exc)
        update(error=str(exc)[:600])
    finally:
        update(installing=False)

@PromptServer.instance.routes.get("/promptlora/plamo/status")
async def status_route(request):
    return web.json_response(await asyncio.to_thread(status))

@PromptServer.instance.routes.post("/promptlora/plamo/install")
async def install_route(request):
    data=await request.json()
    device=data.get("device","cpu")
    if device not in ("cpu","cuda"):
        return web.json_response({"error":"Invalid device"},status=400)
    with STATE_LOCK:
        if not STATE["installing"]:
            if LOCK.locked():
                return web.json_response({"error":"Translation is running"},status=409)
            STATE.update(installing=True,error="",stage="Preparing",bytes=0,total=0)
            threading.Thread(target=install,args=(device,),daemon=True,name="PromptLora-PLaMo-install").start()
    return web.json_response(await asyncio.to_thread(status))

def make_prompt(text,source,target):
    # Native PFML3 translation format, not a general chat instruction.
    if "<|plamo:" in text:
        raise ValueError("Reserved PLaMo control token in prompt")
    prefix="<|plamo:tag|>dataset<|plamo:msg|>translation"
    prefix+="<|plamo:tag|>context<|plamo:msg|>Image generation prompt, literal description and visual tags."
    prefix+="<|plamo:tag|>input"
    if source!="auto":
        prefix+="<|plamo:key|>lang<|plamo:val|>"+LANG.get(source,source)
    return (prefix+"<|plamo:msg|>"+text+
            "<|plamo:tag|>output<|plamo:key|>lang<|plamo:val|>"+
            LANG.get(target,target)+"<|plamo:msg|>")

def completion_payload(text,source,target):
    return {"model":"plamo","prompt":make_prompt(text,source,target),"temperature":0,
            "max_tokens":min(2048,max(128,len(text)*2+32)),
            "stop":["<|plamo:tag|>","<|plamo:bos|>"],"stream":False}

def parse_completion(data):
    choice=data["choices"][0]
    if choice.get("finish_reason")=="length":
        raise RuntimeError("PLaMo translation exceeded output limit")
    result=choice["text"].strip()
    if not result or "<|plamo:" in result or re.search(r"<[^<>]+>",result):
        raise RuntimeError("Invalid PLaMo response")
    return result

def translate_batch(parts,source,target,device="cpu"):
    if not parts:
        return []
    if not LOCK.acquire(blocking=False):
        raise RuntimeError("PLaMo translation already running")
    try:
        with STATE_LOCK:
            if STATE["installing"]:
                raise RuntimeError("PLaMo installation is in progress")
        exe=executable(device)
        if not ready_model() or not exe:
            raise RuntimeError("Install PLaMo and the selected CPU/GPU runtime in translator settings first")
        if device=="cuda":
            queue=getattr(PromptServer.instance,"prompt_queue",None)
            remaining=getattr(queue,"get_tasks_remaining",None)
            if callable(remaining) and remaining():
                raise RuntimeError("ComfyUI generation queue is busy; use CPU or finish generation first")
        with socket.socket() as sock:
            sock.bind(("127.0.0.1",0))
            port=sock.getsockname()[1]
        api_key=secrets.token_hex(24)
        url=f"http://127.0.0.1:{port}"
        args=[str(exe),"-m",str(MODEL),"--host","127.0.0.1","--port",str(port),
              "--api-key",api_key,"--alias","plamo","-c","16384","-np","4",
              "-ngl","99" if device=="cuda" else "0","--no-webui"]
        if device=="cpu":
            args+=["--device","none"]
        headers={"Authorization":"Bearer "+api_key}
        LOG.info("PLaMo translation: %s, %d fragments","Vulkan" if device=="cuda" else "CPU",len(parts))
        with tempfile.TemporaryFile(mode="w+b") as log:
            proc=subprocess.Popen(args,cwd=str(exe.parent),stdout=log,stderr=subprocess.STDOUT,
                                  creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
            try:
                with requests.Session() as session:
                    session.trust_env=False
                    deadline=time.monotonic()+120
                    while time.monotonic()<deadline:
                        if proc.poll() is not None:
                            log.seek(0,2)
                            log.seek(max(0,log.tell()-3000))
                            raise RuntimeError("llama.cpp startup failed: "+log.read().decode("utf-8","replace")[-800:])
                        try:
                            if session.get(url+"/health",headers=headers,timeout=1).ok:
                                break
                        except requests.RequestException:
                            pass
                        time.sleep(.25)
                    else:
                        raise RuntimeError("PLaMo runtime startup timed out")
                def translate(text):
                    with requests.Session() as session:
                        session.trust_env=False
                        response=session.post(url+"/v1/completions",headers=headers,
                                              json=completion_payload(text,source,target),timeout=(5,120))
                        if not response.ok:
                            raise RuntimeError(f"PLaMo runtime HTTP {response.status_code}")
                        return parse_completion(response.json())
                with ThreadPoolExecutor(max_workers=4) as pool:
                    return list(pool.map(translate,parts))
            finally:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait()
    finally:
        LOCK.release()
