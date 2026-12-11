
"""
Sticker converters:
TGS  -> animated GIF + original Lottie JSON
WEBP -> GIF + Lottie JSON
WEBM -> GIF using FFmpeg + Lottie JSON

The JSON generated for raster images contains the first frame
as an embedded image. It does not recreate their full animation.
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

    # TGS
    def _convert_tgs(self, file_bytes, unique_id):

        raw_json = gzip.decompress(file_bytes)

        lottie_data = json.loads(
            raw_json.decode("utf-8")
        )

        lottie_data.setdefault("nm", unique_id)

        json_bytes = json.dumps(
            lottie_data,
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")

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
                fps=30,
            )

            if not target.exists():
                raise RuntimeError("TGS GIF rendering failed")

            gif_bytes = target.read_bytes()

        return gif_bytes, json_bytes

    # WEBP
    def _convert_webp(self, file_bytes, unique_id):

        with Image.open(io.BytesIO(file_bytes)) as source:

            frames = []
            durations = []

            for frame in ImageSequence.Iterator(source):

                frames.append(
                    frame.convert("RGBA").copy()
                )

                durations.append(
                    max(
                        20,
                        int(
                            frame.info.get(
                                "duration",
                                source.info.get("duration", 100),
                            )
                        ),
                    )
                )

            if not frames:
                raise ValueError("WEBP contains no frames")

            gif_bytes = self._frames_to_gif(
                frames,
                durations,
            )

            lottie_data = self._image_to_lottie(
                frames[0],
                unique_id,
            )

        json_bytes = self._json_bytes(lottie_data)

        return gif_bytes, json_bytes

    # WEBM
    def _convert_webm(self, file_bytes, unique_id):

        if not shutil.which("ffmpeg"):
            raise RuntimeError("FFmpeg is not installed")

        with tempfile.TemporaryDirectory() as tmp:

            source = Path(tmp) / "input.webm"
            target = Path(tmp) / "output.gif"
            first_frame = Path(tmp) / "first.png"

            source.write_bytes(file_bytes)

            command = [
                "ffmpeg",
                "-y",
                "-v",
                "error",
                "-i",
                str(source),
                "-t",
                "8",
                "-filter_complex",
                (
                    "[0:v]fps=15,scale=512:512:"
                    "force_original_aspect_ratio=decrease,"
                    "pad=512:512:(ow-iw)/2:(oh-ih)/2:color=black,"
                    "split[a][b];"
                    "[a]palettegen=reserve_transparent=1[p];"
                    "[b][p]paletteuse=alpha_threshold=128"
                ),
                "-loop",
                "0",
                str(target),
            ]

            result = subprocess.run(
                command,
                capture_output=True,
                timeout=90,
            )

            if result.returncode != 0 or not target.exists():

                error = result.stderr.decode(
                    "utf-8",
                    "replace",
                )[-500:]

                raise RuntimeError(
                    f"WEBM conversion failed: {error}"
                )

            gif_bytes = target.read_bytes()

            frame_result = subprocess.run(
                [
                    "ffmpeg",
                    "-y",
                    "-v",
                    "error",
                    "-i",
                    str(source),
                    "-frames:v",
                    "1",
                    str(first_frame),
                ],
                capture_output=True,
                timeout=30,
            )

            if frame_result.returncode != 0 or not first_frame.exists():
                raise RuntimeError("Could not extract WEBM first frame")

            with Image.open(first_frame) as image:

                lottie_data = self._image_to_lottie(
                    image.convert("RGBA"),
                    unique_id,
                )

        json_bytes = self._json_bytes(lottie_data)

        return gif_bytes, json_bytes

    # GIF creation
    @staticmethod
    def _frames_to_gif(frames, durations):

        converted = []

        for frame in frames:

            rgba = frame.convert("RGBA")

            alpha = rgba.getchannel("A")

            rgb = Image.new(
                "RGB",
                rgba.size,
                (255, 255, 255),
            )

            rgb.paste(
                rgba.convert("RGB"),
                mask=alpha,
            )

            palette = rgb.quantize(
                colors=255,
                method=Image.Quantize.MEDIANCUT,
            )

            palette.putpalette(
                palette.getpalette()
            )

            transparency_mask = alpha.point(
                lambda value: 255 if value < 128 else 0
            )

            palette.paste(
                255,
                mask=transparency_mask,
            )

            converted.append(palette)

        output = io.BytesIO()

        converted[0].save(
            output,
            format="GIF",
            save_all=True,
            append_images=converted[1:],
            duration=durations[:len(converted)],
            loop=0,
            disposal=2,
            transparency=255,
            optimize=False,
        )

        return output.getvalue()

    # Lottie JSON for raster images
    @staticmethod
    def _image_to_lottie(image, unique_id):

        image = image.convert("RGBA")

        width, height = image.size

        png_buffer = io.BytesIO()

        image.save(
            png_buffer,
            format="PNG",
        )

        encoded = base64.b64encode(
            png_buffer.getvalue()
        ).decode("ascii")

        asset_id = "image_" + "".join(
            char
            for char in unique_id
            if char.isalnum() or char in "_-"
        )[:64]

        return {
            "v": "5.7.4",
            "fr": 30,
            "ip": 0,
            "op": 30,
            "w": width,
            "h": height,
            "nm": unique_id,
            "ddd": 0,
            "assets": [
                {
                    "id": asset_id,
                    "w": width,
                    "h": height,
                    "u": "",
                    "p": (
                        "data:image/png;base64,"
                        + encoded
                    ),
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
                    "ip": 0,
                    "op": 30,
                    "st": 0,
                    "bm": 0,
                }
            ],
            "markers": [],
        }

    @staticmethod
    def _json_bytes(data):

        return json.dumps(
            data,
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
