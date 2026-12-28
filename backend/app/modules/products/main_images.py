"""Keep video URLs out of product main images without rewriting CDN URLs."""

from urllib.parse import parse_qsl, unquote, urlsplit


def is_video(value) -> bool:
    if isinstance(value, dict):
        value = value.get("url")
    if not isinstance(value, str):
        return False
    try:
        parsed = urlsplit(value.strip())
    except ValueError:
        return False
    if unquote(parsed.path).lower().endswith((".mp4", ".m4v", ".mov", ".webm", ".m3u8", ".flv", ".mkv", ".avi")):
        return True
    # Douyin playback URLs often have no extension, but specify mime_type=video_mp4.
    return any(key.lower() in {"mime_type", "mime", "content-type"}
               and mime.lower().startswith(("video_", "video/"))
               for key, mime in parse_qsl(parsed.query))


def main_images(values):
    return [value for value in values if not is_video(value)]


def filter_package_main_images(package) -> bool:
    changed = False
    for section, field in (("goodsInfo", "goodsImageList"), ("images", "main")):
        parent = package.get(section) if isinstance(package, dict) else None
        values = parent.get(field) if isinstance(parent, dict) else None
        if isinstance(values, list):
            images = main_images(values)
            if len(images) != len(values):
                parent[field] = images
                changed = True
    return changed
