# ComfyUI-PromptLora

**PromptLora** is a ComfyUI node that combines a text prompt editor, a LoRA browser, and CLIP text encoding in one place. Select LoRAs from a visual library instead of adding a separate loader node for each one.

## Features

- Browse LoRAs with image and video previews, folder filters, search, and favorites.
- Translate prompts with Google, Yandex or local PLaMo without leaving the node.
- Insert or remove LoRAs directly in the prompt, using tags such as `<lora:example:0.8>`.
- Automatically add available trigger words when selecting a LoRA.
- Adjust LoRA weights from the node without reopening the manager.
- View available LoRA metadata and edit activation text, preferred weight, and notes.
- Apply selected LoRAs to the model and CLIP, then produce positive conditioning.

## Prompt translation

Translate directly inside the node using the compact toolbar above the prompt. Choose a provider in the gear settings:

| Provider | Mode | Notes |
| --- | --- | --- |
| Google | Online | Automatic or explicit source language |
| Yandex | Online (experimental) | Automatic source detection; Alt selects a second target language |
| PLaMo 3 Translate 0.8B Q4_K_M | Local | CPU or GPU (Vulkan); Windows x64 automatic installation |

- Choose languages and click **Translate**, or press **Alt+Q** while editing the prompt. Use the swap button or **Alt+W** to switch languages. For Yandex, Alt and To are two interchangeable target languages; the actual source is detected automatically.
- Copy, paste at the cursor, replace from clipboard and clear are available in the toolbar. Optional auto-translation is off by default. Language and provider preferences are remembered in the browser.
- Ordinary prompt text is translated as a whole, without artificial boundary markers. LoRA tags, explicit numeric weight syntax, wildcards and dynamic brace groups stay protected. Known LoRA trigger words are protected by default. In the gear settings, enable **Translate LoRA trigger words** to include them in translation; this changes the prompt itself and may affect LoRA activation. Open the LoRA manager first to load available trigger words. Unknown triggers and unsupported syntax are not guaranteed protected. If a translation fails or the prompt changes during a request, the original text is retained.
- Google and Yandex use unofficial online endpoints without an API key. Unprotected text is sent to the selected provider during translation, including when Auto is enabled. Availability and rate limits may change. Online translation spans are cached; local PLaMo translates spans in one batch. Yandex HTTP 403/429 triggers a temporary cooldown. No automatic fallback sends the text to another provider. See [Yandex endpoint documentation](https://github.com/YoukaiCat/QTranslate/blob/main/doc/free-endpoints.md#2-yandex-web) and applicable service terms.

### Local PLaMo setup

In the gear settings select **PLaMo**, choose **CPU** or **GPU (Vulkan)**, then click **Install**. The model (approximately 573 MB) and the official Windows x64 llama.cpp runtime are downloaded automatically. CPU and Vulkan runtimes are installed separately. No additional Python packages or CUDA Toolkit are required beyond an existing ComfyUI installation. GPU mode requires a compatible Vulkan driver.

The native translation format uses deterministic decoding. The private loopback server exits after each translation batch to release memory. Avoid starting image generation while GPU translation is running. Ukrainian is available through the online providers; PLaMo does not list it among its supported languages.

Files are stored in `models/promptlora/plamo-3-translate-0.8b`. The [PLaMo model](https://huggingface.co/pfnet/plamo-3-translate-0.8b-GGUF) has a separate community license. The [llama.cpp runtime](https://github.com/ggml-org/llama.cpp) is downloaded separately. Neither the model nor the runtime is bundled with this MIT-licensed node. Existing NLLB downloads from experimental builds are not deleted.

The translator is independently implemented, inspired by [Small Translate for Forge](https://github.com/abzaloff/small-translate). No source code from that extension is included.

## Changes in v1.0.2

- Support MP4 and WebM video previews and animated GIFs alongside existing images.
- Preload visible video cards with two concurrent background startup loads; prioritize hovered cards and play silently in a loop.
- Release offscreen media and clean up video resources when filtering or closing the manager.
- Prefer video previews, use matching images as posters when available, and cache preview URLs by file modification time.
- Keep LoRA insertion, trigger words, weights, metadata editing, favorites and the node's execution behavior unchanged.

## Changes in v1.0.1

- Preserve manually resized node height when editing prompts or reopening workflows; expand only when additional space is required.
- Cache LoRA metadata and trigger words in memory, invalidate entries when model or sidecar files change, and remove deleted files from the cache.
- Scan LoRAs in a background thread to avoid blocking the ComfyUI server. The first opening builds the cache; subsequent openings reuse it until ComfyUI restarts.

## Installation

1. Download the repository ZIP and extract it to `ComfyUI/custom_nodes/ComfyUI-PromptLora/`, or clone the repository into `ComfyUI/custom_nodes/`.
2. Restart ComfyUI and refresh your browser.
3. Find **PromptLora** in the **conditioning** category.

No additional Python packages are required beyond a working ComfyUI installation.

## How to use

Connect the nodes as follows:

```text
Checkpoint Loader (MODEL) ──> PromptLora (MODEL) ──> KSampler (model)
Checkpoint Loader (CLIP)  ──> PromptLora (CLIP)
                             PromptLora (CONDITIONING) ──> KSampler (positive)
```

Enter your positive prompt in **PromptLora**. Open the LoRA Manager from the node to choose LoRAs. Clicking a LoRA adds its tag and any available trigger words to the prompt; clicking it again removes it. You can also type tags manually, for example:

```text
portrait, <lora:example:0.8>, detailed lighting
```

**Negative prompts:** use a separate CLIP Text Encode node connected to the KSampler's `negative` input. PromptLora supplies *positive* conditioning only.

## LoRA previews and metadata

Preview files are read from files next to each `.safetensors` LoRA, with matching names (for example `example.preview.png`, `example.png`, `example.webp`, `example.gif`, `example.mp4`, or `example.preview.webm`). MP4 and WebM previews play silently when hovered; an image with the same model name is used as a poster when present. The information window provides video playback controls.

When present, metadata may be read from the LoRA's safetensors header and nearby `.json`, `.metadata.json`, `.civitai.info`, or `.sq_lora.json` files. These additional files are **optional**. Saving edits in the LoRA information window writes a matching `.json` file next to the LoRA, so that folder must be writable.

Favorites are stored in the browser and do not change the LoRA model files.

## Notes

- The node type is `PromptLora` so existing workflows using that type remain compatible.
- LoRA tags must refer to LoRA files available in ComfyUI's configured LoRA directories.
- No Civitai extension or other LoRA manager is required.
