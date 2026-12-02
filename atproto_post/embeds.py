"""Embeds for posts. Pure functions, no network."""

from __future__ import annotations

from dataclasses import dataclass

IMAGES_EMBED = "app.bsky.embed.images"
MAX_IMAGES = 4


@dataclass(frozen=True)
class Image:
    """One picture in a post: its blob ref from `upload_blob`, its alt text,
    and its size in pixels, which Bluesky uses to lay it out before it loads."""
    blob: dict
    alt: str
    width: int
    height: int


def _image(item: Image | tuple) -> Image:
    if isinstance(item, Image):
        return item
    try:
        blob, alt, (width, height) = item
    except (TypeError, ValueError) as exc:
        raise ValueError("an image is Image(...) or (blob, alt, (width, height))") from exc
    return Image(blob=blob, alt=alt, width=width, height=height)


def images_embed(images: list[Image | tuple]) -> dict:
    """An `app.bsky.embed.images` embed for `post(..., embed=)`.

    Each image is an `Image` or a `(blob, alt, (width, height))` tuple, one
    to four of them. Alt text is required: an image without it is invisible
    to anyone using a screen reader. `aspectRatio` is always written: without
    it Bluesky crops the picture to a square until it loads.

    Measuring the picture is the app's job (it already has the image open to
    make it); this library doesn't depend on an imaging package."""
    items = [_image(item) for item in images]
    if not 1 <= len(items) <= MAX_IMAGES:
        raise ValueError(f"a post holds 1 to {MAX_IMAGES} images, not {len(items)}")
    out = []
    for image in items:
        if not isinstance(image.blob, dict) or image.blob.get("$type") != "blob":
            raise ValueError("an image's blob is the ref upload_blob returned")
        if not isinstance(image.alt, str) or not image.alt.strip():
            raise ValueError("every image needs alt text")
        for side in (image.width, image.height):
            if isinstance(side, bool) or not isinstance(side, int) or side <= 0:
                raise ValueError(f"image size must be positive whole pixels, "
                                 f"not {image.width}x{image.height}")
        out.append({"alt": image.alt, "image": image.blob,
                    "aspectRatio": {"width": image.width, "height": image.height}})
    return {"$type": IMAGES_EMBED, "images": out}
