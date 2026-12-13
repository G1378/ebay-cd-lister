"""Ingestion, validation and cropping. The stored original is never modified."""
import io
from PIL import Image, ImageOps, ImageEnhance
from ..config import num

FORMATS = {"JPEG": "image/jpeg", "MPO": "image/jpeg", "PNG": "image/png", "WEBP": "image/webp",
           "GIF": "image/gif", "BMP": "image/bmp", "TIFF": "image/tiff"}


def load(raw: bytes):
    """Returns (oriented RGB image, metadata). Raises ValueError with a user-facing reason."""
    if len(raw) > num("MAX_UPLOAD_MB", 25) * 1_000_000:
        raise ValueError("file is too large")
    try:
        im = Image.open(io.BytesIO(raw))
        fmt, (w, h) = im.format, im.size
        if fmt not in FORMATS:
            raise ValueError(f"unsupported format {fmt}")
        if w * h > num("MAX_MEGAPIXELS", 60) * 1_000_000:
            raise ValueError("image resolution is too large")
        if min(w, h) < 100:
            raise ValueError("image is too small (under 100px)")
        orientation = im.getexif().get(274, 1)
        im = ImageOps.exif_transpose(im).convert("RGB")
    except ValueError:
        raise
    except Exception as e:
        raise ValueError(f"not a readable image ({type(e).__name__}); HEIC is not supported")
    return im, {"format": fmt, "mime": FORMATS[fmt], "width": im.width, "height": im.height,
                "bytes": len(raw), "exif_orientation": orientation}


def fit(im, max_side, max_pixels=None):
    scale = min(1.0, max_side / max(im.size))
    if max_pixels:
        scale = min(scale, (max_pixels / (im.width * im.height)) ** 0.5)
    if scale >= 1:
        return im
    return im.resize((max(1, int(im.width * scale)), max(1, int(im.height * scale))), Image.LANCZOS)


def jpeg(im, quality=90):
    out = io.BytesIO()
    im.save(out, "JPEG", quality=quality)
    return out.getvalue()


def crop(im, box, pad=0.0):
    """box = [x0,y0,x1,y1] in original pixels; pad is a fraction of the box size on each side."""
    x0, y0, x1, y1 = box
    dx, dy = (x1 - x0) * pad, (y1 - y0) * pad
    return im.crop((max(0, int(x0 - dx)), max(0, int(y0 - dy)),
                    min(im.width, int(x1 + dx + .5)), min(im.height, int(y1 + dy + .5))))


def enhance(im):
    """For difficult objects: lift contrast and sharpness, upscale small crops."""
    im = ImageOps.autocontrast(im, cutoff=1)
    if max(im.size) < 600:
        s = 600 / max(im.size)
        im = im.resize((int(im.width * s), int(im.height * s)), Image.LANCZOS)
    return ImageEnhance.Sharpness(im).enhance(1.6)
