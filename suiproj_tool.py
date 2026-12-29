#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
suiproj_tool.py - 解包 / 修改 / 重新打包 Synwit UICreator 的 .suiproj 工程文件（免鼠标自动化）。

.suiproj 是一个 SREZ 容器，内部结构（均已实测验证）：
    24 字节文件头 "SREZ" + u32 0x000105ff + 16 字节固定 GUID
    [u32 长度][zstd(version.xml)]
    [32 字节工程标题, 0 填充]
    [u32 长度][zstd(project.xml, UTF-8)]
    [u32 N] + N × [u32 res_id][u32 长度][zstd(PNG 原始字节)]
    [u32 NF] + NF × [u32 长度][zstd(HMIF 字体块)]
注释：工程 XML 用 tab 缩进、LF 换行；本脚本对 XML 做“文本级插入”，
未改动的部分保持逐字节不变，因此可以用 UICreator 直接打开验证。

子命令（python suiproj_tool.py <cmd> ...）：
    info     <proj>                                       查看工程概况
    dump     <proj> [-o out.xml]                          输出 project.xml
    unpack   <proj> <outdir>                              解包
    pack     <indir> <proj>                               从解包目录打包
    apply    <proj> <spec.json> [--backup] [--dry-run]    按 JSON 规格批量添加资源/页面/控件（推荐）
    add-image <proj> <png> [--name N] [--id N]            添加 PNG 资源
    add-stage <proj> <name> [--desc ""] [--bg #RRGGBB] [--entry]
    add-img   <proj> --stage S --name N --image NAME|ID --left L --top T --width W --height H [--scale 0|1] [--hidden]
    add-label <proj> --stage S --name N --text T --font-family F --font-size N
              --left L --top T --width W --height H [--text-align 0|1|2] [--text-color #FFFFFF]
              [--letter-space 0] [--hidden]
    svg2png  <svg> <png> [--width W] [--height H] [--dpr 2] [--out-width W] [--out-height H] [--transparent]

apply 规格文件示例（见 page.spec.json）：
{
  "images": [{"path": "bg.png", "name": "bg.png"}],
  "stages": [{
      "name": "demo_page", "desc": "", "bg_color": "#212028", "entry": false,
      "widgets": [
          {"type": "img", "name": "Demo_Bg", "image": "bg.png",
           "left": 0, "top": 0, "width": 240, "height": 290, "scale": 1},
          {"type": "label", "name": "Demo_Percent", "text": "76%",
           "font_family": "Montserrat Bold", "font_size": 48,
           "left": 75, "top": 185, "width": 90, "height": 50,
           "text_align": 1, "text_color": "#FFFFFF"}
      ]
  }]
}
说明：
  * 规格里的相对路径相对 spec.json 所在目录解析；org 默认写 PNG 绝对路径。
  * 同名图片资源/同名控件类型已存在时会复用（幂等），重复执行 apply 不会产生重复项。
  * 字体：font_family 用工程自带 sysfont 名（Montserrat Bold / Montserrat Regular /
    Montserrat Italic / 思源黑体 / 思源黑体(粗) / 思源宋体 / 思源宋体(粗)），
    可用字号 12/16/20/24/28/32/40/48，无需字体块。
"""
import argparse
import hashlib
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import xml.sax.saxutils as sax

try:
    import zstandard
except ImportError:
    sys.exit("需要 zstandard: pip install zstandard")

HDR_MAGIC = b"SREZ"
EDGE_CANDIDATES = [
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
]

T_STAGE = "\t"
T_WIDGET_ATTR = "\t\t\t\t"
T_WIDGET_PROP = "\t\t\t\t\t"
T_STAGE_PROP = "\t\t\t\t"
T_FILE = "\t\t\t"


# ----------------------------------------------------------------------------
# 容器读写
# ----------------------------------------------------------------------------
class SuiProj:
    def __init__(self, hdr, ver_frame, title, xml, imgs, fonts):
        self.hdr = hdr              # 24 bytes
        self.ver_frame = ver_frame  # zstd frame bytes (version.xml)
        self.title = title          # 32 bytes
        self.xml = xml              # str
        self.imgs = imgs            # list[[res_id:int, frame:bytes]]
        self.fonts = fonts          # list[frame:bytes]

    # -- load / save ---------------------------------------------------------
    @classmethod
    def load(cls, path):
        data = open(path, "rb").read()
        if data[:4] != HDR_MAGIC:
            raise ValueError("不是 .suiproj(SREZ) 文件: %s" % path)
        hdr = data[:24]
        pos = 24
        csz = struct.unpack("<I", data[pos:pos + 4])[0]
        pos += 4
        ver_frame = data[pos:pos + csz]
        pos += csz
        title = data[pos:pos + 32]
        pos += 32
        csz = struct.unpack("<I", data[pos:pos + 4])[0]
        pos += 4
        xml = _zstd_decompress(data[pos:pos + csz]).decode("utf-8")
        pos += csz
        n = struct.unpack("<I", data[pos:pos + 4])[0]
        pos += 4
        imgs = []
        for _ in range(n):
            fid, csz = struct.unpack("<II", data[pos:pos + 8])
            pos += 8
            imgs.append([fid, data[pos:pos + csz]])
            pos += csz
        nf = struct.unpack("<I", data[pos:pos + 4])[0]
        pos += 4
        fonts = []
        for _ in range(nf):
            csz = struct.unpack("<I", data[pos:pos + 4])[0]
            pos += 4
            fonts.append(data[pos:pos + csz])
            pos += csz
        if pos != len(data):
            raise ValueError("容器尾部有 %d 字节未解析" % (len(data) - pos))
        return cls(hdr, ver_frame, title, xml, imgs, fonts)

    def to_bytes(self):
        out = bytearray(self.hdr)
        out += struct.pack("<I", len(self.ver_frame)) + self.ver_frame
        out += self.title
        xml_b = self.xml.encode("utf-8")
        xml_f = _zstd_compress(xml_b)
        out += struct.pack("<I", len(xml_f)) + xml_f
        out += struct.pack("<I", len(self.imgs))
        for fid, frame in self.imgs:
            out += struct.pack("<II", fid, len(frame)) + frame
        out += struct.pack("<I", len(self.fonts))
        for frame in self.fonts:
            out += struct.pack("<I", len(frame)) + frame
        return bytes(out)

    def save(self, path, backup=False):
        if backup and os.path.exists(path):
            bak = path + ".bak"
            if not os.path.exists(bak):
                shutil.copy2(path, bak)
        tmp = path + ".tmp"
        with open(tmp, "wb") as f:
            f.write(self.to_bytes())
        os.replace(tmp, path)

    # -- 查询 ----------------------------------------------------------------
    def project_name(self):
        return self.title.split(b"\x00", 1)[0].decode("utf-8", "replace")

    def panel_size(self):
        m = re.search(r'<panel\b[^>]*>', self.xml)
        w = int(re.search(r'width="(\d+)"', m.group(0)).group(1))
        h = int(re.search(r'height="(\d+)"', m.group(0)).group(1))
        return w, h

    def file_entries(self):
        """返回 <resource> 下所有 <file> 的信息: {id: {id,name,org,md5,size}}"""
        out = {}
        for m in re.finditer(r'<file\s+([^>]*?)/>', self.xml):
            attrs = dict(re.findall(r'(\w+)="([^"]*)"', m.group(1)))
            fid = int(attrs["id"])
            org = sax.unescape(attrs.get("org", ""))
            out[fid] = {
                "id": fid,
                "name": attrs.get("name") or org.replace("\\", "/").rsplit("/", 1)[-1],
                "org": org,
                "md5": attrs.get("md5", ""),
                "size": int(attrs.get("size", "0")),
            }
        return out

    def image_by_name(self, name):
        for fid, info in self.file_entries().items():
            if info["name"] == name:
                return fid
        return None

    def next_res_id(self):
        ids = [i[0] for i in self.imgs] + list(self.file_entries())
        return (max(ids) if ids else 30000) + 1

    def next_widget_id(self):
        ids = [int(x) for x in re.findall(r'<widget\b[^>]*\bid="(\d+)"', self.xml)]
        return (max(ids) if ids else 1000) + 1

    def next_gb_id(self):
        ids = [int(x) for x in re.findall(r'\bgb_id="(\d+)"', self.xml)]
        return (max(ids) if ids else 0) + 1

    def next_stage_id(self):
        ids = [int(x) for x in re.findall(r'<stage\b[^>]*\bid="(\d+)"', self.xml)]
        return (max(ids) if ids else 0) + 1

    def stages(self):
        out = []
        for m in re.finditer(r'<stage\b([^>]*)>(.*?)</stage>', self.xml, re.S):
            attrs = dict(re.findall(r'(\w+)="([^"]*)"', m.group(1)))
            widgets = []
            for wm in re.finditer(r'<widget\b([^>]*)>', m.group(2)):
                wa = dict(re.findall(r'(\w+)="([^"]*)"', wm.group(1)))
                widgets.append({"id": int(wa["id"]), "name": wa.get("name", ""),
                                "class": wa.get("class", ""), "gb_id": int(wa.get("gb_id", 0))})
            head = m.group(2).split("<widget", 1)[0]
            props = dict(re.findall(r'<property name="([^"]+)">([^<]*)</property>', head))
            out.append({
                "id": int(attrs["id"]), "gb_id": int(attrs["gb_id"]),
                "name": attrs["name"], "desc": sax.unescape(attrs.get("desc", "")),
                "entry": attrs.get("entry") == "true",
                "bg_color": props.get("bg_color", ""), "widgets": widgets,
            })
        return out

    def stage_names(self):
        return [s["name"] for s in self.stages()]

    # -- 图片资源 -------------------------------------------------------------
    def add_image(self, png_path, name=None, res_id=None):
        """注册 PNG 资源。同名资源已存在则覆盖内容并复用 res_id。返回 (res_id, name, changed)。"""
        png = open(png_path, "rb").read()
        if png[:8] != b"\x89PNG\r\n\x1a\n":
            raise ValueError("不是 PNG 文件: %s" % png_path)
        md5 = hashlib.md5(png).hexdigest()
        org = os.path.abspath(png_path)
        if name is None:
            name = os.path.basename(png_path)
        entries = self.file_entries()
        exist = None
        if res_id is not None:
            exist = res_id if res_id in entries else None
        else:
            for fid, info in entries.items():
                if info["name"] == name:
                    exist = fid
                    break
        frame = _zstd_compress(png)
        if exist is None:
            rid = res_id if res_id is not None else self.next_res_id()
            self._insert_file_entry(rid, md5, org, len(png))
            self.imgs.append([rid, frame])
            return rid, name, True
        # 已存在：若 md5 相同则不动，否则更新
        if exist in entries and entries[exist]["md5"] == md5:
            for it in self.imgs:
                if it[0] == exist:
                    return exist, entries[exist]["name"], False
        for i, it in enumerate(self.imgs):
            if it[0] == exist:
                self.imgs[i] = [exist, frame]
                break
        else:
            self.imgs.append([exist, frame])
        new_line = _file_entry_text(exist, md5, org, len(png)).strip()
        self.xml = re.sub(r'<file\s+id="%d"[^>]*?/>' % exist, lambda m: new_line, self.xml, count=1)
        return exist, entries.get(exist, {}).get("name", name), True

    def _insert_file_entry(self, rid, md5, org, size):
        line = _file_entry_text(rid, md5, org, size)
        m = re.search(r'[ \t]*</resource>', self.xml)
        if not m:
            raise ValueError("XML 中没有 </resource>")
        self.xml = self.xml[:m.start()] + line + self.xml[m.start():]

    # -- 页面 ----------------------------------------------------------------
    def html_escape(self, s):
        return sax.escape(s, {'"': "&quot;"})

    def _widget_xml(self, w, gb_id, wid):
        return _build_widget_xml(w, gb_id, wid, self)

    def _stage_span(self, stage_name):
        sm = re.search(r'<stage\b[^>]*\bname="%s"[^>]*>.*?</stage>' % re.escape(stage_name), self.xml, re.S)
        if not sm:
            raise ValueError("找不到页面: %s" % stage_name)
        return sm

    def add_widget(self, stage_name, w, before=None):
        """w: dict，见文件头注释。before 指定某控件名则插到它前面，否则追加到页面末尾。返回新 widget id。"""
        sm = self._stage_span(stage_name)
        block = sm.group(0)
        if w.get("name") and re.search(r'<widget\b[^>]*\bname="%s"' % re.escape(w["name"]), block):
            raise ValueError("页面 %s 中已存在同名控件: %s" % (stage_name, w["name"]))
        gb = self.next_gb_id()
        wid = self.next_widget_id()
        wxml = self._widget_xml(w, gb, wid)
        if before:
            bm = re.search(r'<widget\b[^>]*\bname="%s"' % re.escape(before), block)
            if not bm:
                raise ValueError("页面 %s 中找不到控件: %s" % (stage_name, before))
            pos = sm.start() + bm.start()
            ls = self.xml.rfind("\n", 0, pos) + 1
            if self.xml[ls:pos].strip(" \t") == "":
                pos = ls
            self.xml = self.xml[:pos] + wxml + self.xml[pos:]
        else:
            end = sm.end() - len("\t\t\t</stage>")
            self.xml = self.xml[:end] + wxml + self.xml[end:]
        return wid

    def update_widget(self, stage_name, widget_name, w):
        """保留原控件的 id / gb_id / 顺序，用 w 重建同名控件并替换。"""
        sm = self._stage_span(stage_name)
        block = sm.group(0)
        wm = re.search(r'[ \t]*<widget\b[^>]*\bname="%s"[^>]*>.*?</widget>\n?' % re.escape(widget_name), block, re.S)
        if not wm:
            raise ValueError("页面 %s 中找不到控件: %s" % (stage_name, widget_name))
        open_tag = re.match(r'[ \t]*<widget\b[^>]*>', wm.group(0)).group(0)
        attrs = dict(re.findall(r'(\w+)="([^"]*)"', open_tag))
        w = dict(w)
        w.setdefault("name", widget_name)
        if "type" not in w:
            cls = attrs.get("class", "ug_img")
            w["type"] = "label" if cls == "ug_label" else "img"
            if w["type"] == "img" and "image" not in w:
                w["image"] = int(attrs["id"])  # 调用方需自行给出 image
        wxml = self._widget_xml(w, int(attrs["gb_id"]), int(attrs["id"]))
        s = sm.start() + wm.start()
        e = sm.start() + wm.end()
        self.xml = self.xml[:s] + wxml + self.xml[e:]
        return int(attrs["id"])

    def add_stage(self, stage):
        """stage: dict(name, desc, bg_color, entry, widgets)。返回 stage id。"""
        name = stage["name"]
        if name in self.stage_names():
            raise ValueError("页面已存在: %s" % name)
        sid = self.next_stage_id()
        gb_stage = self.next_gb_id()
        entry = "true" if stage.get("entry") else "false"
        L = []
        L.append("\t\t\t<stage entry=\"%s\" gb_id=\"%d\" id=\"%d\" name=\"%s\" desc=\"%s\">" % (
            entry, gb_stage, sid, self.html_escape(name), self.html_escape(stage.get("desc", ""))))
        L.append("\t\t\t\t<property name=\"bg_color\">%s</property>" % stage.get("bg_color", "#000000"))
        L.append("\t\t\t\t<property name=\"fast_preload\">0</property>")
        L.append("\t\t\t\t<property name=\"preload_blur\">0</property>")
        body = "\n".join(L) + "\n"
        # 先插入空 stage，再逐个 add_widget，保证 id/gb_id 递增一致
        m = re.search(r'[ \t]*</stages>', self.xml)
        if not m:
            raise ValueError("XML 中没有 </stages>")
        self.xml = self.xml[:m.start()] + body + "\t\t\t</stage>\n" + self.xml[m.start():]
        for w in stage.get("widgets", []):
            self.add_widget(name, w)
        return sid

    def remove_stage(self, name):
        sm = re.search(r'[ \t]*<stage\b[^>]*\bname="%s"[^>]*>.*?</stage>\n' % re.escape(name), self.xml, re.S)
        if not sm:
            raise ValueError("找不到页面: %s" % name)
        self.xml = self.xml[:sm.start()] + self.xml[sm.end():]


# ----------------------------------------------------------------------------
# XML 片段生成
# ----------------------------------------------------------------------------
def _file_entry_text(rid, md5, org, size):
    return '\t\t\t<file id="%d" md5="%s" org="%s" size="%d" type="PNG" />\n' % (
        rid, md5, sax.escape(org, {'"': "&quot;"}), size)


def _prop(name, value, extra=""):
    return '%s<property name="%s"%s>%s</property>\n' % (T_WIDGET_PROP, name, extra, value)


def _attr_escape(v):
    return sax.escape(str(v), {'"': "&quot;"})


def _build_widget_xml(w, gb_id, wid, proj):
    typ = w.get("type", "img")
    name = w["name"]
    attrs = 'class="ug_%s" gb_id="%d" height="%d" id="%d" left="%d" name="%s" top="%d" visual="%s" width="%d" lock="false"' % (
        typ, gb_id, int(w["height"]), wid, int(w["left"]), _attr_escape(name), int(w["top"]),
        "false" if w.get("hidden") else "true", int(w["width"]))
    L = ["\t\t\t\t<widget %s>\n" % attrs]
    if typ == "img":
        ref = w["image"]
        entries = proj.file_entries()
        rid = None
        if isinstance(ref, int) or (isinstance(ref, str) and ref.isdigit() and int(ref) in entries):
            rid = int(ref)
        if rid is None:
            rid = proj.image_by_name(str(ref))
        if rid is None:
            raise ValueError("找不到图片资源: %s（先 add-image / 在 spec.images 里登记）" % ref)
        rname = entries[rid]["name"]
        L.append(_prop("dithering", 0))
        L.append(_prop("enable", "true"))
        L.append(_prop("focusable", 0))
        L.append(_prop("img_path", "", ' res_id="[%d=&quot;%s&quot;]"' % (rid, _attr_escape(rname))))
        L.append(_prop("scale", int(w.get("scale", 0))))
        L.append(_prop("ug_img_align", 0))
        L.append(_prop("ug_img_color_format", 0))
        L.append(_prop("ug_img_compress_mode", 0))
        L.append(_prop("ug_img_recolor", w.get("recolor", "#FFFFFF")))
    elif typ == "label":
        L.append(_prop("bg_color", w.get("bg_color", "#FFFFFF")))
        L.append(_prop("bg_grad_color", w.get("bg_grad_color", "#FFFFFF")))
        L.append(_prop("bg_grad_dir", 1))
        L.append(_prop("bg_opa", w.get("bg_opa", 0)))
        L.append(_prop("enable", "true"))
        L.append(_prop("escape_char_mode", "false"))
        L.append(_prop("focusable", 0))
        L.append(_prop("font", int(w.get("font_size", 16))))
        L.append(_prop("font_family", _attr_escape(w.get("font_family", "思源黑体"))))
        L.append(_prop("letter_space", w.get("letter_space", 0)))
        L.append(_prop("text", sax.escape(str(w.get("text", "")))))
        L.append(_prop("text_align", int(w.get("text_align", 0))))
        L.append(_prop("text_color", w.get("text_color", "#FFFFFF")))
        L.append(_prop("ug_long_mode", w.get("ug_long_mode", 0)))
    else:
        raise ValueError("不支持的控件类型: %s (支持 img / label)" % typ)
    L.append("\t\t\t\t</widget>\n")
    return "".join(L)


# ----------------------------------------------------------------------------
# zstd 小工具
# ----------------------------------------------------------------------------
def _zstd_decompress(b):
    return zstandard.ZstdDecompressor().decompress(b, max_output_size=1 << 30)


def _zstd_compress(b):
    return zstandard.ZstdCompressor(level=3).compress(b)


# ----------------------------------------------------------------------------
# SVG -> PNG（Edge headless 截图 + PIL 缩小）
# ----------------------------------------------------------------------------
def find_edge():
    for p in EDGE_CANDIDATES:
        if os.path.exists(p):
            return p
    raise RuntimeError("找不到 msedge.exe，可用 --edge 指定")


def svg2png(svg_path, png_path, width=None, height=None, dpr=2,
            out_width=None, out_height=None, transparent=False, edge=None):
    from PIL import Image
    svg_path = os.path.abspath(svg_path)
    head = open(svg_path, "r", encoding="utf-8").read(2000)
    if width is None or height is None:
        mw = re.search(r'<svg\b[^>]*\bwidth="([\d.]+)(?:px)?"', head)
        mh = re.search(r'<svg\b[^>]*\bheight="([\d.]+)(?:px)?"', head)
        if not (mw and mh):
            raise ValueError("SVG 根节点缺少 width/height，请用 --width/--height 指定")
        width = width or int(round(float(mw.group(1))))
        height = height or int(round(float(mh.group(1))))
    out_width = out_width or width
    out_height = out_height or height
    edge = edge or find_edge()
    tmpdir = tempfile.mkdtemp(prefix="svg2png_")
    raw = os.path.join(tmpdir, "raw.png")
    url = "file:///" + svg_path.replace("\\", "/")
    args = [edge, "--headless=new", "--disable-gpu", "--hide-scrollbars", "--no-first-run",
            "--disable-extensions", "--user-data-dir=" + os.path.join(tmpdir, "profile"),
            "--force-device-scale-factor=%s" % dpr,
            "--window-size=%d,%d" % (width, height),
            "--screenshot=" + raw]
    if transparent:
        args.append("--default-background-color=00000000")
    args.append(url)
    r = subprocess.run(args, capture_output=True, timeout=120)
    if not os.path.exists(raw):
        raise RuntimeError("Edge 截图失败: %s\n%s" % (r.stderr.decode("utf-8", "replace")[-500:], r.stdout.decode("utf-8", "replace")[-500:]))
    im = Image.open(raw)
    exp = (width * dpr, height * dpr)
    if im.size != exp:
        # 某些 Edge 版本会忽略 force-device-scale-factor，按实际比例裁/缩
        pass
    im = im.convert("RGBA" if transparent else "RGB")
    if im.size != (out_width, out_height):
        im = im.resize((out_width, out_height), Image.LANCZOS)
    if os.path.exists(png_path):
        os.remove(png_path)
    im.save(png_path, "PNG")
    shutil.rmtree(tmpdir, ignore_errors=True)
    return png_path


# ----------------------------------------------------------------------------
# apply 规格
# ----------------------------------------------------------------------------
def apply_spec(proj_path, spec_path, backup=False, dry_run=False):
    spec = json.load(open(spec_path, "r", encoding="utf-8"))
    base = os.path.dirname(os.path.abspath(spec_path))
    proj = SuiProj.load(proj_path)
    report = {"images": [], "stages": [], "widgets": []}

    for im in spec.get("images", []):
        path = im["path"]
        if not os.path.isabs(path):
            path = os.path.join(base, path)
        rid, name, changed = proj.add_image(path, name=im.get("name"))
        report["images"].append({"id": rid, "name": name, "changed": changed})

    for st in spec.get("stages", []):
        if st["name"] in proj.stage_names():
            if st.get("replace"):
                proj.remove_stage(st["name"])
            elif st.get("skip_if_exists"):
                report["stages"].append({"name": st["name"], "skipped": True})
                continue
            else:
                raise ValueError("页面已存在: %s（在 spec 里加 \"replace\": true 可重建）" % st["name"])
        sid = proj.add_stage(st)
        report["stages"].append({"name": st["name"], "id": sid, "widgets": len(st.get("widgets", []))})
        for w in st.get("widgets", []):
            report["widgets"].append({"stage": st["name"], "name": w["name"], "type": w.get("type", "img")})

    if not dry_run:
        proj.save(proj_path, backup=backup)
    report["saved"] = not dry_run
    report["file"] = proj_path
    return report


# ----------------------------------------------------------------------------
# CLI
# ----------------------------------------------------------------------------
def cmd_info(a):
    proj = SuiProj.load(a.proj)
    w, h = proj.panel_size()
    print("工程: %s  (容器 %d 字节, 标题 %r)" % (proj.project_name(), os.path.getsize(a.proj), proj.project_name()))
    print("面板: %dx%d  图片资源: %d  字体块: %d" % (w, h, len(proj.imgs), len(proj.fonts)))
    for fid, info in proj.file_entries().items():
        raw = next((f for i, f in proj.imgs if i == fid), None)
        print("  图片 %d  %-28s %8d B  md5=%s" % (fid, info["name"], info["size"], info["md5"][:8]))
    for s in proj.stages():
        print("  页面 id=%d gb_id=%d %-14s entry=%-5s bg=%s 控件=%d" % (
            s["id"], s["gb_id"], s["name"], s["entry"], s["bg_color"], len(s["widgets"])))
        for wd in s["widgets"]:
            print("      - id=%-5d gb=%-4d %-8s %s" % (wd["id"], wd["gb_id"], wd["class"], wd["name"]))


def cmd_dump(a):
    proj = SuiProj.load(a.proj)
    if a.o:
        open(a.o, "w", encoding="utf-8", newline="").write(proj.xml)
        print("已写出", a.o)
    else:
        sys.stdout.write(proj.xml)


def cmd_unpack(a):
    proj = SuiProj.load(a.proj)
    os.makedirs(a.outdir, exist_ok=True)
    open(os.path.join(a.outdir, "project.xml"), "w", encoding="utf-8", newline="").write(proj.xml)
    open(os.path.join(a.outdir, "version.xml"), "w", encoding="utf-8", newline="").write(
        _zstd_decompress(proj.ver_frame).decode("utf-8"))
    os.makedirs(os.path.join(a.outdir, "images"), exist_ok=True)
    entries = proj.file_entries()
    man = {"hdr": proj.hdr.hex(), "title": proj.title.hex(), "images": [], "fonts": []}
    for fid, frame in proj.imgs:
        name = entries.get(fid, {}).get("name", "res_%d" % fid)
        fn = "images/%d_%s" % (fid, name)
        open(os.path.join(a.outdir, fn), "wb").write(_zstd_decompress(frame))
        man["images"].append({"id": fid, "name": name, "file": fn})
    os.makedirs(os.path.join(a.outdir, "fonts"), exist_ok=True)
    for i, frame in enumerate(proj.fonts):
        fn = "fonts/font_%02d.hmf" % i
        open(os.path.join(a.outdir, fn), "wb").write(_zstd_decompress(frame))
        man["fonts"].append(fn)
    json.dump(man, open(os.path.join(a.outdir, "manifest.json"), "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    print("已解包到", a.outdir)


def cmd_pack(a):
    indir = a.indir
    man = json.load(open(os.path.join(indir, "manifest.json"), "r", encoding="utf-8"))
    xml = open(os.path.join(indir, "project.xml"), "r", encoding="utf-8").read()
    ver = open(os.path.join(indir, "version.xml"), "rb").read()
    imgs = []
    for it in man["images"]:
        png = open(os.path.join(indir, it["file"]), "rb").read()
        imgs.append([it["id"], _zstd_compress(png)])
    fonts = []
    for fn in man["fonts"]:
        fonts.append(_zstd_compress(open(os.path.join(indir, fn), "rb").read()))
    proj = SuiProj(bytes.fromhex(man["hdr"]), _zstd_compress(ver), bytes.fromhex(man["title"]),
                   xml, imgs, fonts)
    proj.save(a.proj)
    print("已打包", a.proj, os.path.getsize(a.proj), "字节")


def cmd_apply(a):
    rep = apply_spec(a.proj, a.spec, backup=a.backup, dry_run=a.dry_run)
    print(json.dumps(rep, ensure_ascii=False, indent=1))


def cmd_add_image(a):
    proj = SuiProj.load(a.proj)
    rid, name, changed = proj.add_image(a.png, name=a.name, res_id=a.id)
    proj.save(a.proj, backup=a.backup)
    print("图片资源 id=%d name=%s changed=%s" % (rid, name, changed))


def cmd_add_stage(a):
    proj = SuiProj.load(a.proj)
    sid = proj.add_stage({"name": a.name, "desc": a.desc or "", "bg_color": a.bg or "#000000",
                          "entry": a.entry, "widgets": []})
    proj.save(a.proj, backup=a.backup)
    print("页面 id=%d name=%s" % (sid, a.name))


def _widget_from_args(a):
    if a.cmd == "add-img":
        return {"type": "img", "image": a.image, "scale": a.scale}
    return {"type": "label", "text": a.text, "font_family": a.font_family, "font_size": a.font_size,
            "text_align": a.text_align, "text_color": a.text_color, "letter_space": a.letter_space}


def cmd_add_widget(a):
    w = _widget_from_args(a)
    w.update({"name": a.name, "left": a.left, "top": a.top, "width": a.width, "height": a.height,
              "hidden": a.hidden})
    proj = SuiProj.load(a.proj)
    wid = proj.add_widget(a.stage, w)
    proj.save(a.proj, backup=a.backup)
    print("控件 id=%d name=%s stage=%s" % (wid, a.name, a.stage))


def cmd_svg2png(a):
    svg2png(a.svg, a.png, width=a.width, height=a.height, dpr=a.dpr,
            out_width=a.out_width, out_height=a.out_height, transparent=a.transparent, edge=a.edge)
    from PIL import Image
    print("已生成", a.png, Image.open(a.png).size)


def main(argv=None):
    p = argparse.ArgumentParser(description="Synwit UICreator .suiproj 工具")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("info"); s.add_argument("proj"); s.set_defaults(fn=cmd_info)
    s = sub.add_parser("dump"); s.add_argument("proj"); s.add_argument("-o"); s.set_defaults(fn=cmd_dump)
    s = sub.add_parser("unpack"); s.add_argument("proj"); s.add_argument("outdir"); s.set_defaults(fn=cmd_unpack)
    s = sub.add_parser("pack"); s.add_argument("indir"); s.add_argument("proj"); s.set_defaults(fn=cmd_pack)

    s = sub.add_parser("apply"); s.add_argument("proj"); s.add_argument("spec")
    s.add_argument("--backup", action="store_true"); s.add_argument("--dry-run", action="store_true")
    s.set_defaults(fn=cmd_apply)

    s = sub.add_parser("add-image"); s.add_argument("proj"); s.add_argument("png")
    s.add_argument("--name"); s.add_argument("--id", type=int); s.add_argument("--backup", action="store_true")
    s.set_defaults(fn=cmd_add_image)

    s = sub.add_parser("add-stage"); s.add_argument("proj"); s.add_argument("name")
    s.add_argument("--desc"); s.add_argument("--bg"); s.add_argument("--entry", action="store_true")
    s.add_argument("--backup", action="store_true"); s.set_defaults(fn=cmd_add_stage)

    def common_widget_args(s):
        s.add_argument("--stage", required=True); s.add_argument("--name", required=True)
        for k in ("left", "top", "width", "height"):
            s.add_argument("--" + k, type=int, required=True)
        s.add_argument("--hidden", action="store_true"); s.add_argument("--backup", action="store_true")

    s = sub.add_parser("add-img")
    common_widget_args(s)
    s.add_argument("--image", required=True); s.add_argument("--scale", type=int, default=0, choices=[0, 1])
    s.set_defaults(fn=cmd_add_widget)

    s = sub.add_parser("add-label")
    common_widget_args(s)
    s.add_argument("--text", required=True); s.add_argument("--font-family", required=True)
    s.add_argument("--font-size", type=int, required=True)
    s.add_argument("--text-align", type=int, default=0, choices=[0, 1, 2])
    s.add_argument("--text-color", default="#FFFFFF"); s.add_argument("--letter-space", type=int, default=0)
    s.set_defaults(fn=cmd_add_widget)

    s = sub.add_parser("svg2png"); s.add_argument("svg"); s.add_argument("png")
    s.add_argument("--width", type=int); s.add_argument("--height", type=int)
    s.add_argument("--dpr", type=int, default=2); s.add_argument("--out-width", type=int)
    s.add_argument("--out-height", type=int); s.add_argument("--transparent", action="store_true")
    s.add_argument("--edge"); s.set_defaults(fn=cmd_svg2png)

    a = p.parse_args(argv)
    a.fn(a)


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    main()
