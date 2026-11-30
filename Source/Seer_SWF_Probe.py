"""Export the known Seer SWF catalog and optionally refresh HTTP metadata."""

import argparse
import csv
import json
import re
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

from download_swf import download

SOURCE = Path(__file__).resolve().parent
OUTPUT = SOURCE.parent / "Output"
NAME = "赛尔号SWF资源总表"
ASSET_DIR = "赛尔号SWF资源"
BASE_URL = "https://seer.61.com/module/com/robot/module/app/"
LOCAL_TZ = timezone(timedelta(hours=8))
SWF_TYPE = "application/x-shockwave-flash"
MODULE = re.compile(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*\Z")
SHEET = "xl/worksheets/sheet1.xml"
NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
NS_XML = "http://www.w3.org/XML/1998/namespace"
ET.register_namespace("", NS)
FIELDS = (
    "module", "name_zh", "pdf_bytes", "online_bytes", "http_status", "result",
    "confirmed_at", "last_modified", "etag", "url", "note",
)


def now():
    return datetime.now(LOCAL_TZ).isoformat(timespec="seconds")


def read_catalog():
    data = json.loads((SOURCE / "catalog_metadata.json").read_text(encoding="utf-8"))
    with (SOURCE / "catalog.csv").open(encoding="utf-8-sig", newline="") as file:
        rows = list(csv.DictReader(file))
    items = []
    seen = set()
    for row in rows:
        name = row["module"]
        if (not MODULE.fullmatch(name) or {".", ".."} & set(name.split("/")) or name in seen):
            raise ValueError(f"模块名无效或重复：{name!r}")
        seen.add(name)
        pdf_bytes, online_bytes = int(row["pdf_bytes"]), int(row["online_bytes"])
        if pdf_bytes < 1 or online_bytes < 1:
            raise ValueError(f"文件大小无效：{name}")
        items.append(dict(
            module=name, name_zh=row["name_zh"], pdf_bytes=pdf_bytes,
            online_bytes=online_bytes, http_status=int(row["http_status"]),
            result="大小一致" if pdf_bytes == online_bytes else "大小变化",
            confirmed_at=data["observed_at"], last_modified=row["last_modified"],
            etag=row["etag"], url=BASE_URL + urllib.parse.quote(name, safe="/") + ".swf",
            note="",
        ))
    if not items or len(items) != data["total"]:
        raise ValueError("模块条目数与来源记录不一致。")
    return data, sorted(items, key=lambda item: (item["module"].casefold(), item["module"]))


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, file, code, message, headers, url):
        return None


def check_one(opener, item):
    request = urllib.request.Request(item["url"], method="HEAD", headers={
        "User-Agent": "Seer_SWF_Probe/1.0 (public SWF availability check)",
    })
    item["confirmed_at"] = now()
    try:
        with opener.open(request, timeout=8) as response:
            item["http_status"] = response.status
            if response.status != 200:
                item["result"] = "HTTP 异常"
                return
            if response.headers.get_content_type() != SWF_TYPE:
                item["result"] = "响应类型异常"
                item["note"] = response.headers.get("Content-Type", "无 Content-Type")
                return
            item["last_modified"] = response.headers.get("Last-Modified", "")
            item["etag"] = response.headers.get("ETag", "")
            size = response.headers.get("Content-Length", "")
            if not re.fullmatch(r"[0-9]{1,15}", size):
                item["result"] = "没有可核对的大小"
                return
            item["online_bytes"] = int(size)
            item["result"] = "大小一致" if item["online_bytes"] == item["pdf_bytes"] else "大小变化"
    except urllib.error.HTTPError as error:
        item["http_status"] = error.code
        item["result"] = "未找到" if error.code == 404 else "HTTP 异常"
        error.close()
    except (OSError, ValueError) as error:
        item["result"] = "连接失败"
        item["note"] = str(error)


