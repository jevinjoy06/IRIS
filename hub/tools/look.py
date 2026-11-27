"""look — screenshot the hub's screen and describe it with the vision role.

Hub-local only for now (remote devices would need their agent to capture and
upload a frame). The screenshot is downscaled before sending: vision models
don't benefit from 4K input and the base64 payload would dominate latency.
"""
from __future__ import annotations

import asyncio
import base64
import io
import logging

from hub import devices, models

log = logging.getLogger("iris.look")

MAX_SIDE = 1280


def is_screen_path(path: object) -> bool:
    """True only for a PNG that screenshot_save wrote into its default scratch folder."""
    import tempfile
    from pathlib import Path
    if not isinstance(path, str) or not path:
        return False
    try:
        p = Path(path).resolve()
        p.relative_to((Path(tempfile.gettempdir()) / "iris-scratch" / "screens").resolve())
        return p.suffix.lower() == ".png" and p.name.startswith("iris-screenshot-") and p.is_file()
    except (ValueError, OSError):
        return False


def _grab_png_b64() -> str:
    from PIL import ImageGrab  # imported lazily: PIL is optional on headless boxes
    img = ImageGrab.grab(all_screens=True)
    img.thumbnail((MAX_SIDE, MAX_SIDE))
    buf = io.BytesIO()
    img.convert("RGB").save(buf, format="PNG", optimize=True)
    return base64.b64encode(buf.getvalue()).decode("ascii")


def _load_png_b64(path: str) -> str:
    from PIL import Image
    img = Image.open(path)
    img.thumbnail((MAX_SIDE, MAX_SIDE))
    buf = io.BytesIO()
    img.convert("RGB").save(buf, format="PNG", optimize=True)
    return base64.b64encode(buf.getvalue()).decode("ascii")


async def look(device: str | None = None, question: str | None = None,
               image_path: str | None = None) -> dict:
    from hub import livecams
    refusal = livecams.refusal_if_active()      # never look at the screen while a live tile is showing
    if refusal:
        return refusal
    if not models.has("vision"):
        return {"ok": False, "error": "vision role not configured (set roles.vision in "
                                      "hub/models.json or IRIS_MODEL_VISION)"}
    if image_path:
        from hub.tools import browse  # only web_screenshot / screenshot_save output may be opened
        if not (browse.is_shot_path(image_path) or is_screen_path(image_path)):
            return {"ok": False, "error": "image_path must be a PNG saved by web_screenshot or screenshot_save"}
        try:
            image = await asyncio.get_running_loop().run_in_executor(None, _load_png_b64, image_path)
        except ImportError:
            return {"ok": False, "error": "Pillow is not installed on the hub"}
        except OSError as e:
            return {"ok": False, "error": f"could not read the screenshot: {e}"}
        return await _describe(image, question)
    if device and not devices.refers_to_hub(device):
        return {"ok": False, "error": f"can only look at the hub's own screen; '{device}' is a "
                                      "different device and device agents cannot capture screenshots "
                                      "yet (omit `device` to look at the hub's screen)"}
    try:
        image = await asyncio.get_running_loop().run_in_executor(None, _grab_png_b64)
    except ImportError:
        return {"ok": False, "error": "Pillow is not installed on the hub"}
    except OSError as e:
        return {"ok": False, "error": f"screenshot failed: {e}"}
    return await _describe(image, question)


async def _describe(image: str, question: str | None) -> dict:
    prompt = (question or "Describe what is on this screen: the main windows/apps, any "
              "visible text that matters, and anything that looks like an error or a prompt "
              "waiting for the user.").strip()
    try:
        res = await models.chat("vision", [
            {"role": "user", "content": prompt, "images": [image]},
        ], timeout=120)
    except RuntimeError as e:
        return {"ok": False, "error": f"vision model failed: {e}"}
    return {"ok": True, "model": res.model, "description": res.content.strip()}
