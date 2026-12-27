#!/usr/bin/env python3
"""为从 dsh 复制（cp）下来的决策笔记构建“节点 + 边”交叉引用图文件。

交叉引用提取复用 tools/xref_utils.py 的 build_cross_references；
--cp-from 采用 sync_incremental 按内容哈希增量复制（只写新增/变化文件，源中已删文件按源清单自动排除、不物理删除）。
产物为 data/notes-graph.json（不读代码、不调模型）。方法论详见 docs/cross-reference.md。
"""
import argparse
import json
import posixpath
import re
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

from xref_utils import build_cross_references, default_note_name, sync_incremental

HERE = Path(__file__).resolve().parents[1]
NOTES_REL = '.agents/notes'
OUT_FILE = HERE / 'data' / 'notes-graph.json'
PALETTE = ['#8a5a36', '#4f6b8a', '#4f7d64', '#a0783a', '#7d5a85', '#5d7f8a']


def title_of(text):
    m = re.search(r'^# Agent Note:\s*(.+)$', text, re.M)
    return m.group(1).strip() if m else None


def excerpt_of(text):
    for line in text.split('\n'):
        s = line.strip()
        if not s or s.startswith(('#', '<!--', 'Archived:', 'English |', '>', '```')):
            continue
        return s[:120]
    return None


def build(notes_dir, allowed_rel=None, sync_info=None):
    xr = build_cross_references(
        notes_dir,
        root_prefix=NOTES_REL,
        is_doc_name=default_note_name,
        id_of=lambda rel: posixpath.basename(rel)[:-3],
        is_doc_rel=(lambda rel: rel in allowed_rel) if allowed_rel is not None else None,
    )

    out_deg, in_deg = Counter(), Counter()
    neighbors = {nid: set() for nid in xr['rel_of_id']}
    for e in xr['edges']:
        out_deg[e['source']] += 1
        in_deg[e['target']] += 1
        neighbors[e['source']].add(e['target'])
        neighbors[e['target']].add(e['source'])

    cat_counts = Counter()
    nodes = []
    for src_rel in sorted(xr['ids_of_rel']):
        nid = xr['ids_of_rel'][src_rel]
        parts = src_rel[len(NOTES_REL) + 1:].split('/')
        lifecycle, category = parts[0], (parts[1] if len(parts) > 2 else 'uncategorized')
        cat_counts[category] += 1
        p = notes_dir / src_rel[len(NOTES_REL):].lstrip('/')
        text = p.read_text(encoding='utf-8')
        en_title = title_of(text) or nid
        zh_path = src_rel[:-3] + '.zh.md'
        zh_abs = notes_dir / p.relative_to(notes_dir).parent / (p.stem + '.zh.md')
        label = en_title
        if zh_abs.is_file():
            label = title_of(zh_abs.read_text(encoding='utf-8')) or label
        m_ar = re.search(r'^Archived:\s*(\d{4}-\d{2}-\d{2})', text, re.M)
        nodes.append({
            'id': nid,
            'label': label,
            'enTitle': en_title,
            'kind': 'note',
            'cluster': category,
            'category': category,
            'lifecycle': lifecycle,
            'tags': [lifecycle, category],
            'created': nid[:10],
            'archivedDate': m_ar.group(1) if m_ar else None,
            'path': src_rel,
            'zhPath': zh_path if zh_abs.is_file() else None,
            'excerpt': excerpt_of(text),
            'inDegree': in_deg[nid],
            'outDegree': out_deg[nid],
            'degree': len(neighbors[nid]),
        })

    edges = [{
        'source': e['source'],
        'target': e['target'],
        'kind': 'cites',
        'count': e['count'],
        'sections': e['sections'],
    } for e in xr['edges']]

    clusters = [{'id': c, 'label': c, 'color': PALETTE[i % len(PALETTE)]}
                for i, (c, _) in enumerate(cat_counts.most_common())]

    us = xr['stats']
    link_stats = {
        'totalLinks': us['totalLinks'],
        'externalLinks': us['externalLinks'],
        'anchorLinks': us['anchorLinks'],
        'langSwitchLinks': us['langSwitchLinks'],
        'nonMdLinks': us['nonMdLinks'],
        'selfLinks': us['selfLinks'],
        'noteLinkOccurrences': us['docLinkOccurrences'],
        'danglingNoteLinks': us['danglingDocLinks'],
        'fileLinks': us['otherMdLinks'],
        'totalAccounted': us['totalAccounted'],
    }

    meta = {
        'generatedAt': datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
        'sourceDir': NOTES_REL,
        'scope': 'cp 自 dsh 的全部带日期决策笔记原件（4 个生命周期 × 6 个类别，排除 AGENTS/README 与 .zh.md 副本）',
        'direction': '有向边 source -> target 表示 source 正文引用了 target（引用方向：引用者 -> 被引用文档；发展承接方向为反向 target -> source）',
        'idRule': '节点 id = 文件名主体 yyyy-mm-dd-topic；链接按相对文件路径精确解析',
        'counts': {
            'nodes': len(nodes),
            'edges': len(edges),
            'clusters': len(clusters),
            'byLifecycle': dict(Counter(n['lifecycle'] for n in nodes)),
            'byCategory': dict(cat_counts),
        },
        'linkStats': link_stats,
        'danglingNoteTargetsTop': dict(sorted(xr['dangling'].items(), key=lambda kv: (-kv[1], kv[0]))[:20]),
    }
    if sync_info:
        meta['sync'] = sync_info

    return {
        'schema': 'dsh-notes-graph/1',
        'version': 1,
        'clusters': clusters,
        'nodes': nodes,
        'edges': edges,
        'meta': meta,
    }


