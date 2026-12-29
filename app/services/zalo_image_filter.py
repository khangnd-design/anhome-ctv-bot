from PIL import Image


def is_internal_system_screenshot(image: Image.Image) -> bool:
    """Recognize white-and-blue management UI without uploading pixels to an API.

    This is a visual heuristic, not OCR. Requiring all three cues (flat white
    canvas, a blue UI region, and repeated small dark text) preserves bright
    room photographs that have white walls and blue furniture.
    """
    if min(image.size) < 96 or max(image.size) < 160:
        return False
    sample = image.convert('RGB')
    sample.thumbnail((800, 1000))
    width, height = sample.size
    count = width * height
    pixels = sample.tobytes()
    white = bytearray(count)
    dark = bytearray(count)
    blue_rows = [0] * height
    flat_white_count = near_white_count = 0
    for i, (red, green, blue) in enumerate(zip(pixels[::3], pixels[1::3], pixels[2::3])):
        low, high = min(red, green, blue), max(red, green, blue)
        if low >= 240 and high - low <= 16:
            white[i] = 1
            near_white_count += 1
            if low >= 248 and high - low <= 5:
                flat_white_count += 1
        elif high < 145 and high - low < 40:
            dark[i] = 1
        if blue >= 110 and blue - red >= 55 and green - red >= 25 and blue >= green - 15:
            blue_rows[i // width] += 1
    if near_white_count / count < 0.55 or flat_white_count / count < 0.45:
        return False
    if sum(n >= width * 0.025 for n in blue_rows) < max(5, height * 0.01):
        return False

    # Small glyph strokes recur in several horizontal bands. Long dark edges
    # from furniture, window frames, and table rules do not count as glyphs.
    text_bands: set[int] = set()
    text_runs = 0
    for y in range(height):
        start, end = y * width, (y + 1) * width
        cursor = start
        row_runs = 0
        while cursor < end:
            left = dark.find(1, cursor, end)
            if left < 0:
                break
            right = dark.find(0, left, end)
            if right < 0:
                right = end
            if (
                1 <= right - left <= 12
                and any(white[max(start, left - 3):left])
                and any(white[right:min(end, right + 3)])
            ):
                row_runs += 1
            cursor = right + 1
        if row_runs >= 4:
            text_runs += row_runs
            text_bands.add(y // 24)
    return text_runs >= 80 and len(text_bands) >= 3
