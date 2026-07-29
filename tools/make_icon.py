"""Genere une icone .ico multi-tailles sans dependance externe (entrees BMP 32bpp)."""
import struct

BG = (0x1F, 0x8B, 0x4C)   # vert
FG = (0xFF, 0xFF, 0xFF)   # blanc
SS = 4                    # supersampling


def coverage(x, y):
    """Retourne (dans_fond, dans_glyphe) pour un point en coordonnees unitaires."""
    r = 0.22
    # point le plus proche du rectangle interieur : hors du disque de rayon r => hors du fond
    cx = r if x < r else (1 - r if x > 1 - r else x)
    cy = r if y < r else (1 - r if y > 1 - r else y)
    if (x - cx) ** 2 + (y - cy) ** 2 > r * r:
        return False, False

    # tige de la fleche
    if 0.44 <= x <= 0.56 and 0.28 <= y <= 0.62:
        return True, True
    # pointe de la fleche
    if 0.18 <= y <= 0.36:
        half = 0.18 * (y - 0.18) / 0.18
        if abs(x - 0.5) <= half:
            return True, True
    # socle
    if 0.26 <= x <= 0.74 and 0.68 <= y <= 0.76:
        return True, True
    return True, False


def render(size):
    """Rend l'icone en BGRA, ligne du bas en premier (convention BMP)."""
    rows = []
    for py in range(size):
        row = bytearray()
        for px in range(size):
            bg_hits = glyph_hits = 0
            for sy in range(SS):
                for sx in range(SS):
                    x = (px + (sx + 0.5) / SS) / size
                    y = (py + (sy + 0.5) / SS) / size
                    in_bg, in_glyph = coverage(x, y)
                    bg_hits += in_bg
                    glyph_hits += in_glyph
            total = SS * SS
            alpha = round(255 * bg_hits / total)
            t = glyph_hits / bg_hits if bg_hits else 0.0
            b = round(BG[2] + (FG[2] - BG[2]) * t)
            g = round(BG[1] + (FG[1] - BG[1]) * t)
            r = round(BG[0] + (FG[0] - BG[0]) * t)
            row += bytes((b, g, r, alpha))
        rows.append(bytes(row))
    return b"".join(reversed(rows))


def bmp_entry(size):
    pixels = render(size)
    header = struct.pack("<IiiHHIIiiII", 40, size, size * 2, 1, 32, 0, len(pixels), 0, 0, 0, 0)
    mask_row = ((size + 31) // 32) * 4
    return header + pixels + b"\x00" * (mask_row * size)


def build(path, sizes=(16, 32, 48, 64, 128, 256)):
    images = [bmp_entry(s) for s in sizes]
    out = struct.pack("<HHH", 0, 1, len(images))
    offset = 6 + 16 * len(images)
    for size, data in zip(sizes, images):
        dim = 0 if size == 256 else size
        out += struct.pack("<BBBBHHII", dim, dim, 0, 0, 1, 32, len(data), offset)
        offset += len(data)
    with open(path, "wb") as fh:
        fh.write(out + b"".join(images))
    print(f"icone ecrite : {path} ({offset} octets, tailles {sizes})")


if __name__ == "__main__":
    import sys
    build(sys.argv[1])
