"""Independent, optional online prompt translation for PromptLora."""
import asyncio
from collections import OrderedDict
import json
import logging
import re
import threading
import requests

from aiohttp import web
from server import PromptServer
from . import plamo_translation, yandex_translation

LANGUAGES = {"auto", "en", "ru", "zh-CN", "ja", "ko", "de", "fr", "es", "it", "pt", "et", "uk"}
# Keep actual syntax local; normal punctuation is part of the translation.
WEIGHT = re.compile(r":\s*[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?=[)\]])")
PROTECTED = re.compile(r"<[^<>\r\n]+>|__[^_\r\n]+(?:_[^_\r\n]+)*__|\{[^{}\r\n]*\}|\\.|:\s*[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?=[)\]])|\b(?:BREAK|AND)\b")
CACHE = OrderedDict()
LOCK = threading.Lock()
LIMIT = asyncio.Semaphore(2)
LOG = logging.getLogger('PromptLora.translation')
CLIENT = threading.local()
PREFERRED = threading.local()


def _session():
    if not hasattr(CLIENT, "session"):
        CLIENT.session = requests.Session()
        CLIENT.session.headers.update({
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/140.0.0.0 Safari/537.36",
            "Accept-Language": "en-US,en;q=0.9",
            "Referer": "https://translate.google.com/",
        })
    return CLIENT.session


def _parse_web_response(raw):
    # The response is framed JSON, preceded by an anti-XSSI prefix and
    # optional length lines. Decode complete JSON records, not line fragments.
    decoder = json.JSONDecoder()
    for match in re.finditer(r"(?m)^\s*(?=\[)", raw):
        try:
            records, _ = decoder.raw_decode(raw, match.end())
        except ValueError:
            continue
        if not isinstance(records, list):
            continue
        for record in records:
            if not isinstance(record, list) or len(record) < 3 or record[:2] != ["wrb.fr", "MkEWBc"]:
                continue
            if not isinstance(record[2], str):
                continue
            try:
                payload = json.loads(record[2])
                blocks = payload[1][0]
                translated = []
                for block in blocks:
                    if not isinstance(block, list):
                        continue
                    pieces = block[5] if len(block) > 5 else None
                    if isinstance(pieces, list):
                        parts = [piece[0] for piece in pieces if isinstance(piece, list) and piece and isinstance(piece[0], str)]
                        result = (" " if len(block) > 3 and block[3] else "").join(parts)
                    else:
                        result = ""
                    if not result.strip() and block and isinstance(block[0], str):
                        result = block[0]
                    if result.strip():
                        translated.append(result)
                if translated:
                    return "\n".join(translated)
            except (TypeError, IndexError, KeyError, ValueError):
                continue
    raise RuntimeError("Google web endpoint returned an unexpected response")


def _web_google(text, source, target):
    # Implement the Google web client's public network protocol independently.
    rpc = "MkEWBc"
    args = json.dumps([[text, source, target, True], [None]], ensure_ascii=False)
    batch = json.dumps([[[rpc, args, None, "generic"]]], ensure_ascii=False)
    response = _session().post(
        "https://translate.google.com/_/TranslateWebserverUi/data/batchexecute",
        params={"rpcids": rpc, "bl": "boq_translate-webserver_20201207.13_p0",
                "soc-app": "1", "soc-platform": "1", "soc-device": "1", "rt": "c"},
        data={"f.req": batch}, timeout=(5, 15),
    )
    response.raise_for_status()
    return _parse_web_response(response.text)


def _simple_google(text, source, target):
    response = _session().get(
        "https://translate.googleapis.com/translate_a/single",
        params={"client": "gtx", "sl": source, "tl": target, "dt": "t", "q": text},
        timeout=(5, 15),
    )
    response.raise_for_status()
    data = response.json()
    if not isinstance(data, list) or not data or not isinstance(data[0], list):
        raise RuntimeError("Google API returned an unexpected response")
    return "".join(x[0] for x in data[0] if isinstance(x, list) and x and isinstance(x[0], str))


def _google(text, source, target):
    key = (source, target, text)
    with LOCK:
        if key in CACHE:
            CACHE.move_to_end(key)
            return CACHE[key]
    providers = [_web_google, _simple_google]
    preferred = getattr(PREFERRED, "provider", None)
    if preferred == _simple_google:
        providers.reverse()
    failures = []
    for provider in providers:
        try:
            translated = provider(text, source, target)
            if not translated.strip():
                raise RuntimeError("Empty translation response")
            PREFERRED.provider = provider
            with LOCK:
                CACHE[key] = translated
                CACHE.move_to_end(key)
                while len(CACHE) > 512:
                    CACHE.popitem(last=False)
            return translated
        except Exception as exc:
            # Do not log request URLs, which may contain the user's prompt.
            response = getattr(exc, "response", None)
            status = getattr(response, "status_code", None)
            detail = f"HTTP {status}" if status is not None else type(exc).__name__
            failures.append(f"{provider.__name__}: {detail}")
            LOG.warning("Translation provider failed: %s (%s)", provider.__name__, detail)
    raise RuntimeError("; ".join(failures))