def probe(items, limit):
    for item in items:
        item.update(online_bytes=None, http_status=None, result="未探测",
                    confirmed_at=None, last_modified="", etag="", note="")
    count = min(limit, len(items)) if limit is not None else len(items)
    if count == 1:
        selection = [items[0]]
    else:
        selection = [items[i * (len(items) - 1) // (count - 1)] for i in range(count)]
    opener = urllib.request.build_opener(NoRedirect)
    first_statuses = []
    stop_reason = None
    for i, item in enumerate(selection, start=1):
        check_one(opener, item)
        status = item["http_status"]
        if i <= 50:
            first_statuses.append(status)
        if status in (403, 429, 503):
            stop_reason = f"收到 HTTP {status}，已停止继续请求。"
        elif i == 50 and all(status == 404 for status in first_statuses):
            stop_reason = "首批 50 条均为 404，已停止，请核对 URL 来源。"
        if i % 50 == 0 or i == count or stop_reason:
            print(f"已探测 {i:,}/{count:,} 条", flush=True)
        if stop_reason:
            print(stop_reason, flush=True)
            break
        if i < count:
            time.sleep(0.25)
    return count, stop_reason


def tag(name):
    return f"{{{NS}}}{name}"


def write_cell(row, address, value, style=None):
    cell = ET.SubElement(row, tag("c"), {"r": address})
    if style is not None:
        cell.set("s", style)
    if type(value) is int:
        ET.SubElement(cell, tag("v")).text = str(value)
    else:
        cell.set("t", "inlineStr")
        value = str(value)
        value = re.sub(r"[\x00-\x08\x0B\x0C\x0E-\x1F]", " ", value)
        text_element = ET.SubElement(ET.SubElement(cell, tag("is")), tag("t"))
        if value != value.strip():
            text_element.set(f"{{{NS_XML}}}space", "preserve")
        text_element.text = value


def write_xlsx(path, report):
    # The bundled template supplies the workbook, column widths, styles and header.
    with ZipFile(SOURCE / "excel_template.xlsx") as template:
        worksheet = ET.fromstring(template.read(SHEET))
        sheet_data = worksheet.find(tag("sheetData"))
        rows = {int(row.get("r")): row for row in sheet_data}
        prototype = rows[5]
        styles = {cell.get("r")[:-1]: cell.get("s") for cell in prototype}
        sheet_data.remove(prototype)
        context_row = rows[3]
        mode = "在线探测" if report["mode"] == "probe" else "离线快照"
        as_of = report["generated_at"] if report["mode"] == "probe" else report["snapshot_at"]
        total = report["summary"]["total"]
        checked = report["summary"]["checked"]
        for old in list(context_row):
            if old.get("r") == "A3":
                context_row.remove(old)
                write_cell(context_row, "A3", f"{mode}  |  {as_of}  |  已记录 {checked:,} / {total:,} 条", old.get("s"))
                break
        for index, item in enumerate(report["modules"], start=5):
            attrs = dict(prototype.attrib, r=str(index))
            row = ET.SubElement(sheet_data, tag("row"), attrs)
            for col, field in zip("ABCDEFGHIJK", FIELDS):
                value = item[field]
                if value is not None and value != "":
                    write_cell(row, f"{col}{index}", value, styles.get(col))
        end = 4 + total
        dimension = worksheet.find(tag("dimension"))
        if dimension is not None:
            dimension.set("ref", f"A1:K{end}")
        old_filter = worksheet.find(tag("autoFilter"))
        if old_filter is not None:
            worksheet.remove(old_filter)
        worksheet.insert(list(worksheet).index(sheet_data) + 1,
                         ET.Element(tag("autoFilter"), {"ref": f"A4:K{end}"}))
        with ZipFile(path, "w", ZIP_DEFLATED) as target:
            for name in template.namelist():
                content = ET.tostring(worksheet, encoding="utf-8", xml_declaration=True) if name == SHEET else template.read(name)
                target.writestr(name, content)


def export(report):
    OUTPUT.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".seer-", dir=OUTPUT) as temp:
        temp_path = Path(temp)
        workbook, document = (temp_path / (NAME + ext) for ext in (".xlsx", ".json"))
        write_xlsx(workbook, report)
        document.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        workbook.replace(OUTPUT / workbook.name)
        document.replace(OUTPUT / document.name)


def main():
    parser = argparse.ArgumentParser(description="默认导出 Seer F端 SWF 清单并下载缺少的资源。")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--snapshot", action="store_true", help="只离线导出已有快照，不下载资源")
    modes.add_argument("--probe", action="store_true", help="在线复测已知模块")
    parser.add_argument("--limit", type=int, help="在线复测的均匀抽样条数")
    args = parser.parse_args()
    if args.limit is not None and (not args.probe or args.limit < 1):
        parser.error("--limit 仅用于 --probe，且必须大于 0")
    try:
        source, items = read_catalog()
        planned, stop_reason = probe(items, args.limit) if args.probe else (0, None)
        counts = Counter(item["result"] for item in items)
        report = dict(
            schema_version=1, mode="probe" if args.probe else "snapshot",
            generated_at=now(), snapshot_at=source["observed_at"], base_url=BASE_URL,
            summary=dict(total=len(items), planned_requests=planned,
                         checked=len(items) - counts["未探测"], results=dict(sorted(counts.items())),
                         stop_reason=stop_reason),
            modules=items,
        )
        export(report)
    except (OSError, ValueError, KeyError, RuntimeError, ET.ParseError) as error:
        print(f"导出失败：{error}", file=sys.stderr)
        return 1
    print(f"已导出 {len(items):,} 条：{OUTPUT}", flush=True)
    if args.snapshot or args.probe:
        return 0
    try:
        return download(items, OUTPUT / ASSET_DIR, urllib.request.build_opener(NoRedirect))
    except OSError as error:
        print(f"下载失败：{error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
