"""Robust decoding of uploaded page images into 8-bit RGB."""
import numpy as np
from PIL import Image

# Modes whose pixel values are wider than 8 bits. PIL's convert("RGB") clips these to 0-255
# instead of scaling, so a 16-bit grayscale page (values up to 65535) becomes ~99% white and
# only the darkest ink (e.g. sound-effect lettering) survives.
_WIDE_INT_MODES = {"I;16", "I;16L", "I;16B", "I;16N", "I"}
_SIXTEEN_BIT_MODES = {"I;16", "I;16L", "I;16B", "I;16N"}


def to_rgb8(image: Image.Image) -> Image.Image:
    """Returns an 8-bit RGB copy of any PIL image, scaling high bit-depth data correctly."""
    mode = image.mode

    if mode in _WIDE_INT_MODES or mode == "F":
        arr = np.asarray(image)
        if mode == "F":
            # Float images are 0..1 or 0..255 by convention.
            scale = 255.0 if arr.size and float(np.nanmax(arr)) <= 1.0 else 1.0
            arr8 = np.clip(np.nan_to_num(arr) * scale, 0, 255)
        else:
            # I;16* is always 0..65535. Mode "I" is ambiguous (older Pillow opens 16-bit PNGs
            # as "I"), so treat it as 16-bit only when values exceed the 8-bit range.
            if mode in _SIXTEEN_BIT_MODES:
                max_val = 65535.0
            else:
                max_val = 65535.0 if arr.size and int(arr.max()) > 255 else 255.0
            arr8 = np.clip(arr.astype(np.float32) * (255.0 / max_val), 0, 255)
        return Image.fromarray(arr8.round().astype(np.uint8)).convert("RGB")  # 2-D uint8 -> "L"

    # Transparency: composite on white (dropping alpha would leave transparent areas black).
    if mode in ("RGBA", "LA", "PA") or (mode == "P" and "transparency" in image.info):
        rgba = image.convert("RGBA")
        background = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
        return Image.alpha_composite(background, rgba).convert("RGB")

    return image.convert("RGB")
