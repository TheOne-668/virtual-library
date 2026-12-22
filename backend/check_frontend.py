#!/usr/bin/env python3
"""前端 index.html 完整性门禁（v2.5.30，哥哥 2026-12-22 定）。

构建前校验：文件被截断/写坏时直接失败，不许 build 出坏镜像。
Dockerfile 在 COPY app 后 RUN 本脚本；本地也可手动跑：
    python3 backend/check_frontend.py [path]
校验：UTF-8 无 NUL、体积下限、头尾完整、script/style 标签配平、
关键功能标记齐全（含文件尾部标记，截断必缺）。
"""
import pathlib
import re
import sys

MIN_BYTES = 200_000  # 现行约 500KB；远低于此必是截断/写坏
MARKERS = [
    "renderBkDests",       # 备份目的地
    "saveBkDests",
    "openBkDavPick",       # WebDAV 目录选择
    "toggleProgressSync",  # 每服进度同步开关（v2.5.31）
    "loadDashboard",
    "doVlLogin",           # 文件尾部登录弹窗，截断必缺
    "</body>",
    "</html>",
]


def check(path: pathlib.Path) -> list:
    errors = []
    data = path.read_bytes()
    if len(data) < MIN_BYTES:
        errors.append(f"体积 {len(data)} 字节 < 下限 {MIN_BYTES}，疑似截断")
    if b"\x00" in data:
        errors.append("含 NUL 字节，文件已损坏")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as e:
        return errors + [f"非 UTF-8：{e}"]
    head = text.lstrip()[:200].lower()
    if not (head.startswith("<!doctype html") or head.startswith("<html")):
        errors.append("文件头不是 <!DOCTYPE html>/<html>，疑似写坏")
    if not text.rstrip().lower().endswith("</html>"):
        errors.append("文件尾不是 </html>，疑似截断")
    for tag in ("script", "style"):
        opens = len(re.findall(rf"<{tag}[\s>]", text))
        closes = len(re.findall(rf"</{tag}>", text))
        if opens != closes:
            errors.append(f"<{tag}> 开 {opens} / 闭 {closes} 不配平，疑似截断")
    for marker in MARKERS:
        if marker not in text:
            errors.append(f"缺关键标记 {marker}，疑似截断或误删")
    return errors


def main() -> int:
    path = pathlib.Path(sys.argv[1]) if len(sys.argv) > 1 else (
        pathlib.Path(__file__).resolve().parent / "app" / "static" / "index.html")
    if not path.exists():
        print(f"前端完整性校验失败：{path} 不存在", file=sys.stderr)
        return 1
    errors = check(path)
    if errors:
        print(f"前端完整性校验失败（{path}，{path.stat().st_size} 字节），禁止构建：",
              file=sys.stderr)
        for e in errors:
            print(f"  - {e}", file=sys.stderr)
        return 1
    print(f"前端完整性校验通过：{path}（{path.stat().st_size} 字节）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
