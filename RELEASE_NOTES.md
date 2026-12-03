## What's new in v1.0.11

- Integrated translation toolbar: Google, Yandex and local PLaMo 3 Translate 0.8B.
- Yandex alternate target language and quick direction switching.
- Automatic installation of PLaMo Q4_K_M and llama.cpp CPU/Vulkan runtime on Windows x64.
- Clipboard tools, optional auto-translation, Alt+Q / Alt+W shortcuts and saved language preferences.
- Batched translation with protection for LoRA tags, weights and known triggers.
- MP4/WebM/GIF previews, background preloading and resource cleanup.

### Installation

Update through ComfyUI Manager or replace the existing custom node folder with the release archive. Restart ComfyUI and refresh the browser.

For local translation, open the gear settings, select PLaMo and a device, then install the model/runtime.

Online translation uses unofficial endpoints that may be rate-limited. PLaMo weights have their own community license; model and runtime are downloaded separately. Automated syntax and mocked translation checks passed; these do not guarantee live service availability or compatibility with every device.
