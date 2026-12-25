#!/usr/bin/env python3
"""前端 index.html 完整性门禁（v2.5.30，哥哥 2026-12-22 定）。

构建前校验：文件被截断/写坏时直接失败，不许 build 出坏镜像。
Dockerfile 在 COPY app 后 RUN 本脚本；本地也可手动跑：
    python3 backend/check_frontend.py [path]
校验：UTF-8 无 NUL、体积下限、头尾完整、script/style 标签配平、
关键功能标记齐全（含文件尾部标记，截断必缺）。
另拦截危险手写转义（审计 P0-1）：onclick 参数一律走 escJs()，
禁止再写 replace(/'/g…)/replace(/\\\\/g…) 手工转义（漏双引号可击穿属性）；
href/src 插值须走 safeUrl() 白名单。escJs/safeUrl 定义行本身豁免。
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


# 危险手写转义：只转单引号/反斜杠、漏双引号与 &<>，进 onclick="…'…'" 可击穿
_DANGEROUS = [
    (re.compile(r"replace\(/'/g"), "手写单引号转义 replace(/'/g…)，请改用 escJs()"),
    (re.compile(r"replace\(/\\\\/g"), "手写反斜杠转义 replace(/\\\\/g…)，请改用 escJs()"),
    (re.compile(r"""(?:href|src)="\$\{(?!safeUrl\(|esc\()"""),
     "href/src 裸插值未走 safeUrl() 协议白名单"),
    (re.compile(r"""(?:href|src)="'\+(?!\s*(?:safeUrl|esc)\()"""),
     "href/src 拼接未走 safeUrl() 协议白名单"),
]


def dangerous_errors(text: str) -> list:
    errors = []
    for lineno, line in enumerate(text.splitlines(), 1):
        if "const escJs=" in line or "const safeUrl=" in line:
            continue  # 转义函数定义本身
        for pattern, hint in _DANGEROUS:
            if pattern.search(line):
                errors.append(f"第 {lineno} 行危险写法：{hint}：{line.strip()[:120]}")
    return errors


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
    errors.extend(dangerous_errors(text))
    # 同目录 setup.html 一并扫危险写法（体积/标记门禁只管 index）
    setup = path.parent / "setup.html"
    if path.name == "index.html" and setup.exists():
        try:
            errors.extend(
                f"setup.html {e}"
                for e in dangerous_errors(setup.read_text(encoding="utf-8")))
        except (OSError, UnicodeDecodeError) as e:
            errors.append(f"setup.html 读取失败：{e}")
    # 校验方案 C+ Vue 3 + TS 编译产物完整性（主入口 / 强依赖）
    v3_dir = path.parent / "v3"
    if path.name == "index.html" and v3_dir.exists():
        v3_index = v3_dir / "index.html"
        v3_assets = v3_dir / "assets"
        if not v3_index.is_file():
            errors.append("v3/index.html 缺失，Vue 3 主前端未编译")
        else:
            v3_html = v3_index.read_text(encoding="utf-8")
            if '<div id="app"></div>' not in v3_html:
                errors.append("v3/index.html 缺少 #app 挂载点")
        if not v3_assets.is_dir() or not list(v3_assets.glob("*.js")):
            errors.append("v3/assets/*.js 缺失，前端构建产物不完整")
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
