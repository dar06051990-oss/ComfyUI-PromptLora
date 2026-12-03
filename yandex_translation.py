"""Experimental no-key Yandex browser translation endpoint."""
import logging
import threading
import time
from collections import OrderedDict
import requests

URL = "https://api.browser.yandex.com/instaserp/translate"
LOCK = threading.Lock()
CACHE = OrderedDict()
LAST = 0.0
BLOCKED_UNTIL = 0.0
LOG = logging.getLogger("PromptLora.yandex")


def language(code):
    return {"zh-CN": "zh"}.get(code, code)


def parse_response(data, target):
    if not isinstance(data, list) or not data or not isinstance(data[0], dict):
        raise RuntimeError("Yandex returned an unexpected response")
    item = data[0]
    if item.get("error"):
        raise RuntimeError("Yandex returned an error")
    text = item.get("text")
    if not isinstance(text, str) or not text.strip():
        raise RuntimeError("Yandex returned empty translation")
    if item.get("to") and language(item["to"]) != language(target):
        raise RuntimeError("Yandex returned the wrong target language")
    return text


def translate(text, source, target):
    # This browser endpoint detects the source automatically, regardless of
    # what the UI previously selected for a different provider.
    if len(text.encode("utf-16-le")) // 2 > 5000:
        raise ValueError("Yandex request exceeds 5000 UTF-16 code units")
    global LAST, BLOCKED_UNTIL
    target = language(target)
    key = (target, text)
    with LOCK:
        if key in CACHE:
            CACHE.move_to_end(key)
            return CACHE[key]
        if time.monotonic() < BLOCKED_UNTIL:
            raise RuntimeError("Yandex temporarily unavailable after HTTP 403/429; try later or change provider")
        time.sleep(max(0, 0.75 - (time.monotonic() - LAST)))
        LAST = time.monotonic()
        try:
            response = requests.post(
                URL,
                data={"text": text, "brandID": "int", "statLang": target,
                      "targetLang": "auto", "locale": target, "clid": "2270494",
                      "disable": "serp", "use_llm_srv": "0"},
                headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/140.0.0.0 Safari/537.36",
                         "Accept": "application/json"},
                timeout=(5, 15), allow_redirects=False,
            )
        except requests.RequestException as exc:
            LOG.warning("Yandex network error: %s", type(exc).__name__)
            raise RuntimeError("Yandex network error") from exc
        status = response.status_code
        if status in (403, 429):
            # Honor a rate-limit/block response; no retries or alternate hosts.
            BLOCKED_UNTIL = time.monotonic() + 60
            raise RuntimeError(f"Yandex HTTP {status}; try later or change provider")
        if status != 200:
            raise RuntimeError(f"Yandex HTTP {status}")
        try:
            result = parse_response(response.json(), target)
        except ValueError as exc:
            raise RuntimeError("Yandex returned invalid JSON") from exc
        CACHE[key] = result
        while len(CACHE) > 512:
            CACHE.popitem(last=False)
        return result
