"""Generate Watch Face Format & Wear OS visual assets from captured Orb frames."""
from __future__ import annotations

import math
from pathlib import Path
from PIL import Image, ImageDraw, ImageFont

REPO_ROOT = Path(__file__).resolve().parents[2]
FRAMES_DIR = Path(__file__).resolve().parent / "frames"
WATCHFACE_RES = REPO_ROOT / "mobile" / "android" / "watchface" / "src" / "main" / "res"
WEAR_RES = REPO_ROOT / "mobile" / "android" / "wear" / "src" / "main" / "res"
FONT_DIR = REPO_ROOT / "mobile" / "node_modules" / "@expo-google-fonts" / "orbitron"


def ensure_dirs() -> None:
    for base in (WATCHFACE_RES, WEAR_RES):
        for sub in ("drawable", "drawable-nodpi", "font", "mipmap-hdpi", "mipmap-xhdpi", "mipmap-xxhdpi"):
            (base / sub).mkdir(parents=True, exist_ok=True)


def copy_fonts() -> None:
    reg = FONT_DIR / "400Regular" / "Orbitron_400Regular.ttf"
    med = FONT_DIR / "500Medium" / "Orbitron_500Medium.ttf"
    for base in (WATCHFACE_RES, WEAR_RES):
        (base / "font" / "orbitron_regular.ttf").write_bytes(reg.read_bytes())
        (base / "font" / "orbitron_medium.ttf").write_bytes(med.read_bytes())


def build_animated_webp() -> None:
    frame_paths = sorted(FRAMES_DIR.glob("frame_*.png"))
    if not frame_paths:
        raise FileNotFoundError(f"No frames in {FRAMES_DIR}. Run capture_orb_frames.mjs first.")

    frames = [Image.open(p).convert("RGB") for p in frame_paths]
    # 70ms per frame (~6.3s loop), keep <= 1.8 MB
    out_webp = WATCHFACE_RES / "drawable-nodpi" / "sakura_orb_animated.webp"
    for quality in (76, 68, 60, 52):
        frames[0].save(
            out_webp,
            format="WEBP",
            save_all=True,
            append_images=frames[1:],
            duration=70,
            loop=0,
            method=4,
            quality=quality,
        )
        size_mb = out_webp.stat().st_size / (1024 * 1024)
        if size_mb <= 1.75:
            print(f"Saved {out_webp} ({size_mb:.2f} MB, quality={quality})")
            break
    else:
        print(f"Saved {out_webp} ({out_webp.stat().st_size / (1024 * 1024):.2f} MB)")

    # Thumb & AoD
    thumb = frames[0].copy()
    thumb.save(WATCHFACE_RES / "drawable-nodpi" / "sakura_orb_thumb.png", optimize=True)

    aod_src = FRAMES_DIR / "aod.png"
    if aod_src.exists():
        aod = Image.open(aod_src).convert("RGB")
    else:
        aod = Image.eval(thumb, lambda v: int(v * 0.28))
    aod.save(WATCHFACE_RES / "drawable-nodpi" / "sakura_orb_aod.png", optimize=True)

    # Watchface preview.png (450x450 with sample Orbitron clock & stats)
    preview = thumb.copy().convert("RGBA")
    draw = ImageDraw.Draw(preview)
    try:
        f_clock = ImageFont.truetype(str(FONT_DIR / "500Medium" / "Orbitron_500Medium.ttf"), 56)
        f_stat = ImageFont.truetype(str(FONT_DIR / "400Regular" / "Orbitron_400Regular.ttf"), 13)
    except Exception:
        f_clock = ImageFont.load_default()
        f_stat = ImageFont.load_default()

    draw.text((225, 76), "17:30", font=f_clock, fill=(250, 239, 245, 255), anchor="mm")
    draw.text((225, 114), "TUE 01", font=f_stat, fill=(255, 158, 207, 230), anchor="mm")
    draw.text((225, 392), "SAKURA - ONLINE", font=f_stat, fill=(134, 243, 255, 230), anchor="mm")
    preview.convert("RGB").save(WATCHFACE_RES / "drawable-nodpi" / "preview.png", optimize=True)


