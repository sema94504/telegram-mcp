from typing import Any

from telethon.tl import types

PHOTO_SIZES = (types.PhotoSize, types.PhotoSizeProgressive)


def photo_size_bytes(size: Any) -> int:
    if isinstance(size, types.PhotoSizeProgressive):
        return max(size.sizes, default=0)
    return size.size


def _downloadable(sizes: list[Any]) -> list[Any]:
    return [s for s in sizes if isinstance(s, PHOTO_SIZES) and photo_size_bytes(s) > 0]


def pick_photo_size(sizes: list[Any], max_bytes: int) -> Any | None:
    fitting = [s for s in _downloadable(sizes) if photo_size_bytes(s) <= max_bytes]
    return max(fitting, key=lambda s: s.w * s.h, default=None)


def smallest_photo_bytes(sizes: list[Any]) -> int | None:
    return min((photo_size_bytes(s) for s in _downloadable(sizes)), default=None)
