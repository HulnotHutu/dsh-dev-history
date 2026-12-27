#!/usr/bin/env python3
"""交叉引用提取工具模块（纯 Python 标准库）。

职责：扫描一组 Markdown 文档原件，识别正文中的显式内联链接，解析相对路径并分类过滤，
输出聚合后的有向互引边（含出现次数与所在章节）以及可对账的链接统计。

默认约定（可参数覆盖）：
  - 节点文件准入：文件名匹配 `YYYY-MM-DD-名称.md` 且非 `.zh.md` 副本；
  - 链接提取：剔除代码围栏（``` / ~~~）后匹配 `[文字](地址)`，不识别纯文本提及或裸 URL；
  - 路径解析：按源文件所在目录做精确相对路径归一化，`.zh.md` 目标归并到对应 `.md` 原件；
  - 边方向：`source -> target` 表示 source 引用 target；同一对文档合并为一条边并累计 count。
"""
import hashlib
import json
import posixpath
import re
import shutil
from collections import Counter, defaultdict
from pathlib import Path

LINK = re.compile(r'\[[^\[\]]*(?:\[[^\[\]]*\][^\[\]]*)*\]\(\s*<?([^<>\s)]+)>?(?:\s+"[^"]*")?\s*\)')
EXTERNAL = ('http://', 'https://', 'mailto:', 'ftp://')
DEFAULT_NOTE_NAME = re.compile(r'^\d{4}-\d{2}-\d{2}-.+\.md$')

STAT_KEYS = (
    'totalLinks', 'externalLinks', 'anchorLinks', 'langSwitchLinks', 'nonMdLinks',
    'selfLinks', 'docLinkOccurrences', 'danglingDocLinks', 'otherMdLinks',
)


def strip_fences(text):
    """剔除 ``` 或 ~~~ 围栏中的行，保留其余行原文。"""
    out, fenced = [], False
    for line in text.split('\n'):
        if line.lstrip().startswith(('```', '~~~')):
            fenced = not fenced
            continue
        if not fenced:
            out.append(line)
    return '\n'.join(out)


def default_note_name(filename):
    return bool(DEFAULT_NOTE_NAME.match(filename)) and not filename.endswith('.zh.md')


def resolve_target(src_rel, target_part, root_prefix):
    """把链接里的目标部分解析为归一化逻辑路径（posix 风格）。"""
    if target_part.startswith('/'):
        return posixpath.normpath(target_part.lstrip('/'))
    if root_prefix and target_part.startswith(root_prefix + '/'):
        return posixpath.normpath(target_part)
    return posixpath.normpath(posixpath.join(posixpath.dirname(src_rel), target_part))


def sha256_file(p):
    return hashlib.sha256(Path(p).read_bytes()).hexdigest()


def sync_incremental(src_dir, dst_dir, state_file=None, include=None):
    """增量复制文档：只写新增或内容变化的文件，未变文件保持原样（保留 mtime），不删除任何文件。

    - 用 SHA-256 比较源与目标内容（不依赖 mtime，避免 git checkout / cp 刷新时间戳造成误判）；
    - 源目录本次不再包含、但上次清单里有的文件记入 removed（本地残留保留在磁盘，不物理删除），
      返回的 manifest_rel 仅含本次源目录真实文件，调用方据此过滤即可彻底排除残留影响；
    - 状态清单默认写 dst_dir.parent / '.notes-sync-manifest.json'（位于 .agents/ 内，被 gitignore）。

    返回 dict：{added, updated, unchanged, removed, unchanged_count, manifest_rel}
      added / updated / removed 为相对路径列表；unchanged 为未变文件数；manifest_rel 为本次源文件相对路径列表。
    """
    src_dir, dst_dir = Path(src_dir), Path(dst_dir)
    state_file = Path(state_file) if state_file else (dst_dir.parent / '.notes-sync-manifest.json')
    keep = include or (lambda rel: True)

    prev_files = {}
    if state_file.is_file():
        prev_files = json.loads(state_file.read_text(encoding='utf-8')).get('files', {})

    cur_files = {}
    for p in sorted(src_dir.rglob('*')):
        if not p.is_file():
            continue
        rel = p.relative_to(src_dir).as_posix()
        if keep(rel):
            cur_files[rel] = sha256_file(p)

    added, updated, unchanged = [], [], []
    for rel, h in cur_files.items():
        dst_p = dst_dir / rel
        if not dst_p.is_file():
            dst_p.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src_dir / rel, dst_p)
            added.append(rel)
        else:
            if sha256_file(dst_p) != h:
                shutil.copyfile(src_dir / rel, dst_p)
                updated.append(rel)
            else:
                unchanged.append(rel)  # 内容相同，不重写、不动 mtime

    removed = sorted(r for r in prev_files if r not in cur_files)

    state_file.parent.mkdir(parents=True, exist_ok=True)
    state_file.write_text(json.dumps({'version': 1, 'files': cur_files}, ensure_ascii=False, indent=1) + '\n',
                          encoding='utf-8')
    return {
        'added': added,
        'updated': updated,
        'unchanged_count': len(unchanged),
        'removed': removed,
        'manifest_rel': sorted(cur_files),
    }


