#!/usr/bin/env python3
"""Generate multi-resolution Windows .ico asset for ZTE WAN Control."""

from pathlib import Path
from PIL import Image, ImageDraw


def draw_badge(size: int, accent: tuple[int, int, int, int] = (34, 197, 94, 255)) -> Image.Image:
    """Render a crisp anti-aliased network/IP-refresh badge at `size`x`size`."""
    scale = 4
    s = size * scale
    img = Image.new("RGBA", (s, s), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    margin = int(s * 0.06)
    radius = int(s * 0.24)
    # Dark slate rounded square background
    draw.rounded_rectangle(
        [margin, margin, s - margin, s - margin],
        radius=radius,
        fill=(18, 24, 38, 255),
        outline=(56, 72, 102, 255),
        width=max(2, int(s * 0.035)),
    )

    # Outer accent ring (open arc look via two arcs)
    pad = int(s * 0.22)
    stroke = max(3, int(s * 0.09))
    draw.arc([pad, pad, s - pad, s - pad], start=35, end=205, fill=accent, width=stroke)
    draw.arc([pad, pad, s - pad, s - pad], start=215, end=25, fill=(56, 189, 248, 255), width=stroke)

    # Center status dot
    dot_r = int(s * 0.14)
    cx = cy = s // 2
    draw.ellipse([cx - dot_r, cy - dot_r, cx + dot_r, cy + dot_r], fill=accent)

    return img.resize((size, size), Image.Resampling.LANCZOS)


def main() -> None:
    out_dir = Path(__file__).resolve().parent / "assets"
    out_dir.mkdir(parents=True, exist_ok=True)
    ico_path = out_dir / "zte_wan.ico"

    sizes = [16, 24, 32, 48, 64, 128, 256]
    base = draw_badge(256)
    base.save(ico_path, format="ICO", sizes=[(sz, sz) for sz in sizes])
    print(f"[+] Generated {ico_path}")


if __name__ == "__main__":
    main()
