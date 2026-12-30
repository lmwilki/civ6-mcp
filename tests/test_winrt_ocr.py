"""Windows OCR on a drawn image: no game, no screen capture.

The launcher hands WinRT the raw pixels instead of a PNG. These check that
both ways read the same text at the same places, and that a failure in the
Windows-only helpers reaches callers in the form they already handle.
"""

import sys

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows only")

LABELS = [
    ("Single Player", 28),
    ("Load Game", 28),
    ("CONTINUE GAME", 40),
    ("Autosaves", 22),
    ("Additional Content", 28),
]


def _menu_image(width: int, height: int):
    """Light menu labels on a dark background, sized for the resolution."""
    from PIL import Image, ImageDraw, ImageFont

    scale = height / 1080
    img = Image.new("RGB", (width, height), (18, 24, 38))
    draw = ImageDraw.Draw(img)
    y = int(120 * scale)
    for i, (text, size) in enumerate(LABELS):
        try:
            font = ImageFont.truetype("arial.ttf", int(size * scale))
        except OSError:
            pytest.skip("Arial is not installed")
        draw.text((int((200 + 170 * i) * scale), y), text, font=font, fill="#ebe1be")
        y += int(110 * scale)
    return img


@pytest.fixture
def launcher():
    pytest.importorskip("PIL")
    ocr = pytest.importorskip("winrt.windows.media.ocr")
    pytest.importorskip("winrt.windows.graphics.imaging")
    pytest.importorskip("winrt.windows.storage.streams")
    if ocr.OcrEngine.try_create_from_user_profile_languages() is None:
        pytest.skip("no Windows OCR language installed")
    from civ_mcp import game_launcher

    return game_launcher


@pytest.mark.parametrize("size", [(3840, 2160), (1920, 1080)])
def test_raw_pixels_read_the_same_as_png(launcher, monkeypatch, size):
    img = _menu_image(*size)
    raw_calls = []
    real_raw = launcher._winrt_bitmap_raw

    def spy(image):
        raw_calls.append(image.size)
        return real_raw(image)

    png_calls = []
    real_png = launcher._winrt_bitmap_png

    def png_spy(image):
        png_calls.append(image.size)
        return real_png(image)

    monkeypatch.setattr(launcher, "_winrt_bitmap_raw", spy)
    monkeypatch.setattr(launcher, "_winrt_bitmap_png", png_spy)
    # An origin and an extent unlike the image's, to cover the mapping too
    raw = launcher._ocr_winrt(img, 100, 50, size[0] // 2, size[1] // 2)
    assert raw_calls == [size]
    # The raw pass must not have fallen back, or both results would be PNG's.
    assert png_calls == []

    def no_raw(_image):
        raise OSError("raw path unavailable")

    monkeypatch.setattr(launcher, "_winrt_bitmap_raw", no_raw)
    png = launcher._ocr_winrt(img, 100, 50, size[0] // 2, size[1] // 2)
    assert png_calls == [size]

    assert [r[0] for r in raw] == [label for label, _ in LABELS]
    assert [r[0] for r in png] == [r[0] for r in raw]
    for (_, *raw_box), (_, *png_box) in zip(raw, png):
        assert all(abs(a - b) <= 2 for a, b in zip(raw_box, png_box))


def test_ocr_failure_gives_no_results(launcher, monkeypatch):
    def broken(_image):
        raise OSError("WinRT said no")

    monkeypatch.setattr(launcher, "_winrt_bitmap_raw", broken)
    monkeypatch.setattr(launcher, "_winrt_bitmap_png", broken)
    assert launcher._ocr_winrt(_menu_image(640, 360), 0, 0, 640, 360) == []


def test_capture_of_a_missing_window_raises_runtime_error():
    pytest.importorskip("win32gui")
    pytest.importorskip("PIL")
    from civ_mcp import game_launcher

    # HWND 0 is never a window: GetClientRect raises pywintypes.error
    with pytest.raises(RuntimeError):
        game_launcher._capture_window_win32(0)