def gate(graph):
    ids = {n['id'] for n in graph['nodes']}
    if len(ids) != len(graph['nodes']):
        raise SystemExit('门禁失败：节点 id 存在重复')
    bad = [e for e in graph['edges'] if e['source'] not in ids or e['target'] not in ids or e['source'] == e['target']]
    if bad:
        raise SystemExit(f'门禁失败：存在端点缺失或自环边（如 {bad[0]}）')
    ls = graph['meta']['linkStats']
    if ls['totalLinks'] != ls['totalAccounted']:
        raise SystemExit(f"门禁失败：链接对账不平 {ls['totalLinks']} != {ls['totalAccounted']}")
    if sum(n['outDegree'] for n in graph['nodes']) != len(graph['edges']) or \
       sum(n['inDegree'] for n in graph['nodes']) != len(graph['edges']):
        raise SystemExit('门禁失败：度数总和与边数不守恒')
    if graph['meta']['counts']['edges'] != len(graph['edges']) or graph['meta']['counts']['nodes'] != len(ids):
        raise SystemExit('门禁失败：meta.counts 与实际节点/边数不一致')


def main():
    ap = argparse.ArgumentParser(description='构建 dsh 决策笔记交叉引用图（节点+边 JSON）')
    ap.add_argument('--notes-dir', help='已 cp 下来的 .agents/notes 目录（默认本仓库内 .agents/notes）')
    ap.add_argument('--cp-from', help='dsh 仓库根（或 .agents/notes 目录）：先按哈希增量同步到本仓库 .agents/notes 再建图')
    ap.add_argument('--out', default=str(OUT_FILE), help='输出 JSON 文件路径')
    args = ap.parse_args()

    local_notes = Path(args.notes_dir) if args.notes_dir else (HERE / '.agents' / 'notes')
    allowed_rel, sync_info = None, None
    if args.cp_from:
        src = Path(args.cp_from).resolve()
        src_notes = src if src.name == 'notes' and (src / 'README.md').exists() else (src / '.agents' / 'notes')
        if not src_notes.is_dir():
            raise SystemExit(f'未找到上游 notes 目录：{src_notes}')
        res = sync_incremental(src_notes, local_notes)
        allowed_rel = {posixpath.join(NOTES_REL, r) for r in res['manifest_rel']}
        sync_info = {
            'mode': 'incremental-sha256',
            'added': len(res['added']),
            'updated': len(res['updated']),
            'unchanged': res['unchanged_count'],
            'removedExcluded': len(res['removed']),
        }
        print(f"增量同步：新增 {sync_info['added']}、更新 {sync_info['updated']}、未变 {sync_info['unchanged']}、源中已移除（本地保留但排除出图）{sync_info['removedExcluded']}")

    if not local_notes.is_dir():
        raise SystemExit(f'未找到本地 notes 目录：{local_notes}（可用 --cp-from 从 dsh 复制）')

    graph = build(local_notes, allowed_rel=allowed_rel, sync_info=sync_info)
    gate(graph)
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(graph, ensure_ascii=False, indent=1) + '\n', encoding='utf-8')

    c = graph['meta']['counts']
    ls = graph['meta']['linkStats']
    print(f"写出 {out_path}：{c['nodes']} 个节点，{c['edges']} 条互引边（共出现 {ls['noteLinkOccurrences']} 次）")
    print(f"  链接对账（总 {ls['totalLinks']}）：笔记互引 {ls['noteLinkOccurrences']}、语言切换/自引 {ls['langSwitchLinks'] + ls['selfLinks']}、"
          f"锚点 {ls['anchorLinks']}、外部 {ls['externalLinks']}、非md链接 {ls['nonMdLinks']}、其他md文件 {ls['fileLinks']}、未解析笔记 {ls['danglingNoteLinks']}")


if __name__ == '__main__':
    main()