def draw_sakura_icon(size: int, round_mask: bool = False) -> Image.Image:
    img = Image.new("RGBA", (size, size), (0, 0, 0, 255 if not round_mask else 0))
    draw = ImageDraw.Draw(img)
    cx = cy = size / 2.0
    if round_mask:
        draw.ellipse((0, 0, size - 1, size - 1), fill=(0, 0, 0, 255))

    # Outer cyan/pink halo ring
    r_ring = size * 0.36
    draw.ellipse(
        (cx - r_ring, cy - r_ring, cx + r_ring, cy + r_ring),
        outline=(255, 118, 184, 220),
        width=max(2, int(size * 0.035)),
    )
    r_inner = size * 0.27
    draw.ellipse(
        (cx - r_inner, cy - r_inner, cx + r_inner, cy + r_inner),
        outline=(114, 235, 255, 200),
        width=max(1, int(size * 0.022)),
    )

    # 5 stylized sakura petals around center
    for i in range(5):
        ang = math.radians(-90 + i * 72)
        px = cx + math.cos(ang) * size * 0.16
        py = cy + math.sin(ang) * size * 0.16
        pr = size * 0.105
        draw.ellipse((px - pr, py - pr, px + pr, py + pr), fill=(255, 152, 206, 235))

    # Glowing core dot
    cr = size * 0.085
    draw.ellipse((cx - cr, cy - cr, cx + cr, cy + cr), fill=(255, 240, 248, 255))
    return img


def generate_icons() -> None:
    sizes = {"mipmap-hdpi": 72, "mipmap-xhdpi": 96, "mipmap-xxhdpi": 144}
    for base in (WATCHFACE_RES, WEAR_RES):
        for folder, px in sizes.items():
            draw_sakura_icon(px, round_mask=False).save(base / folder / "ic_launcher.png")
            draw_sakura_icon(px, round_mask=True).save(base / folder / "ic_launcher_round.png")


def generate_mini_icons() -> None:
    """Create crisp 24x24 mini-icons for watchface & wear stats."""
    s = 24
    pink = (255, 152, 206, 255)
    cyan = (122, 240, 255, 255)
    mint = (128, 255, 196, 255)

    def save_icon(name: str, fn) -> None:
        im = Image.new("RGBA", (s, s), (0, 0, 0, 0))
        d = ImageDraw.Draw(im)
        fn(d)
        im.save(WATCHFACE_RES / "drawable-nodpi" / f"{name}.png")
        im.save(WEAR_RES / "drawable-nodpi" / f"{name}.png")

    # Battery
    def draw_bat(d: ImageDraw.ImageDraw) -> None:
        d.rectangle((4, 6, 18, 17), outline=pink, width=2)
        d.rectangle((19, 9, 21, 14), fill=pink)
        d.rectangle((7, 9, 15, 14), fill=pink)

    # Heart
    def draw_hr(d: ImageDraw.ImageDraw) -> None:
        d.ellipse((4, 5, 12, 13), fill=pink)
        d.ellipse((12, 5, 20, 13), fill=pink)
        d.polygon([(4, 10), (20, 10), (12, 20)], fill=pink)

    # Steps
    def draw_step(d: ImageDraw.ImageDraw) -> None:
        d.ellipse((6, 4, 11, 11), fill=cyan)
        d.ellipse((13, 11, 18, 18), fill=cyan)
        d.ellipse((7, 13, 10, 17), fill=cyan)
        d.ellipse((14, 5, 17, 9), fill=cyan)

    # PC
    def draw_pc(d: ImageDraw.ImageDraw) -> None:
        d.rectangle((3, 5, 20, 15), outline=cyan, width=2)
        d.line((11, 16, 11, 19), fill=cyan, width=2)
        d.line((7, 19, 16, 19), fill=cyan, width=2)

    # Phone A34
    def draw_a34(d: ImageDraw.ImageDraw) -> None:
        d.rectangle((7, 3, 17, 20), outline=mint, width=2)
        d.ellipse((11, 16, 13, 18), fill=mint)

    # VPS
    def draw_vps(d: ImageDraw.ImageDraw) -> None:
        d.rectangle((4, 5, 20, 10), outline=pink, width=2)
        d.rectangle((4, 13, 20, 18), outline=cyan, width=2)

    save_icon("ic_stat_bat", draw_bat)
    save_icon("ic_stat_hr", draw_hr)
    save_icon("ic_stat_step", draw_step)
    save_icon("ic_stat_pc", draw_pc)
    save_icon("ic_stat_a34", draw_a34)
    save_icon("ic_stat_vps", draw_vps)


def main() -> None:
    ensure_dirs()
    copy_fonts()
    build_animated_webp()
    generate_icons()
    generate_mini_icons()
    print("All watchface & wear assets generated successfully.")


if __name__ == "__main__":
    main()
