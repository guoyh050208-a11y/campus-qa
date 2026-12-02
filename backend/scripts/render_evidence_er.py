"""Render the inspected schema as offline SVG/PNG/interactive HTML; no external CDN."""

from __future__ import annotations

import argparse
import html
import json
import math
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--evidence-dir", required=True)
    args = p.parse_args()
    out = Path(args.evidence_dir).resolve()
    schema = json.loads((out / "physical-schema.json").read_text(encoding="utf-8"))
    tables = schema["tables"]
    slots = [
        ["users", "roles", "permissions", "alembic_version"],
        ["login_sessions", "user_roles", "role_permissions", "password_histories"],
        ["documents", "document_versions", "document_chunks", "index_tasks"],
        ["conversations", "messages", "qa_records", "qa_trace_events"],
        ["audit_logs", "system_configs", "feedbacks", "retrieval_logs"],
        [None, None, "qa_retrieval_refs", None],
    ]
    w, h = 2240, 1940
    positions = {
        name: (50 + col * 550, 150 + row * 280)
        for row, names in enumerate(slots)
        for col, name in enumerate(names)
        if name
    }
    card_w, card_h = 490, 210
    svg = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{w}" height="{h}" viewBox="0 0 {w} {h}">',
        "<style>text{font-family:Consolas,monospace}.edge{fill:none;stroke-width:2.5;opacity:.28}.edge.focus{opacity:1;stroke-width:4}.node{cursor:pointer}.node.dim{opacity:.23}.edge.dim{display:none}</style>",
        '<defs><marker id="arrow" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse"><path d="M 0 0 L 10 5 L 0 10 z" fill="#506a8b"/></marker></defs>',
        '<rect width="100%" height="100%" fill="#f4f7fb"/>',
        f'<text x="50" y="49" font-size="30" fill="#152c49">Actual database E-R / {len(tables)} tables / {sum(len(t["foreign_keys"]) for t in tables.values())} foreign keys</text>',
        f'<text x="50" y="87" font-size="20" fill="#526783">MySQL {html.escape(schema["server"]["version"])} | {html.escape(schema["captured_at"])} | PK / FK / UK are physical constraints</text>',
        '<text x="50" y="119" font-size="18" fill="#526783">Arrow: referencing FK to referenced table. Click a table in HTML to isolate its relations. Full fields: physical-schema.sql.</text>',
    ]
    image = Image.new("RGB", (w, h), "#f4f7fb")
    draw = ImageDraw.Draw(image)
    font_path = Path("C:/Windows/Fonts/consola.ttf")
    font = ImageFont.truetype(str(font_path), 20)
    bold = ImageFont.truetype("C:/Windows/Fonts/consolab.ttf", 23)
    draw.text(
        (50, 25), f"Actual database E-R / {len(tables)} tables / 28 foreign keys", font=bold, fill="#152c49"
    )
    draw.text(
        (50, 65), schema["captured_at"] + " | arrows: FK to referenced PK/UK", font=font, fill="#526783"
    )
    edges = []
    for name, t in tables.items():
        for i, fk in enumerate(t["foreign_keys"]):
            target = fk["referred_table"]
            x, y = positions[name]
            tx, ty = positions[target]
            if name == target:
                sx, sy = x + card_w, y + 40 + i * 12
                ex, ey = x + card_w, y + 110 + i * 12
                path = f"M {sx} {sy} C {sx+65} {sy-60}, {ex+65} {ey+60}, {ex} {ey}"
            elif x == tx:
                sx, sy = x + card_w - 15, y + card_h / 2
                ex, ey = tx + card_w - 15, ty + card_h / 2
                lane = max(x, tx) + card_w + 20 + (i % 3) * 9
                path = f"M {sx} {sy} C {lane} {sy}, {lane} {ey}, {ex} {ey}"
            else:
                sx, sy = (x + card_w if tx > x else x), y + 60 + i * 23
                ex, ey = (tx if tx > x else tx + card_w), ty + 100
                mid = (sx + ex) / 2
                path = f"M {sx} {sy} C {mid} {sy}, {mid} {ey}, {ex} {ey}"
            label = f"{name}({','.join(fk['constrained_columns'])}) → {target}({','.join(fk['referred_columns'])})"
            svg.append(
                f'<path class="edge" data-from="{name}" data-to="{target}" d="{path}" stroke="#506a8b" marker-end="url(#arrow)"><title>{html.escape(label)}</title></path>'
            )
            draw.line([(sx, sy), (ex, ey)], fill="#bfcbdb", width=2)
            angle = math.atan2(ey - sy, ex - sx)
            draw.polygon(
                [
                    (ex, ey),
                    (ex - 14 * math.cos(angle - 0.45), ey - 14 * math.sin(angle - 0.45)),
                    (ex - 14 * math.cos(angle + 0.45), ey - 14 * math.sin(angle + 0.45)),
                ],
                fill="#506a8b",
            )
            edges.append(
                {
                    "from": name,
                    "to": target,
                    "label": label,
                    "delete": fk.get("options", {}).get("ondelete", ""),
                }
            )
    groups = {
        n: ("#1269a6" if n in slots[0] + slots[1] else "#24806c" if n in slots[2] else "#775ba0")
        for n in positions
    }
    for name, t in tables.items():
        x, y = positions[name]
        color = groups[name]
        keys = {}
        for c in t["primary_key"].get("constrained_columns", []):
            keys.setdefault(c, []).append("PK")
        for fk in t["foreign_keys"]:
            for c in fk["constrained_columns"]:
                if "FK" not in keys.setdefault(c, []):
                    keys[c].append("FK")
        for uk_index, uk in enumerate(t["unique_constraints"], 1):
            for c in uk["column_names"]:
                keys.setdefault(c, []).append("UK" if len(uk["column_names"]) == 1 else f"UQ{uk_index}*")
        fields = list(keys.items())
        shown = fields[:5]
        svg += [
            f'<g class="node" data-table="{name}" tabindex="0"><title>{name}: {len(t["columns"])} columns; {t["row_count"]} rows at schema capture</title>',
            f'<rect x="{x}" y="{y}" width="{card_w}" height="{card_h}" rx="10" fill="white" stroke="#c8d4e3"/>',
            f'<path d="M{x+10},{y} H{x+card_w-10} Q{x+card_w},{y} {x+card_w},{y+10} V{y+43} H{x} V{y+10} Q{x},{y} {x+10},{y}" fill="{color}"/>',
            f'<text x="{x+16}" y="{y+30}" font-size="23" fill="white">{name}</text>',
        ]
        draw.rounded_rectangle(
            (x, y, x + card_w, y + card_h), radius=10, fill="white", outline="#c8d4e3", width=2
        )
        draw.rectangle((x, y, x + card_w, y + 43), fill=color)
        draw.text((x + 16, y + 5), name, font=bold, fill="white")
        for j, (field, tags) in enumerate(shown):
            line = f"{','.join(dict.fromkeys(tags)):<8} {field}"
            svg.append(
                f'<text x="{x+16}" y="{y+70+j*24}" font-size="19" fill="#233b59">{html.escape(line)}</text>'
            )
            draw.text((x + 16, y + 52 + j * 24), line, font=font, fill="#233b59")
        footer = f"{len(t['columns'])} fields | {len(t['foreign_keys'])} FKs | rows {t['row_count']}"
        svg.append(f'<text x="{x+16}" y="{y+195}" font-size="17" fill="#687c95">{footer}</text></g>')
        draw.text((x + 16, y + 177), footer, font=ImageFont.truetype(str(font_path), 17), fill="#687c95")
    svg += [
        '<text x="50" y="1888" font-size="20" fill="#526783">Vector-store link (logical, no cross-database FK): document_chunks.id = Milvus.chunk_id; str(id) = Milvus.pk = vector_id.</text>',
        '<text x="50" y="1922" font-size="18" fill="#526783">UQn*: columns belong to one composite UNIQUE key within the table; not individually unique. QA counts change during experiments.</text>',
        "</svg>",
    ]
    draw.text(
        (50, 1855),
        "UQn*: members of one composite UNIQUE key, not individually unique.",
        font=font,
        fill="#526783",
    )
    draw.text(
        (50, 1890),
        "document_chunks.id = Milvus.chunk_id; str(id) = Milvus.pk = vector_id (logical link).",
        font=font,
        fill="#526783",
    )
    svg_text = "\n".join(svg)
    (out / "actual-er.svg").write_text(svg_text, encoding="utf-8")
    image.save(out / "actual-er.png")
    html_text = """<!doctype html><html lang="zh-CN"><meta charset="utf-8"><title>实际 E-R 图</title>
<style>body{margin:0;font:15px system-ui;background:#f4f7fb;color:#243b58}header{position:sticky;top:0;background:white;padding:14px 24px;box-shadow:0 1px 8px #ccd7e5;z-index:2}button,select{padding:7px 12px;margin-right:10px}#relations{white-space:pre-wrap;font:14px Consolas,monospace;max-height:160px;overflow:auto;margin:12px 0 0}main{overflow:auto;padding:12px}svg{width:100%;min-width:1400px;height:auto}</style>
<header><strong>实际 E-R 图</strong>　从运行中的 MySQL 外键生成；点击表可筛选关联。<select id="table"><option value="">显示全部</option>OPTIONS</select><button onclick="focusTable('')">显示全部</button><a href="physical-schema.md">完整字段表</a> · <a href="physical-schema.sql">原始 DDL</a><div id="relations"></div></header><main>SVG</main>
<script>const edges=EDGES;function focusTable(name){document.querySelector('#table').value=name;const related=new Set([name]);edges.filter(e=>e.from===name||e.to===name).forEach(e=>{related.add(e.from);related.add(e.to)});document.querySelectorAll('.node').forEach(n=>n.classList.toggle('dim',!!name&&!related.has(n.dataset.table)));document.querySelectorAll('.edge').forEach(e=>{const yes=e.dataset.from===name||e.dataset.to===name;e.classList.toggle('dim',!!name&&!yes);e.classList.toggle('focus',!!name&&yes)});document.querySelector('#relations').textContent=(name?edges.filter(e=>e.from===name||e.to===name):edges).map(e=>e.label+' [ON DELETE '+e.delete+']').join('\\n')}document.querySelectorAll('.node').forEach(n=>{n.onclick=()=>focusTable(n.dataset.table);n.onkeydown=e=>{if(e.key==='Enter')focusTable(n.dataset.table)}});document.querySelector('#table').onchange=e=>focusTable(e.target.value);focusTable('');</script></html>"""
    html_text = (
        html_text.replace("OPTIONS", "".join(f"<option>{n}</option>" for n in tables))
        .replace("SVG", svg_text)
        .replace("EDGES", json.dumps(edges, ensure_ascii=False))
    )
    (out / "actual-er.html").write_text(html_text, encoding="utf-8")
    print("Actual ER SVG, PNG, offline HTML generated")


if __name__ == "__main__":
    main()