def build_cross_references(root_dir, root_prefix='', is_doc_name=None, id_of=None, is_doc_rel=None):
    """提取目录下文档交叉引用关系。

    参数：
      root_dir:    文档根目录（Path）
      root_prefix: 该根目录对应的逻辑前缀（如 `.agents/notes`）；默认与目录相对结构一致，
                   若文档链接以仓库相对前缀开头也能正确识别。一般传逻辑目录名即可。
      is_doc_name: 准入文件名判断函数 filename -> bool；None 时用默认日期笔记规则。
      is_doc_rel:  可选的准入相对路径判断函数 rel_path -> bool，用于按源快照清单过滤本地残留文件。
      id_of:       rel_path -> 节点 id；默认取文件主体（不含 .md 的 basename）。

    返回 dict：
      ids_of_rel:  {rel_path: node_id}
      rel_of_id:   {node_id: rel_path}
      edges:       [{source, target, count, sections}]（已排序、无自环、端点均有效）
      stats:       链接分类计数（满足守恒：totalLinks == 各桶之和）
      dangling:    {未解析目标 basename: 次数}
    """
    root_dir = Path(root_dir)
    check_name = is_doc_name or default_note_name
    mk_id = id_of or (lambda rel: posixpath.basename(rel)[:-3])
    prefix = root_prefix if root_prefix is not None else ''

    def rel_of(p):
        return posixpath.join(prefix, p.relative_to(root_dir).as_posix()) if prefix else p.relative_to(root_dir).as_posix()

    files = sorted(p for p in root_dir.rglob('*.md')
                   if not p.name.endswith('.zh.md') and check_name(p.name)
                   and (is_doc_rel is None or is_doc_rel(rel_of(p))))

    rel_paths = []
    for p in files:
        rel = posixpath.join(prefix, p.relative_to(root_dir).as_posix()) if prefix else p.relative_to(root_dir).as_posix()
        rel_paths.append(rel)
    rel_set = set(rel_paths)

    ids_of_rel, rel_of_id = {}, {}
    for rel in rel_paths:
        nid = mk_id(rel)
        if nid in rel_of_id:
            raise ValueError(f'节点 id 重名：{nid}（{rel_of_id[nid]} 与 {rel}）')
        ids_of_rel[rel] = nid
        rel_of_id[nid] = rel

    edge_agg = defaultdict(lambda: {'count': 0, 'sections': set()})
    stats = Counter({k: 0 for k in STAT_KEYS})
    dangling = Counter()

    for src_rel in sorted(rel_paths):
        text = strip_fences((root_dir / Path(src_rel[len(prefix):].lstrip('/') if prefix else src_rel)).read_text(encoding='utf-8'))
        heading = None
        for line in text.split('\n'):
            hm = re.match(r'^##\s+(.+)$', line)
            if hm:
                heading = hm.group(1).strip()
                continue
            for m in LINK.finditer(line):
                raw = m.group(1).strip()
                stats['totalLinks'] += 1
                if raw.startswith(EXTERNAL):
                    stats['externalLinks'] += 1
                    continue
                target_part = raw.partition('#')[0]
                if not target_part:
                    stats['anchorLinks'] += 1
                    continue
                norm_rel = resolve_target(src_rel, target_part, prefix)
                if norm_rel.endswith('.zh.md'):
                    norm_rel = norm_rel[:-len('.zh.md')] + '.md'
                    if norm_rel == src_rel:
                        stats['langSwitchLinks'] += 1
                        continue
                if not norm_rel.endswith('.md'):
                    stats['nonMdLinks'] += 1
                    continue
                if norm_rel in rel_set:
                    if norm_rel == src_rel:
                        stats['selfLinks'] += 1
                        continue
                    e = edge_agg[(src_rel, norm_rel)]
                    e['count'] += 1
                    e['sections'].add(heading or '(正文头部)')
                    stats['docLinkOccurrences'] += 1
                elif prefix and norm_rel.startswith(prefix + '/') and check_name(posixpath.basename(norm_rel)):
                    stats['danglingDocLinks'] += 1
                    dangling[posixpath.basename(norm_rel)] += 1
                else:
                    stats['otherMdLinks'] += 1

    edges = []
    for (s_rel, t_rel), info in sorted(edge_agg.items()):
        edges.append({
            'source': ids_of_rel[s_rel],
            'target': ids_of_rel[t_rel],
            'count': info['count'],
            'sections': sorted(info['sections']),
        })

    total_accounted = sum(stats[k] for k in STAT_KEYS if k != 'totalLinks')
    stats['totalAccounted'] = total_accounted
    if stats['totalLinks'] != total_accounted:
        raise ValueError(f"链接对账不平：totalLinks={stats['totalLinks']}，分类合计={total_accounted}")

    return {
        'ids_of_rel': ids_of_rel,
        'rel_of_id': rel_of_id,
        'edges': edges,
        'stats': dict(stats),
        'dangling': dict(dangling),
    }
