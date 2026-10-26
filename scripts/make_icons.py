"""Generate the PWA icons from assets/sword-logo.png (run: uv run --with pillow python scripts/make_icons.py).

The emblem is cut above the S.W.O.R.D. lettering: the first bright row after the dark band below the pommel.
The outputs are committed; rerun only when the logo changes.
"""

from pathlib import Path

from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
LOGO = ROOT / "assets/sword-logo.png"
WORDMARK = ROOT / "assets/sword-wordmark.png"
OUT = ROOT / "src/sword/web/static/icons"
GROUND = (0x0B, 0x0E, 0x13, 255)
BRIGHT = 16  # alpha-weighted luminance that counts as lettering (the band is 0)
MIN_BAND = 20
EXPECTED_CUT = range(760, 776)  # y = 772 on the current file


def _row_brightness(img: Image.Image, y: int) -> int:
    best = 0
    for x in range(img.width):
        r, g, b, a = img.getpixel((x, y))
        best = max(best, (r * 299 + g * 587 + b * 114) // 1000 * a // 255)
    return best


def find_cut(img: Image.Image) -> int:
    """First bright row after a dark band (>= MIN_BAND rows; the pommel has thinner gaps) in the lower half."""
    dark = 0
    for y in range(img.height // 2, img.height):
        if _row_brightness(img, y) < BRIGHT:
            dark += 1
        elif dark >= MIN_BAND:
            return y
        else:
            dark = 0
    raise SystemExit("no lettering found below the emblem")


def square(emblem: Image.Image, size: int, padding: float) -> Image.Image:
    inner = round(size * (1 - 2 * padding))
    e = emblem.copy()
    e.thumbnail((inner, inner), Image.LANCZOS)
    canvas = Image.new("RGBA", (size, size), GROUND)
    canvas.alpha_composite(e, ((size - e.width) // 2, (size - e.height) // 2))
    return canvas


def main() -> None:
    logo = Image.open(LOGO).convert("RGBA")
    cut = find_cut(logo)
    if cut not in EXPECTED_CUT:
        raise SystemExit(f"cut row {cut} is outside {EXPECTED_CUT.start}-{EXPECTED_CUT.stop - 1}: check the logo")
    emblem = logo.crop((0, 0, logo.width, cut))
    emblem = emblem.crop(emblem.getbbox())
    OUT.mkdir(parents=True, exist_ok=True)
    big = 1024
    plain, maskable = square(emblem, big, 0.12), square(emblem, big, 0.20)
    for name, src, size in [
        ("icon-192.png", plain, 192),
        ("icon-512.png", plain, 512),
        ("icon-512-maskable.png", maskable, 512),
        ("apple-touch-icon.png", plain, 180),
        ("favicon-32.png", plain, 32),
        ("logo-emblem.png", plain, 96),
    ]:
        src.resize((size, size), Image.LANCZOS).convert("RGB").save(OUT / name, optimize=True)
    wm = Image.open(WORDMARK).convert("RGBA")
    wm.resize((round(wm.width * 32 / wm.height), 32), Image.LANCZOS).save(OUT / "wordmark.png", optimize=True)
    print(f"cut at y={cut}; wrote icons to {OUT}")


if __name__ == "__main__":
    main()
