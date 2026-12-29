from io import BytesIO

import pytest
from PIL import Image, ImageDraw

from app.services.zalo_image_filter import is_internal_system_screenshot


def system_screenshot(*, header=True):
    image = Image.new('RGB', (800, 1000), 'white')
    draw = ImageDraw.Draw(image)
    if header:
        draw.rectangle((0, 0, 799, 58), fill=(12, 113, 206))
        draw.text((35, 18), 'NHATRO VN', fill='white')
    else:
        draw.ellipse((20, 65, 75, 120), fill=(10, 116, 218))
    for i, label in enumerate([
        'Phong duoc ban', 'Gia cho thue 4,500,000', 'Dien 3,500/kWh',
        'Nuoc 100,000/ng', 'Coc giu cho 500,000', 'An/hien noi that',
        'Cap nhat th.tin phong', 'Xuat Excel', 'Wifi 100,000',
    ]):
        y = 150 + i * 65
        draw.text((45, y), label, fill=(35, 35, 35))
        draw.line((30, y + 28, 765, y + 28), fill=(215, 215, 215))
    draw.rectangle((570, 850, 755, 887), fill=(6, 118, 220))
    draw.text((590, 861), 'Xuat Excel', fill='white')
    return image


def room_photo():
    image = Image.new('RGB', (800, 1000))
    pixels = image.load()
    assert pixels is not None
    for y in range(1000):
        for x in range(800):
            shade = 230 + (x * 17 // 800 + y * 8 // 1000) % 24
            pixels[x, y] = (shade, shade - 2, shade - 5)
    draw = ImageDraw.Draw(image)
    draw.rectangle((15, 120, 180, 850), fill=(27, 126, 210))
    draw.polygon([(180, 850), (799, 730), (799, 999), (0, 999)], fill=(168, 137, 102))
    draw.rectangle((320, 610, 720, 820), fill=(235, 233, 228))
    draw.line((320, 820, 300, 915), fill=(65, 50, 40), width=12)
    return image


@pytest.mark.parametrize('header', [True, False])
@pytest.mark.parametrize('jpeg', [False, True])
def test_internal_system_screenshot_is_rejected_even_without_header(header, jpeg):
    image = system_screenshot(header=header)
    if jpeg:
        encoded = BytesIO()
        image.save(encoded, format='JPEG', quality=75)
        encoded.seek(0)
        image = Image.open(encoded)
    assert is_internal_system_screenshot(image) is True


def test_bright_room_with_blue_curtain_is_kept():
    assert is_internal_system_screenshot(room_photo()) is False


def test_white_wall_and_blue_banner_without_ui_text_is_kept():
    image = Image.new('RGB', (800, 1000), 'white')
    ImageDraw.Draw(image).rectangle((0, 0, 799, 80), fill=(10, 110, 205))
    assert is_internal_system_screenshot(image) is False


def test_dark_furniture_lines_on_white_wall_with_blue_curtain_is_kept():
    image = Image.new('RGB', (800, 1000), 'white')
    draw = ImageDraw.Draw(image)
    draw.rectangle((0, 60, 90, 900), fill=(12, 110, 210))
    for y in range(250, 800, 45):
        draw.line((150, y, 780, y), fill=(45, 40, 40), width=5)
    assert is_internal_system_screenshot(image) is False


def test_small_avatar_and_plain_white_image_are_kept():
    assert is_internal_system_screenshot(system_screenshot().resize((80, 100))) is False
    assert is_internal_system_screenshot(Image.new('RGB', (800, 1000), 'white')) is False


def test_narrow_portrait_system_thumbnail_is_rejected():
    image = Image.new('RGB', (130, 281), 'white')
    draw = ImageDraw.Draw(image)
    draw.rectangle((0, 0, 129, 16), fill=(12, 113, 206))
    for y in range(30, 250, 18):
        draw.text((5, y), 'Gia cho thue 4,500', fill=(35, 35, 35))
    assert is_internal_system_screenshot(image) is True


def test_filter_preserves_original_pixels_and_accepts_rgba():
    image = system_screenshot().convert('RGBA')
    before = image.tobytes()
    assert is_internal_system_screenshot(image) is True
    assert image.tobytes() == before
