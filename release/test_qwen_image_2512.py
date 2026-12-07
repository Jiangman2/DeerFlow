"""Run one fixed text-to-image probe from a production Gateway Pod."""

import base64
import getpass
import inspect
import json
from pathlib import Path
import struct
import subprocess
import tempfile
import zlib


def gateway_probe():
    import json
    import sys
    import time
    import urllib.error
    import urllib.request

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            return None

    token = sys.stdin.buffer.read().decode("ascii")
    payload = {
        "model": "Qwen-Image-2512",
        "prompt": "白色桌面上放着一只蓝色陶瓷杯，背景纯白，无文字。",
        "size": "512x512",
        "num_inference_steps": 8,
        "output_format": "png",
        "response_format": "b64_json",
    }
    request = urllib.request.Request(
        "https://aiapi.cnooc.com.cn/Qwen-Image-2512_1728/v1-image-generations",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "Authorization": "Bearer " + token},
    )
    client = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    started = time.monotonic()
    try:
        with client.open(request, timeout=65) as response:
            print(f"HTTP {response.status}", file=sys.stderr, flush=True)
            data = response.read(8 * 1024 * 1024 + 1)
            if len(data) > 8 * 1024 * 1024:
                raise SystemExit("Response exceeds the 8 MiB probe limit.")
            encoded = json.loads(data)["data"][0]["b64_json"]
            if not isinstance(encoded, str) or not encoded:
                raise ValueError("empty image")
            sys.stdout.buffer.write(encoded.encode("ascii"))
        print(f"Gateway request: {time.monotonic() - started:.1f}s", file=sys.stderr)
    except urllib.error.HTTPError as exc:
        raise SystemExit(f"Qwen endpoint returned HTTP {exc.code}")
    except (KeyError, IndexError, ValueError, TypeError):
        raise SystemExit("Response does not contain a usable data[0].b64_json field.")
    except (OSError, urllib.error.URLError) as exc:
        raise SystemExit(f"Gateway connection failed: {exc}")


def decode_png(encoded):
    image = base64.b64decode(encoded, validate=True)
    if image[:8] != b"\x89PNG\r\n\x1a\n":
        raise ValueError("返回文件缺少 PNG 签名")
    offset = 8
    has_pixels = False
    while offset + 12 <= len(image):
        length, kind = struct.unpack_from(">I4s", image, offset)
        end = offset + 8 + length
        if end + 4 > len(image):
            break
        if zlib.crc32(image[offset + 4:end]) != struct.unpack_from(">I", image, end)[0]:
            raise ValueError("PNG 校验失败")
        if offset == 8 and (kind != b"IHDR" or length != 13
                            or struct.unpack_from(">II", image, offset + 8) != (512, 512)):
            raise ValueError("返回的 PNG 头或尺寸与请求不符")
        if kind == b"IDAT" and length:
            has_pixels = True
        offset = end + 4
        if kind == b"IEND" and length == 0 and has_pixels and offset == len(image):
            return image
    raise ValueError("PNG 数据不完整")


def main():
    token = getpass.getpass("请输入 Qwen 生图 Token（不含 Bearer）：").strip()
    if not token or not token.isascii() or any(c.isspace() for c in token):
        raise SystemExit("Token 应为不含空格的 ASCII 字符串")
    code = inspect.getsource(gateway_probe) + "\ngateway_probe()"
    command = ["kubectl", "-n", "deer-flow", "exec", "-i", "deployment/gateway",
               "-c", "gateway", "--", "/app/backend/.venv/bin/python", "-B", "-c", code]
    try:
        result = subprocess.run(command, input=token.encode("ascii"), stdout=subprocess.PIPE,
                                timeout=90, check=True)
        image = decode_png(result.stdout)
    except subprocess.CalledProcessError as exc:
        raise SystemExit(f"测试未完成，kubectl 退出码 {exc.returncode}")
    except subprocess.TimeoutExpired:
        raise SystemExit("90 秒内未取得测试结果")
    except (OSError, ValueError) as exc:
        raise SystemExit(str(exc))
    with tempfile.NamedTemporaryFile(dir=Path.home(), prefix="qwen-image-test-",
                                     suffix=".png", delete=False) as output:
        output.write(image)
    print(f"PNG 校验通过，512×512，{len(image)} 字节\n图片保存在 {output.name}")


if __name__ == "__main__":
    main()
