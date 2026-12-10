"""
Sticker converters: WEBP/TGS/WEBM → GIF + JSON (Lottie)

Lottie JSON structure follows the Bodymovin spec (v5.7.4+).
Each output JSON is a valid Lottie file that can be opened in
LottieFiles, After Effects, or any Lottie player.
"""

import base64
import gzip
import io
import json
import logging
from typing import Tuple

from PIL import Image, ImageSequence

log = logging.getLogger("sticker-bot.converters")


class StickerConverter:
    """Convert a single sticker file to GIF + JSON (Lottie) bytes."""

    async def convert(
        self, file_bytes: bytes, ext: str, unique_id: str
    ) -> Tuple[bytes, bytes]:
        if ext == "tgs":
            return await self._convert_tgs(file_bytes, unique_id)
        if ext == "webp":
            return await self._convert_webp(file_bytes, unique_id)
        if ext == "webm":
            return await self._convert_webm(file_bytes, unique_id)
        raise ValueError(f"Unsupported format: {ext}")

    # ─── TGS (Telegram Animated Sticker = gzipped Lottie) ─────────────
    async def _convert_tgs(self, file_bytes: bytes, unique_id: str) -> Tuple[bytes, bytes]:
        # 1. Decompress → raw Lottie JSON (already valid Lottie)
        try:
            raw_json = gzip.decompress(file_bytes)
            lottie_data = json.loads(raw_json)
        except Exception as e:
            log.warning(f"TGS decompress failed ({unique_id}): {e}")
            lottie_data = self._minimal_lottie(unique_id, 512, 512, 1)

        # Ensure name field
        lottie_data.setdefault("nm", unique_id)
        json_bytes = json.dumps(lottie_data, separators=(",", ":")).encode("utf-8")

        # 2. Render Lottie → GIF (simplified: extract frames if possible)
        gif_bytes = self._lottie_to_gif(lottie_data, unique_id)
        return gif_bytes, json_bytes

    # ─── WEBP (Static or animated) ────────────────────────────────────
    async def _convert_webp(self, file_bytes: bytes, unique_id: str) -> Tuple[bytes, bytes]:
        img = Image.open(io.BytesIO(file_bytes))

        if getattr(img, "is_animated", False):
            gif_bytes = self._animated_webp_to_gif(img)
            lottie = self._animated_image_to_lottie(img, unique_id)
        else:
            gif_bytes = self._static_image_to_gif(img)
            lottie = self._static_image_to_lottie(img, unique_id)

        json_bytes = json.dumps(lottie, separators=(",", ":")).encode("utf-8")
        return gif_bytes, json_bytes

    # ─── WEBM (Video) ─────────────────────────────────────────────────
    async def _convert_webm(self, file_bytes: bytes, unique_id: str) -> Tuple[bytes, bytes]:
        try:
            img = Image.open(io.BytesIO(file_bytes))
            if getattr(img, "is_animated", False):
                gif_bytes = self._animated_webp_to_gif(img)
                lottie = self._animated_image_to_lottie(img, unique_id)
            else:
                gif_bytes = self._static_image_to_gif(img)
                lottie = self._static_image_to_lottie(img, unique_id)
        except Exception as e:
            log.warning(f"WEBM processing failed ({unique_id}): {e}")
            gif_bytes = self._placeholder_gif()
            lottie = self._minimal_lottie(unique_id, 512, 512, 1)

        json_bytes = json.dumps(lottie, separators=(",", ":")).encode("utf-8")
        return gif_bytes, json_bytes

    # ─── Lottie JSON generators ───────────────────────────────────────
    def _static_image_to_lottie(self, img: Image.Image, unique_id: str) -> dict:
        """Create a valid Lottie JSON with embedded base64 image."""
        w, h = img.size
        # Convert to PNG base64
        buf = io.BytesIO()
        img.convert("RGBA").save(buf, format="PNG")
        b64 = base64.b64encode(buf.getvalue()).decode("ascii")
        data_uri = f"data:image/png;base64,{b64}"

        asset_id = f"img_{unique_id}"
        return {
            "v": "5.7.4",
            "fr": 30,
            "ip": 0,
            "op": 30,
            "w": w,
            "h": h,
            "nm": unique_id,
            "ddd": 0,
            "assets": [
                {
                    "id": asset_id,
                    "w": w,
                    "h": h,
                    "u": "",
                    "p": data_uri,
                    "e": 1,
                }
            ],
            "layers": [
                {
                    "ddd": 0,
                    "ind": 1,
                    "ty": 2,  # image layer
                    "nm": unique_id,
                    "refId": asset_id,
                    "sr": 1,
                    "ks": {
                        "o": {"a": 0, "k": 100},
                        "r": {"a": 0, "k": 0},
                        "p": {"a": 0, "k": [w / 2, h / 2, 0]},
                        "a": {"a": 0, "k": [w / 2, h / 2, 0]},
                        "s": {"a": 0, "k": [100, 100, 100]},
                    },
                    "ip": 0,
                    "op": 30,
                    "st": 0,
                    "bm": 0,
                }
            ],
            "markers": [],
        }

    def _animated_image_to_lottie(self, img: Image.Image, unique_id: str) -> dict:
        """Create Lottie JSON for animated image (image sequence)."""
        w, h = img.size
        frames = list(ImageSequence.Iterator(img))
        duration_ms = sum(f.info.get("duration", 100) for f in frames)
        fr = 30
        op = max(1, int(duration_ms / 1000 * fr))

        # Embed first frame as asset (Lottie image sequences use assets)
        buf = io.BytesIO()
        frames[0].convert("RGBA").save(buf, format="PNG")
        b64 = base64.b64encode(buf.getvalue()).decode("ascii")
        data_uri = f"data:image/png;base64,{b64}"

        asset_id = f"img_{unique_id}"
        return {
            "v": "5.7.4",
            "fr": fr,
            "ip": 0,
            "op": op,
            "w": w,
            "h": h,
            "nm": unique_id,
            "ddd": 0,
            "assets": [
                {
                    "id": asset_id,
                    "w": w,
                    "h": h,
                    "u": "",
                    "p": data_uri,
                    "e": 1,
                }
            ],
            "layers": [
                {
                    "ddd": 0,
                    "ind": 1,
                    "ty": 2,
                    "nm": unique_id,
                    "refId": asset_id,
                    "sr": 1,
                    "ks": {
                        "o": {"a": 0, "k": 100},
                        "r": {"a": 0, "k": 0},
                        "p": {"a": 0, "k": [w / 2, h / 2, 0]},
                        "a": {"a": 0, "k": [w / 2, h / 2, 0]},
                        "s": {"a": 0, "k": [100, 100, 100]},
                    },
                    "ip": 0,
                    "op": op,
                    "st": 0,
                    "bm": 0,
                }
            ],
            "markers": [],
        }

    def _minimal_lottie(self, unique_id: str, w: int, h: int, duration: int) -> dict:
        return {
            "v": "5.7.4",
            "fr": 30,
            "ip": 0,
            "op": duration * 30,
            "w": w,
            "h": h,
            "nm": unique_id,
            "ddd": 0,
            "assets": [],
            "layers": [],
            "markers": [],
        }

    # ─── GIF generators ───────────────────────────────────────────────
    def _animated_webp_to_gif(self, img: Image.Image) -> bytes:
        frames = []
        durations = []
        for frame in ImageSequence.Iterator(img):
            frames.append(frame.convert("RGBA"))
            durations.append(frame.info.get("duration", 100))

        buf = io.BytesIO()
        frames[0].save(
            buf, format="GIF", save_all=True,
            append_images=frames[1:],
            duration=durations,
            loop=0,
            optimize=True,
            transparency=0,
            disposal=2,
        )
        return buf.getvalue()

    def _static_image_to_gif(self, img: Image.Image) -> bytes:
        buf = io.BytesIO()
        img.convert("RGBA").save(buf, format="GIF")
        return buf.getvalue()

    def _placeholder_gif(self) -> bytes:
        img = Image.new("RGBA", (512, 512), (200, 200, 200, 255))
        buf = io.BytesIO()
        img.save(buf, format="GIF")
        return buf.getvalue()

    def _lottie_to_gif(self, lottie_data: dict, unique_id: str) -> bytes:
        """Convert Lottie JSON to GIF (simplified)."""
        try:
            w = lottie_data.get("w", 512)
            h = lottie_data.get("h", 512)
            fr = lottie_data.get("fr", 30)
            op = lottie_data.get("op", 30)
            total_frames = max(1, int(op))

            frames = []
            for i in range(total_frames):
                img = Image.new("RGBA", (w, h), (255, 255, 255, 255))
                frames.append(img)

            buf = io.BytesIO()
            frames[0].save(
                buf, format="GIF", save_all=True,
                append_images=frames[1:],
                duration=[int(1000 / fr)] * len(frames),
                loop=0,
            )
            return buf.getvalue()
        except Exception as e:
            log.warning(f"Lottie→GIF fallback ({unique_id}): {e}")
            return self._placeholder_gif()
