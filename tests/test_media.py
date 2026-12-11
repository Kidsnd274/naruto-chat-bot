import base64
from datetime import timedelta
from io import BytesIO
import logging
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

PIL = pytest.importorskip("PIL.Image")


class FakeTelegramFile:
    def __init__(self, data, file_size=None):
        self.data = data
        self.file_size = len(data) if file_size is None else file_size

    async def download_to_memory(self, out):
        out.write(self.data)


class FakeMedia:
    def __init__(self, data=b"", **attrs):
        self.data = data
        self.file_size = attrs.pop("file_size", len(data))
        self.downloads = 0
        for key, value in attrs.items():
            setattr(self, key, value)

    async def get_file(self):
        self.downloads += 1
        return FakeTelegramFile(self.data, self.file_size)


class FakeMessage:
    def __init__(self):
        self.photo = []
        self.sticker = None
        self.animation = None
        self.video = None
        self.video_note = None
        self.document = None


def image_bytes(fmt="JPEG", size=(16, 8), color="red"):
    output = BytesIO()
    mode = "RGB" if fmt in ("JPEG", "BMP") else "RGBA"
    PIL.new(mode, size, color).save(output, format=fmt)
    return output.getvalue()


@pytest.fixture
def media_module():
    from naruto import media
    return media


async def test_photo_downloads_largest_and_preserves_jpeg(media_module):
    small = FakeMedia(image_bytes(size=(4, 4)))
    large_bytes = image_bytes(size=(20, 10))
    large = FakeMedia(large_bytes)
    message = FakeMessage()
    message.photo = [small, large]

    attachments, marker = await media_module.extract_attachments(message, 1_000_000)

    assert marker is None
    assert small.downloads == 0
    assert base64.b64decode(attachments[0]["base64"]) == large_bytes
    assert attachments[0]["mime_type"] == "image/jpeg"
    assert (attachments[0]["width"], attachments[0]["height"]) == (20, 10)


@pytest.mark.parametrize("fmt,mime", [("PNG", "image/png"), ("WEBP", "image/webp")])
async def test_supported_static_formats_are_preserved(media_module, fmt, mime):
    source = image_bytes(fmt=fmt)
    message = FakeMessage()
    message.document = FakeMedia(source, mime_type=mime, thumbnail=None)

    attachments, marker = await media_module.extract_attachments(message, 1_000_000)

    assert marker is None
    assert base64.b64decode(attachments[0]["base64"]) == source
    assert attachments[0]["mime_type"] == mime


async def test_unsupported_static_image_is_normalized_to_png(media_module):
    message = FakeMessage()
    message.document = FakeMedia(
        image_bytes(fmt="BMP"),
        mime_type="image/bmp",
        thumbnail=None,
    )

    attachments, marker = await media_module.extract_attachments(message, 1_000_000)

    assert marker is None
    assert attachments[0]["mime_type"] == "image/png"
    assert base64.b64decode(attachments[0]["base64"]).startswith(b"\x89PNG")


@pytest.mark.parametrize("attribute,kind,mime", [
    ("animation", "animation", "video/mp4"),
    ("video", "video", "video/mp4"),
    ("video_note", "video_note", "video/mp4"),
    ("document", "video_document", "video/webm"),
])
async def test_moving_media_prefers_thumbnail(media_module, attribute, kind, mime):
    thumbnail = FakeMedia(image_bytes(fmt="PNG", size=(2000, 1000)))
    source = FakeMedia(
        b"not downloaded",
        mime_type=mime,
        thumbnail=thumbnail,
        duration=20,
    )
    message = FakeMessage()
    setattr(message, attribute, source)

    attachments, marker = await media_module.extract_attachments(message, 1_000_000)

    assert marker is None
    assert source.downloads == 0
    assert thumbnail.downloads == 1
    assert attachments[0]["kind"] == kind
    assert attachments[0]["mime_type"] == "image/jpeg"
    assert max(attachments[0]["width"], attachments[0]["height"]) == 1280


async def test_static_sticker_is_stored_as_webp(media_module):
    message = FakeMessage()
    message.sticker = FakeMedia(
        image_bytes(fmt="WEBP"),
        is_animated=False,
        is_video=False,
        thumbnail=None,
        emoji="🍥",
    )

    attachments, marker = await media_module.extract_attachments(message, 1_000_000)

    assert marker is None
    assert attachments[0]["kind"] == "sticker"
    assert attachments[0]["mime_type"] == "image/webp"


async def test_missing_video_thumbnail_uses_ffmpeg_fallback(media_module, monkeypatch):
    frame = image_bytes(fmt="PNG")
    calls = []
    monkeypatch.setattr(
        media_module,
        "_extract_video_frame",
        lambda data, mime, duration: calls.append((data, mime, duration)) or frame,
    )
    message = FakeMessage()
    message.video = FakeMedia(
        b"video bytes",
        mime_type="video/mp4",
        thumbnail=None,
        duration=40,
    )

    attachments, marker = await media_module.extract_attachments(message, 1_000_000)

    assert marker is None
    assert calls == [(b"video bytes", "video/mp4", 40.0)]
    assert attachments[0]["mime_type"] == "image/jpeg"


async def test_animated_tgs_sticker_uses_lottie_fallback(media_module, monkeypatch):
    frame = image_bytes(fmt="PNG")
    monkeypatch.setattr(media_module, "_render_tgs_frame", lambda data: frame)
    message = FakeMessage()
    message.sticker = FakeMedia(
        b"tgs bytes",
        is_animated=True,
        is_video=False,
        thumbnail=None,
    )

    attachments, marker = await media_module.extract_attachments(message, 1_000_000)

    assert marker is None
    assert attachments[0]["kind"] == "sticker"
    assert attachments[0]["mime_type"] == "image/jpeg"


