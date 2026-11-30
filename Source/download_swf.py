"""Keep a local copy of the SWF files listed in the catalog."""

import http.client
import re
import sys
import tempfile
import time
import urllib.error
import urllib.request
import zlib
from collections import Counter
from pathlib import Path

MAX_FILE = 32 * 1024 * 1024
MAX_BODY = 64 * 1024 * 1024
DEVICE = re.compile(r"CON|PRN|AUX|NUL|COM[0-9]|LPT[0-9]", re.I)
SWF_TYPES = {"application/x-shockwave-flash", "application/octet-stream"}


def validate(data):
    length = int.from_bytes(data[4:8], "little")
    if not (8 < len(data) <= MAX_FILE and 8 < length <= MAX_BODY):
        raise ValueError("SWF 长度异常")
    if data[:3] == b"FWS" and length == len(data):
        return
    if data[:3] == b"CWS":
        stream = zlib.decompressobj()
        body = stream.decompress(data[8:], length - 7)
        if stream.eof and not stream.unused_data and len(body) == length - 8:
            return
    raise ValueError("SWF 格式不受支持或文件不完整")


def asset_path(root, module):
    parts = module.split("/")
    if any(not re.fullmatch(r"[A-Za-z0-9_.-]+", part) or part.endswith(".")
           or DEVICE.fullmatch(part.split(".")[0]) for part in parts):
        raise ValueError(f"无效模块路径：{module!r}")
    path = root.joinpath(*parts[:-1], parts[-1] + ".swf")
    if not path.resolve().is_relative_to(root.resolve()):
        raise ValueError(f"模块路径不在资源目录内：{module}")
    return path


def is_valid(path):
    try:
        with path.open("rb") as file:
            validate(file.read(MAX_FILE + 1))
    except (OSError, ValueError, zlib.error):
        return False
    return True


def fetch(opener, url, path):
    request = urllib.request.Request(url, headers={
        "User-Agent": "Seer_SWF_Probe/1.0 (public SWF download)",
        "Accept-Encoding": "identity",
    })
    with opener.open(request, timeout=15) as response:
        if response.status != 200 or response.headers.get_content_type() not in SWF_TYPES:
            raise ValueError(f"响应不是 SWF：HTTP {response.status} / {response.headers.get_content_type()}")
        length = response.headers.get("Content-Length")
        if length is not None and (not re.fullmatch(r"[0-9]{1,8}", length)
                                   or not 8 < int(length) <= MAX_FILE):
            raise ValueError("响应的 Content-Length 异常")
        data = response.read(MAX_FILE + 1)
        if length is not None and len(data) != int(length):
            raise ValueError("接收字节数与 Content-Length 不一致")
    validate(data)
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".seer-", suffix=".part",
                                         delete=False) as file:
            partial = Path(file.name)
            file.write(data)
        partial.replace(path)
    finally:
        if partial is not None:
            partial.unlink(missing_ok=True)


def download(items, root, opener):
    root.mkdir(parents=True, exist_ok=True)
    counts = Counter()
    first_requests = []
    last_request = None
    failures_in_a_row = 0
    for index, item in enumerate(items, 1):
        module = item["module"]
        status = None
        requested = False
        try:
            path = asset_path(root, module)
            if is_valid(path):
                counts["cached"] += 1
            else:
                if last_request is not None:
                    time.sleep(max(0, 0.25 - (time.monotonic() - last_request)))
                last_request = time.monotonic()
                requested = True
                fetch(opener, item["url"], path)
                counts["downloaded"] += 1
                status = 200
        except urllib.error.HTTPError as error:
            status = error.code
            error.close()
            counts["failed"] += 1
            print(f"{module}：HTTP {status}", file=sys.stderr)
        except (OSError, ValueError, http.client.HTTPException, zlib.error) as error:
            counts["failed"] += 1
            print(f"{module}：{error}", file=sys.stderr)
        if requested:
            if len(first_requests) < 50:
                first_requests.append(status)
            failures_in_a_row = failures_in_a_row + 1 if status is None else 0
        reason = None
        if status in (403, 429, 503):
            reason = f"收到 HTTP {status}"
        elif len(first_requests) == 50 and all(code == 404 for code in first_requests):
            reason = "首批 50 个下载请求均为 404"
        elif failures_in_a_row >= 5:
            reason = "连续 5 次未能取得有效 SWF"
        if reason:
            print(f"{reason}，已停止下载。", file=sys.stderr)
            break
        if index % 200 == 0 and last_request is not None:
            print(f"已处理 {index:,}/{len(items):,} 条", flush=True)
    pending = len(items) - sum(counts.values())
    print(f"新下载 {counts['downloaded']:,}，已有 {counts['cached']:,}，失败 {counts['failed']:,}，"
          f"未处理 {pending:,}。目录：{root}")
    return 1 if counts["failed"] or pending else 0