"""作者：wangkai49-d。按视口逐屏截图，使用 PNG 无损编码拼接。"""
import struct
import zlib

from common import Failure


def chunk(kind, data):
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))


def viewport_rows(raw):
    pos = 8
    blocks = []
    header = None
    while pos < len(raw):
        n, kind = struct.unpack_from(">I4s", raw, pos)
        data = raw[pos + 8:pos + 8 + n]
        if kind == b'IHDR':
            header = struct.unpack(">IIBBBBB", data)
        if kind == b'IDAT':
            blocks.append(data)
        pos += n + 12
    w, h, depth, color, comp, filt, interlace = header
    if (depth, comp, filt, interlace) != (8, 0, 0, 0) or color not in (2, 6):
        raise Failure('PNG_ENCODING_UNSUPPORTED')
    channels = 3 if color == 2 else 4
    stride = 1 + w * channels
    rows = bytearray(zlib.decompress(b''.join(blocks)))
    if len(rows) != h * stride:
        raise Failure('PNG_STREAM_INVALID')
    # 第一行独立于上方像素。去掉它的滤镜，才能接到另一张图后面。
    mode = rows[0]
    if mode in (1, 3, 4):
        for i in range(1 + channels, stride):
            left = rows[i - channels]
            rows[i] = (rows[i] + (left // 2 if mode == 3 else left)) & 255
    rows[0] = 0
    return header, stride, rows


def capture_page(page, path):
    height = page.evaluate('document.documentElement.scrollHeight')
    view = page.viewport_size['height']
    if not 0 < height <= 25000:
        raise Failure('PNG_DIMENSIONS_INVALID')
    offsets = sorted({*range(0, max(1, height - view), view), max(0, height - view)})
    encoder = zlib.compressobj()
    pieces = []
    first = None
    for pos, end in zip(offsets, offsets[1:] + [height]):
        actual = page.evaluate('(y) => {window.scrollTo(0,y); return window.scrollY}', pos)
        if actual != pos:
            raise Failure('PNG_SCROLL_POSITION_INVALID')
        page.evaluate('() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))')
        header, stride, rows = viewport_rows(page.screenshot(animations='disabled', timeout=20000))
        if header[0] != 780 or header[1] != view * 2 or first and header != first:
            raise Failure('PNG_DIMENSIONS_INVALID')
        first = header
        pieces.append(encoder.compress(rows[:(end - pos) * 2 * stride]))
    pieces.append(encoder.flush())
    ihdr = struct.pack(">IIBBBBB", first[0], height * 2, *first[2:])
    path.write_bytes(b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', ihdr) + chunk(b'IDAT', b''.join(pieces)) + chunk(b'IEND', b''))
