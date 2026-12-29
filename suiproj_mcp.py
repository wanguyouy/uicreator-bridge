# -*- coding: utf-8 -*-
""".suiproj 直接编辑操作的 JSON 桥（供 server.py 调用；也可作为 CLI 用外部 Python 执行）。

CLI:  python suiproj_mcp.py <op> <payload.json>   ->  stdout 输出 {"ok": true, "result": ...}
"""
import json
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import suiproj_tool as S


def op_info(p):
    proj = S.SuiProj.load(p["project"])
    w, h = proj.panel_size()
    entries = proj.file_entries()
    imgs = [{"id": fid, "name": info["name"], "size": info["size"], "md5": info["md5"][:8]}
            for fid, info in sorted(entries.items())]
    stages = []
    for s in proj.stages():
        stages.append({
            "id": s["id"], "gb_id": s["gb_id"], "name": s["name"], "entry": s["entry"],
            "bg_color": s["bg_color"], "desc": s["desc"],
            "widgets": [{"id": wd["id"], "gb_id": wd["gb_id"], "name": wd["name"], "class": wd["class"]}
                        for wd in s["widgets"]],
        })
    return {
        "file": os.path.abspath(p["project"]),
        "size": os.path.getsize(p["project"]),
        "name": proj.project_name(),
        "panel": [w, h],
        "font_chunks": len(proj.fonts),
        "images": imgs,
        "stages": stages,
        "next_ids": {"stage": proj.next_stage_id(), "gb_id": proj.next_gb_id(),
                     "widget": proj.next_widget_id(), "res": proj.next_res_id()},
    }


def op_svg2png(p):
    out = S.svg2png(p["svg"], p["png"], width=p.get("width"), height=p.get("height"),
                    dpr=int(p.get("dpr", 2)), out_width=p.get("out_width"),
                    out_height=p.get("out_height"), transparent=bool(p.get("transparent", False)),
                    edge=p.get("edge"))
    from PIL import Image
    with Image.open(out) as im:
        size = list(im.size)
    return {"png": os.path.abspath(out), "size": size}


def op_apply(p):
    spec = p.get("spec")
    proj = p["project"]
    backup = bool(p.get("backup", False))
    dry_run = bool(p.get("dry_run", False))
    if isinstance(spec, str):
        return S.apply_spec(proj, spec, backup=backup, dry_run=dry_run)
    if isinstance(spec, dict):
        spec = json.loads(json.dumps(spec))
        base = p.get("base_dir") or os.getcwd()
        for im in spec.get("images", []):
            if im.get("path") and not os.path.isabs(im["path"]):
                im["path"] = os.path.abspath(os.path.join(base, im["path"]))
        fd, tmp = tempfile.mkstemp(suffix=".spec.json", prefix="suiproj_")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(spec, f, ensure_ascii=False)
            return S.apply_spec(proj, tmp, backup=backup, dry_run=dry_run)
        finally:
            os.remove(tmp)
    raise ValueError("spec 需要是 spec JSON 文件路径或对象")


def _gb_of(proj, stage, wid):
    for s in proj.stages():
        if s["name"] == stage:
            for wd in s["widgets"]:
                if wd["id"] == wid:
                    return wd["gb_id"]
    return None


def op_add_widget(p):
    proj = S.SuiProj.load(p["project"])
    wid = proj.add_widget(p["stage"], dict(p["widget"]), before=p.get("before"))
    proj.save(p["project"], backup=bool(p.get("backup", False)))
    return {"stage": p["stage"], "widget": p["widget"].get("name"), "widget_id": wid,
            "gb_id": _gb_of(proj, p["stage"], wid)}


def op_update_widget(p):
    proj = S.SuiProj.load(p["project"])
    w = dict(p["widget"])
    w.setdefault("name", p["name"])
    wid = proj.update_widget(p["stage"], p["name"], w)
    proj.save(p["project"], backup=bool(p.get("backup", False)))
    return {"stage": p["stage"], "widget": p["name"], "widget_id": wid,
            "gb_id": _gb_of(proj, p["stage"], wid)}


OPS = {"info": op_info, "svg2png": op_svg2png, "apply": op_apply,
       "add_widget": op_add_widget, "update_widget": op_update_widget}


def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    if len(sys.argv) < 3:
        print(json.dumps({"ok": False, "error": "usage: suiproj_mcp.py <op> <payload.json>"}))
        return 2
    op, payload_path = sys.argv[1], sys.argv[2]
    try:
        fn = OPS[op]
        with open(payload_path, "r", encoding="utf-8") as f:
            payload = json.load(f)
        res = fn(payload)
        print(json.dumps({"ok": True, "result": res}, ensure_ascii=False))
        return 0
    except Exception as e:
        import traceback
        print(json.dumps({"ok": False, "error": str(e), "trace": traceback.format_exc()[-1500:]},
                         ensure_ascii=False))
        return 1


if __name__ == "__main__":
    sys.exit(main())
