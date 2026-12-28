import json

import pytest

from app.modules.category_lookup.api import prediction_input
from app.modules.products.export import current_uu_bytes
from app.modules.products.main_images import is_video, main_images


VIDEO = "https://v3-dy-o.zjcdn.com/a/video/tos/demo?x=1&mime_type=video_mp4"
PHOTO = "https://p3-item.ecombdimg.com/img/video-cover.jpg?source=video_mp4&size=2"


@pytest.mark.parametrize("video", [
    VIDEO, "https://example.invalid/play?Mime_Type=Video%2FMP4",
    "https://example.invalid/media.MP4?name=test.jpg", "https://example.invalid/live.m3u8",
])
def test_video_detection_keeps_opaque_and_signed_image_urls(video):
    assert is_video(video)
    values = [PHOTO, video, "https://example.invalid/video/path", PHOTO]
    assert main_images(values) == [values[0], values[2], values[3]]


@pytest.mark.parametrize("package, key, field", [
    ({"goodsInfo": {"goodsName": "商品", "goodsImageList": [VIDEO, PHOTO],
                    "videoUrl": VIDEO}}, "goodsInfo", "goodsImageList"),
    ({"product": {"title": "商品"}, "images": {"main": [{"url": VIDEO}, {"url": PHOTO, "id": 4}]}},
     "images", "main"),
])
def test_legacy_video_excluded_from_prediction_and_export_only_in_main_images(package, key, field):
    raw = json.dumps(package)
    assert prediction_input({"uu_text": raw})[:2] == ("商品", PHOTO)
    data, _ = current_uu_bytes({"uu_text": raw}, 10000)
    package[key][field].pop(0)
    assert json.loads(data) == package
    assert current_uu_bytes({"uu_text": data.decode()}, 10000)[0] == data
