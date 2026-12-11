
"""
Sticker converters:
TGS  -> animated GIF + original animated Lottie JSON
WEBP -> animated GIF + animated Lottie JSON
WEBM -> animated GIF + animated Lottie JSON

Raster animations are represented in Lottie as embedded PNG
image assets displayed in sequence using layer in/out points.
"""

import base64
import gzip
import io
import json
import logging
import shutil
import subprocess
import tempfile

from pathlib import Path

from PIL import Image, ImageSequence

log = logging.getLogger("sticker-bot.converters")

FPS = 30
VIDEO_FPS = 15
MAX_VIDEO_SIZE = 512


class StickerConverter:

    def convert(self, file_bytes, ext, unique_id):
        ext = ext.lower().lstrip(".")

        if ext == "tgs":
            return self._convert_tgs(file_bytes, unique_id)

        if ext == "webp":
            return self._convert_webp(file_bytes, unique_id)

        if ext == "webm":
            return self._convert_webm(file_bytes, unique_id)

        raise ValueError(f"Unsupported format: {ext}")

    # --------------------------------------------------
    # TGS: preserve original Lottie JSON and render GIF
    # --------------------------------------------------

    def _convert_tgs(self, file_bytes, unique_id):
        raw_json = gzip.decompress(file_bytes)
        lottie_data = json.loads(raw_json.decode("utf-8"))

        lottie_data.setdefault("nm", unique_id)

        json_bytes = self._json_bytes(lottie_data)

        from rlottie_python import LottieAnimation

        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "sticker.tgs"
            target = Path(tmp) / "sticker.gif"

            source.write_bytes(file_bytes)

            animation = LottieAnimation.from_tgs(
                path=str(source)
            )

            animation.save_animation(
                str(target),
                fps=FPS,
            )

            if not target.exists() or target.stat().st_size == 0:
                raise RuntimeError("TGS GIF rendering failed")

            gif_bytes = target.read_bytes()

        return gif_bytes, json_bytes

    # --------------------------------------------------
    # Animated WEBP
    # --------------------------------------------------

    def _convert_webp(self, file_bytes, unique_id):
        frames = []
        durations = []

        with Image.open(io.BytesIO(file_bytes)) as source:
            default_duration = int(source.info.get("duration", 100))

            for frame in ImageSequence.Iterator(source):
                frames.append(frame.convert("RGBA").copy())

                duration = int(
                    frame.info.get("duration", default_duration)
                )

                durations.append(max(20, duration))

        if not frames:
            raise ValueError("WEBP contains no frames")

        gif_bytes = self._frames_to_gif(frames, durations)

        lottie_data = self._frames_to_lottie(
            frames,
            durations,
            unique_id,
        )

        return gif_bytes, self._json_bytes(lottie_data)

    # --------------------------------------------------
    # WEBM video
    # --------------------------------------------------

    def _convert_webm(self, file_bytes, unique_id):
        if not shutil.which("ffmpeg"):
            raise RuntimeError("FFmpeg is not installed")

        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "input.webm"
            frame_pattern = Path(tmp) / "frame_%06d.png"

            source.write_bytes(file_bytes)

            video_filter = (
                f"fps={VIDEO_FPS},"
                f"scale={MAX_VIDEO_SIZE}:{MAX_VIDEO_SIZE}:"
                "force_original_aspect_ratio=decrease:"
                "flags=lanczos,"
                f"pad={MAX_VIDEO_SIZE}:{MAX_VIDEO_SIZE}:"
                "(ow-iw)/2:(oh-ih)/2:color=black@0"
            )

            command = [
                "ffmpeg",
                "-y",
                "-v",
                "error",
                "-i",
                str(source),
                "-vf",
                video_filter,
                "-vsync",
                "0",
                str(frame_pattern),
            ]

            result = subprocess.run(
                command,
                capture_output=True,
                timeout=120,
            )

            if result.returncode != 0:
                error = result.stderr.decode(
                    "utf-8",
                    "replace",
                )[-1000:]

                raise RuntimeError(
                    f"WEBM frame extraction failed: {error}"
                )

            frame_paths = sorted(
                Path(tmp).glob("frame_*.png")
            )

            if not frame_paths:
                raise RuntimeError("WEBM contains no extractable frames")

            frames = []

            for frame_path in frame_paths:
                with Image.open(frame_path) as image:
                    frames.append(image.convert("RGBA").copy())

            durations = [
                max(20, round(1000 / VIDEO_FPS))
                for _ in frames
            ]

            gif_bytes = self._frames_to_gif(
                frames,
                durations,
            )

            lottie_data = self._frames_to_lottie(
                frames,
                durations,
                unique_id,
            )

        return gif_bytes, self._json_bytes(lottie_data)

    # --------------------------------------------------
    # GIF creation
    # --------------------------------------------------

    @staticmethod
    def _frames_to_gif(frames, durations):
        if not frames:
            raise ValueError("No frames to create GIF")

        rgba_frames = [
            frame.convert("RGBA")
            for frame in frames
        ]

        output = io.BytesIO()

        rgba_frames[0].save(
            output,
            format="GIF",
            save_all=True,
            append_images=rgba_frames[1:],
            duration=durations[:len(rgba_frames)],
            loop=0,
            disposal=2,
            optimize=False,
        )

        result = output.getvalue()

        if not result:
            raise RuntimeError("GIF encoding failed")

        return result

    # --------------------------------------------------
    # Animated raster frames -> Lottie JSON
    # --------------------------------------------------

    @staticmethod
    def _frames_to_lottie(frames, durations, unique_id):
        if not frames:
            raise ValueError("No frames for Lottie animation")

        width, height = frames[0].size

        safe_id = "".join(
            char
            for char in str(unique_id)
            if char.isalnum() or char in "_-"
        )[:48] or "sticker"

        assets = []
        layers = []

        current_frame = 0

        for index, (frame, duration_ms) in enumerate(
            zip(frames, durations)
        ):
            frame = frame.convert("RGBA")

            if frame.size != (width, height):
                canvas = Image.new(
                    "RGBA",
                    (width, height),
                    (0, 0, 0, 0),
                )

                x = (width - frame.width) // 2
                y = (height - frame.height) // 2

                canvas.alpha_composite(frame, (x, y))
                frame = canvas

            png_buffer = io.BytesIO()
            frame.save(png_buffer, format="PNG")

            encoded = base64.b64encode(
                png_buffer.getvalue()
            ).decode("ascii")

            asset_id = f"img_{safe_id}_{index}"

            assets.append({
                "id": asset_id,
                "w": width,
                "h": height,
                "u": "",
                "p": "data:image/png;base64," + encoded,
                "e": 1,
            })

            frame_count = max(
                1,
                round((max(20, duration_ms) * FPS) / 1000),
            )

            next_frame = current_frame + frame_count

            layers.append({
                "ddd": 0,
                "ind": index + 1,
                "ty": 2,
                "nm": f"{safe_id}_frame_{index}",
                "refId": asset_id,
                "sr": 1,
                "ks": {
                    "o": {
                        "a": 0,
                        "k": 100,
                    },
                    "r": {
                        "a": 0,
                        "k": 0,
                    },
                    "p": {
                        "a": 0,
                        "k": [
                            width / 2,
                            height / 2,
                            0,
                        ],
                    },
                    "a": {
                        "a": 0,
                        "k": [
                            width / 2,
                            height / 2,
                            0,
                        ],
                    },
                    "s": {
                        "a": 0,
                        "k": [
                            100,
                            100,
                            100,
                        ],
                    },
                },
                "ip": current_frame,
                "op": next_frame,
                "st": 0,
                "bm": 0,
            })

            current_frame = next_frame

        return {
            "v": "5.7.4",
            "fr": FPS,
            "ip": 0,
            "op": current_frame,
            "w": width,
            "h": height,
            "nm": str(unique_id),
            "ddd": 0,
            "assets": assets,
            "layers": layers,
            "markers": [],
        }

    # --------------------------------------------------
    # JSON serialization
    # --------------------------------------------------

    @staticmethod
    def _json_bytes(data):
        return json.dumps(
            data,
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