def translate_prompt(text, source, target, protected_words=(), provider=_google, batch_provider=None):
    if source == target or not text.strip():
        return text

    # Plain prose (including commas and ordinary brackets) stays together.
    # Only actual prompt syntax and explicitly selected triggers are kept local.
    terms = sorted({w.strip() for w in protected_words if isinstance(w, str) and w.strip()}, key=len, reverse=True)
    pattern = PROTECTED.pattern
    if WEIGHT.search(text):
        # Preserve delimiters as well as numbers when explicit weighting is used.
        pattern += r"|[()\[\]]"
    if terms:
        pattern += r"|(?<!\w)(?:" + "|".join(re.escape(w) for w in terms) + r")(?!\w)"
    pattern = re.compile(pattern)
    matches = list(pattern.finditer(text))
    out, slots = [], []

    def plain(s):
        if not s.strip() or not any(c.isalpha() for c in s):
            out.append(s)
            return
        if matches:
            # Keep separators next to protected elements in their original place.
            left = re.match(r"[\s,;]*", s).end()
            right = len(s.rstrip(" \t\r\n,;"))
        else:
            left = len(s) - len(s.lstrip())
            right = len(s.rstrip())
        body = s[left:right]
        if not body or not any(c.isalpha() for c in body):
            out.append(s)
            return
        if len(body.encode("utf-16-le")) // 2 > 5000:
            raise ValueError("Prompt segment exceeds 5000 UTF-16 code units")
        slots.append((len(out), s[:left], body, s[right:]))
        out.append(s)

    pos = 0
    for match in matches:
        plain(text[pos:match.start()])
        out.append(match.group())
        pos = match.end()
    plain(text[pos:])

    # Translate each unique unprotected span without artificial delimiters.
    # PLaMo still uses one native batch so its runtime starts only once.
    pending = list(dict.fromkeys(slot[2] for slot in slots))
    if not pending:
        return text
    if batch_provider is not None:
        translated = batch_provider(pending, source, target)
    else:
        translated = [provider(body, source, target) for body in pending]
    if len(translated) != len(pending) or any(not isinstance(s, str) or not s.strip() for s in translated):
        raise RuntimeError("Incomplete translation")
    results = dict(zip(pending, translated))
    for index, left, body, right in slots:
        out[index] = left + results[body].strip() + right
    return "".join(out)


@PromptServer.instance.routes.post("/promptlora/translate")
async def translate_route(request):
    try:
        if request.content_length is not None and request.content_length > 64000:
            raise ValueError("Request too large")
        body = await request.json()
        text = body.get("text", "")
        source = body.get("source", "auto")
        target = body.get("target", "en")
        words = body.get("protected_words", [])
        translate_triggers = body.get("translate_triggers", False)
        if not isinstance(translate_triggers, bool):
            raise ValueError("Invalid translate_triggers setting")
        mode = body.get("provider", "google")
        device = body.get("device", "cpu")
        if mode not in ("google", "yandex", "plamo") or device not in ("cpu", "cuda"):
            raise ValueError("Invalid translation provider or device")
        if not isinstance(text, str) or len(text) > 5000:
            raise ValueError("Prompt must contain at most 5000 characters")
        if source not in LANGUAGES or target not in LANGUAGES - {"auto"}:
            raise ValueError("Unsupported language")
        if not isinstance(words, list) or len(words) > 256 or any(not isinstance(w, str) or len(w) > 256 for w in words):
            raise ValueError("Invalid protected trigger words")
        if translate_triggers:
            words = []
        if mode == "plamo" and (source == "uk" or target == "uk"):
            raise ValueError("Ukrainian is not officially supported by PLaMo; choose Google.")
        if mode == "yandex":
            source = "auto"
        async with LIMIT:
            if mode == "plamo":
                def local_batch(parts, src, tgt):
                    return plamo_translation.translate_batch(parts, src, tgt, device)
                result = await asyncio.to_thread(translate_prompt, text, source, target, words,
                                                 batch_provider=local_batch)
            elif mode == "yandex":
                result = await asyncio.to_thread(translate_prompt, text, source, target, words,
                                                 provider=yandex_translation.translate)
            else:
                result = await asyncio.to_thread(translate_prompt, text, source, target, words)
        return web.json_response({"text": result})
    except (ValueError, TypeError, AttributeError) as exc:
        return web.json_response({"error": str(exc)}, status=400)
    except RuntimeError as exc:
        return web.json_response({"error": f"Translation failed: {exc}. Original prompt preserved."}, status=502)
    except Exception as exc:
        LOG.warning("Translation failed: %s", type(exc).__name__)
        return web.json_response({"error": f"Translation failed ({type(exc).__name__}). Original prompt preserved."}, status=502)