async def test_video_sticker_prefers_thumbnail(media_module):
    thumbnail = FakeMedia(image_bytes(fmt="PNG"))
    message = FakeMessage()
    message.sticker = FakeMedia(
        b"webm bytes",
        is_animated=False,
        is_video=True,
        thumbnail=thumbnail,
    )

    attachments, marker = await media_module.extract_attachments(message, 1_000_000)

    assert marker is None
    assert message.sticker.downloads == 0
    assert thumbnail.downloads == 1
    assert attachments[0]["kind"] == "sticker"


async def test_gif_document_uses_frame_extraction(media_module, monkeypatch):
    frame = image_bytes(fmt="PNG")
    calls = []
    monkeypatch.setattr(
        media_module,
        "_extract_video_frame",
        lambda data, mime, duration: calls.append((data, mime, duration)) or frame,
    )
    message = FakeMessage()
    message.document = FakeMedia(
        b"gif bytes",
        mime_type="image/gif",
        thumbnail=None,
    )

    attachments, marker = await media_module.extract_attachments(message, 1_000_000)

    assert marker is None
    assert calls == [(b"gif bytes", "image/gif", 0)]
    assert attachments[0]["kind"] == "image_document"


def test_telegram_timedelta_duration_is_supported(media_module):
    message = FakeMessage()
    message.video = FakeMedia(
        b"video",
        mime_type="video/mp4",
        thumbnail=FakeMedia(image_bytes()),
        duration=timedelta(seconds=24),
    )

    assert media_module.describe_media(message).duration == 24


async def test_oversized_media_degrades_without_download(media_module):
    source = FakeMedia(image_bytes(), file_size=101)
    message = FakeMessage()
    message.photo = [source]

    attachments, marker = await media_module.extract_attachments(message, 100)

    assert attachments == []
    assert marker == "[media unavailable: too large]"
    assert source.downloads == 0


async def test_corrupt_media_and_errors_never_log_download_details(media_module, caplog):
    class FailingMedia(FakeMedia):
        async def get_file(self):
            raise RuntimeError("https://api.telegram.org/file/SECRET_TOKEN")

    message = FakeMessage()
    message.photo = [FailingMedia(b"broken")]

    with caplog.at_level(logging.WARNING):
        attachments, marker = await media_module.extract_attachments(message, 1_000_000)

    assert attachments == []
    assert marker == "[media unavailable: conversion failed]"
    assert "SECRET_TOKEN" not in caplog.text


@pytest.mark.parametrize("attribute,attributes", [
    ("animation", {"mime_type": "application/octet-stream"}),
    ("video", {}),
    ("video_note", {}),
    ("sticker", {"is_animated": True}),
    ("document", {"mime_type": "image/gif"}),
])
async def test_stored_moving_media_prefers_thumbnail(media_module, attribute, attributes):
    from naruto.tg.content import media_of

    thumbnail_bytes = image_bytes(fmt="PNG", size=(2000, 1000))
    thumbnail = FakeMedia(thumbnail_bytes, file_id="thumbnail-id")
    source = FakeMedia(b"unused", file_id="source-id", thumbnail=thumbnail, **attributes)
    message = FakeMessage()
    setattr(message, attribute, source)
    ref = media_of(message)
    bot = SimpleNamespace(get_file=AsyncMock(return_value=FakeTelegramFile(thumbnail_bytes)))

    attachment, marker = await media_module.extract_stored(
        bot, ref.kind, ref.file_id, ref.meta, 1_000_000)

    assert marker is None
    bot.get_file.assert_awaited_once_with("thumbnail-id")
    assert attachment["mime_type"] == "image/jpeg"
    assert (attachment["width"], attachment["height"]) == (1280, 640)


async def test_stored_thumbnail_does_not_bypass_original_size_limit(media_module):
    bot = SimpleNamespace(get_file=AsyncMock())
    attachment, marker = await media_module.extract_stored(
        bot, "video", "video-id", {"file_size": 101, "thumbnail_file_id": "thumb-id"}, 100)

    assert attachment is None and marker == "[media unavailable: too large]"
    bot.get_file.assert_not_awaited()


@pytest.mark.parametrize("fail", [False, True])
def test_video_conversion_removes_scratch_files(media_module, monkeypatch, fail):
    frame = image_bytes(fmt="PNG")
    scratch = []

    def convert(command, **kwargs):
        source = Path(command[command.index("-i") + 1])
        assert source.read_bytes() == b"private video"
        scratch.append(source.parent)
        output = Path(command[-1])
        output.write_bytes(frame)
        if fail:
            raise subprocess.CalledProcessError(1, command)

    monkeypatch.setattr(media_module.subprocess, "run", convert)
    if fail:
        with pytest.raises(subprocess.CalledProcessError):
            media_module._extract_video_frame(b"private video", "video/mp4", 10)
    else:
        assert media_module._extract_video_frame(b"private video", "video/mp4", 10) == frame
    assert scratch and not scratch[0].exists()


def test_tgs_conversion_removes_scratch_file(media_module, monkeypatch):
    scratch = []

    def load(source):
        path = Path(source)
        assert path.read_bytes() == b"private sticker"
        scratch.append(path.parent)
        return SimpleNamespace(lottie_animation_get_totalframe=lambda: 2,
                               render_pillow_frame=lambda **kwargs: PIL.new("RGB", (8, 4)))

    monkeypatch.setitem(sys.modules, "rlottie_python",
                        SimpleNamespace(LottieAnimation=SimpleNamespace(from_tgs=load)))
    frame = media_module._render_tgs_frame(b"private sticker")
    assert frame.startswith(b"\x89PNG")
    assert scratch and not scratch[0].exists()
