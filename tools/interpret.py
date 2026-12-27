#!/usr/bin/env python3
"""分阶段决策解读（只读决策 Markdown 文档，上下文文档由 data/notes-graph.json 交叉引用边选出，不读代码）：

阶段 1（纯代码）：读取 data/notes-graph.json 的 nodes/edges，按交叉引用方向选目标篇目与关联文档，
                 从 cp 下来的笔记文档（.zh.md 或 .md）读取原文，锁定输入并生成带哈希的输入清单；
阶段 2（模型调用 1）：从原文抽取带逐字引文的事实卡；代码逐字回原文比对，剔除不匹配引文（必要时重试）；
阶段 3（模型调用 2）：只基于已核验事实卡写结构化因果解读，并标注所依据的事实编号；代码校验编号合法后才写入。

提示词在 content/ai-prompts.json 的 interpret 节（extract / synthesize）。
成功写入项目内部目录 interpretations/<noteId>.json（不同笔记各存一个文件、互不覆盖丢失），页面展示最新的一篇；失败不改动已有存档。
用法：python3 -B tools/interpret.py [slug或完整节点id]
"""
import hashlib
import json
import os
import posixpath
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

from summarize import chat

HERE = Path(__file__).resolve().parents[1]
GRAPH = HERE / 'data' / 'notes-graph.json'
CURRENT = HERE / 'content' / 'narrative.json'
ARCHIVE_DIR = HERE / 'interpretations'
PENDING_FILE = HERE / 'data' / 'interpret-pending.json'
PROMPTS = HERE / 'content' / 'ai-prompts.json'
STAGE2_DEBUG = HERE / '.agents' / 'interpret-evidence-last.json'

MAX_1HOP_PRE = 6
MAX_1HOP_POST = 4
MAX_CONTEXT_DOCS = 10
MIN_HOP1_FOR_EXPAND = 4
AUTO_MAX_PER_RUN = int(os.environ.get('INTERPRET_MAX_PER_RUN', '5'))

LIFECYCLE_TO_STATUS = {'implemented': 'i', 'archived': 'a'}


def text_of(value):
    if isinstance(value, list):
        return '\n'.join(str(s) for s in value)
    return str(value or '')


def norm_text(s):
    """用于逐字比对的归一化：去 markdown 链接/标记，并去掉全部空白字符。"""
    s = re.sub(r'\[([^\]]+)\]\([^)]+\)', r'\1', s or '')
    s = s.replace('**', '').replace('`', '').replace('*', '').replace('#', '')
    return re.sub(r'\s+', '', s)


def sha(s):
    return hashlib.sha256(s.encode('utf-8')).hexdigest()[:12]


def ord_date(d):
    return int(str(d).replace('-', ''))


def clean_doc_text(raw):
    """把笔记 Markdown 文档清洗成适合模型阅读的纯文本（去 frontmatter、链接只留文字、保留正文与配置示例）。"""
    s = re.sub(r'^---\n.*?\n---\n', '', raw or '', flags=re.S)
    s = s.replace('```text', '').replace('```yaml', '').replace('```ts', '').replace('```python', '').replace('```', '')
    s = re.sub(r'<(/?)(details|summary|br|a[^>]*)>', '', s)
    s = re.sub(r'\[([^\]]+)\]\([^)]+\)', r'\1', s)
    s = s.replace('`', '')
    s = re.sub(r'\n{3,}', '\n\n', s)
    return s.strip()


def read_doc(node):
    """按图节点元数据读取 cp 下来的中文笔记文档（无中文副本则读英文原件），不读任何代码文件。"""
    rel = node.get('zhPath') or node.get('path')
    p = HERE / rel
    if not p.is_file():
        raise SystemExit(f"图节点对应的笔记文档不存在于本地：{rel}（请先同步 notes-graph）")
    raw = p.read_text(encoding='utf-8')
    clean = clean_doc_text(raw)
    title_m = re.search(r'^#\s+Agent Note:\s*(.+)$', raw, re.M)
    title = (node.get('label') if rel.endswith('.zh.md') else None) or (title_m.group(1).strip() if title_m else node['label'])
    title = title.replace('`', '').strip()
    return title, clean


def load_graph_adjacency():
    graph = json.loads(GRAPH.read_text(encoding='utf-8'))
    by_id = {n['id']: n for n in graph['nodes']}
    out_links, in_links = {nid: [] for nid in by_id}, {nid: [] for nid in by_id}
    for e in graph['edges']:
        s, t = e['source'], e['target']
        if s in by_id and t in by_id and s != t:
            out_links[s].append(t)
            in_links[t].append(s)
    return by_id, out_links, in_links


def select_documents(target_slug='', target_id=None, graph_data=None):
    """阶段 1：从 notes-graph.json 的交叉引用边选目标与上下文文档。"""
    if graph_data is not None:
        by_id, out_links, in_links = graph_data
    else:
        by_id, out_links, in_links = load_graph_adjacency()

    if target_id:
        if target_id not in by_id:
            raise SystemExit(f'目标节点不在 notes-graph.json 中：{target_id}')
        target_node = by_id[target_id]
        t = target_id
    elif target_slug:
        if target_slug in by_id:
            t = target_slug
        else:
            cands = [nid for nid in by_id if nid[11:] == target_slug]
            if len(cands) != 1:
                raise SystemExit(f'slug {target_slug} 匹配到 {len(cands)} 个图节点：{cands}')
            t = cands[0]
        target_node = by_id[t]
    else:
        # 站点账簿只收录 architecture 类；默认选有中文文档的最新 architecture 决策
        candidates = [n for n in by_id.values()
                      if n.get('category') == 'architecture' and n.get('zhPath')]
        if not candidates:
            raise SystemExit('notes-graph.json 中没有带中文文档的 architecture 节点')
        target_node = max(candidates, key=lambda n: (n.get('created') or '', n['id']))
        t = target_node['id']

    status_rank = lambda s: 0 if by_id[s]['lifecycle'] == 'implemented' else 1
    pre1 = list(out_links[t])[:MAX_1HOP_PRE]
    post1 = sorted(in_links[t], key=lambda s: (status_rank(s), -ord_date(by_id[s]['created'])))[:MAX_1HOP_POST]

    chosen = []  # list of (node_id, relation_label)
    seen = {t}

    def add(nid, label):
        if nid not in seen and len(chosen) < MAX_CONTEXT_DOCS and nid in by_id:
            seen.add(nid)
            chosen.append((nid, label))

    for s in pre1:
        add(s, '本篇直接引用的前序笔记')
    for s in post1:
        add(s, '引用本篇的后续笔记')

    hop1_count = len(chosen)
    if hop1_count < MIN_HOP1_FOR_EXPAND:
        seeds = list(pre1) + list(post1)
        cand_pre, cand_post = [], []
        for seed in seeds:
            for r in out_links[seed]:
                if r not in seen and (r, seed) not in cand_pre:
                    cand_pre.append((r, seed))
            for r in sorted(in_links[seed], key=lambda s: (status_rank(s), -ord_date(by_id[s]['created']))):
                if r not in seen and (r, seed) not in cand_post:
                    cand_post.append((r, seed))
        for r, _seed in cand_pre + cand_post:
            add(r, '二跳交叉引用（沿引用链扩展）')

    def make_doc(node, relation):
        title, body = read_doc(node)  # 全文完整输入，不做字数截断
        full_id = node['id']
        short_slug = full_id[11:] if re.match(r'^\d{4}-\d{2}-\d{2}-', full_id) else full_id
        return {
            'id': full_id,
            'slug': short_slug,
            'title': title or full_id,
            'date': node.get('created') or full_id[:10],
            'category': node.get('category') or '',
            'lifecycle': node.get('lifecycle') or '',
            'status': LIFECYCLE_TO_STATUS.get(node.get('lifecycle'), 'r'),
            'path': node.get('path') or '',
            'relation': relation,
            'sha256': sha(body),
            'chars': len(body),
            'body': body,
        }

    target_info = make_doc(target_node, '本次解读的目标笔记')
    ctx_docs = [make_doc(by_id[nid], label) for nid, label in chosen]
    return target_info, ctx_docs


def build_doc_pack(target_info, ctx_docs):
    blocks = []
    all_docs = [target_info] + ctx_docs
    for i, d in enumerate(all_docs):
        body = (f"标题：{d['title']}\n日期与生命周期：{d['date']} / {d['lifecycle']} / 类别 {d['category']}\n"
                f"正文全文：\n{d['body']}")
        blocks.append(f"【文档 D{i}】（{d['relation']}）\n{body}")
        d['doc_id'] = f'D{i}'
        d['norm_full'] = norm_text(body)
    return all_docs, '\n\n'.join(blocks)


def llm_json(messages):
    try:
        return json.loads(chat(messages, structured=True))
    except Exception:
        txt = chat(messages, structured=False)
        s, e = txt.find('{'), txt.rfind('}')
        return json.loads(txt[s:e + 1])


def stage2_extract(pack_text, all_docs, ex_cfg):
    base_user = (text_of(ex_cfg['instruction']) +
                 '\n\n输出 JSON 结构示例：' + json.dumps(ex_cfg['example_json'], ensure_ascii=False) +
                 '\n\n======== 输入文档（只用这些原文） ========\n' + pack_text)
    last_err = ''
    for attempt in range(2):
        user = base_user + (f'\n\n上次抽取存在以下问题，请修正后重新输出：{last_err}' if last_err else '')
        raw = llm_json([
            {'role': 'system', 'content': text_of(ex_cfg['system_prompt'])},
            {'role': 'user', 'content': user},
        ])
        items = raw.get('items') if isinstance(raw, dict) else None
        if not isinstance(items, list) or not items:
            last_err = '返回中没有非空 items 列表'
            continue

        verified, dropped = [], 0
        doc_map = {d['doc_id']: d for d in all_docs}
        for it in items:
            if not isinstance(it, dict):
                dropped += 1
                continue
            quote, fact = text_of(it.get('quote')).strip(), text_of(it.get('fact')).strip()
            qn = norm_text(quote)
            did = text_of(it.get('doc_id')).strip()
            topic = text_of(it.get('topic')).strip() or 'principle'
            if len(qn) < 15 or not fact:
                dropped += 1
                continue
            owner = doc_map.get(did)
            if owner and qn in owner['norm_full']:
                verified.append({'doc_id': did, 'topic': topics_clean(topic), 'fact': fact, 'quote': quote})
            else:
                real = next((d for d in all_docs if qn in d['norm_full']), None)
                if real:
                    verified.append({'doc_id': real['doc_id'], 'topic': topics_clean(topic), 'fact': fact, 'quote': quote})
                else:
                    dropped += 1

        topics = {v['topic'] for v in verified}
        need = {'problem', 'step'}
        step_cnt = sum(1 for v in verified if v['topic'] == 'step')
        if len(verified) >= 10 and need.issubset(topics) and step_cnt >= 3:
            for idx, v in enumerate(verified, 1):
                v['fid'] = f'F{idx}'
            STAGE2_DEBUG.parent.mkdir(parents=True, exist_ok=True)
            STAGE2_DEBUG.write_text(json.dumps({'verified': verified, 'dropped': dropped}, ensure_ascii=False, indent=2))
            return verified, len(items), dropped

        last_err = f'有效事实不足或主题缺失（当前有效 {len(verified)} 条、step 类 {step_cnt} 条、主题集合 {sorted(topics)}，被剔除引文 {dropped} 条）'
        print(f'warn: 阶段 2 第 {attempt + 1} 次校验未过 —— {last_err}', file=sys.stderr)

    raise SystemExit('阶段 2 事实逐字核验两次未通过，已中止，正式文案未改动。')


def topics_clean(t):
    return t if t in ('problem', 'goal', 'step', 'principle', 'alternative', 'cost', 'link') else 'principle'


def clean_for_storage(out, valid_ids):
    errors = []

    def check_refs(refs, label, min_n=1):
        if not isinstance(refs, list) or len([r for r in refs if r in valid_ids]) < min_n or any(r not in valid_ids for r in refs):
            errors.append(f'{label} 的 facts 编号非法或为空：{refs}')

    def req_text(obj, key, label):
        val = obj.get(key) if isinstance(obj, dict) else None
        if not isinstance(val, str) or len(val.strip()) < 15:
            errors.append(f'{label} 的 {key} 文本缺失或过短')

    for k in ('why', 'goal', 'idea', 'context_link'):
        req_text(out.get(k), 'text', k)
        check_refs((out.get(k) or {}).get('facts'), k)

    for k, min_n in (('steps', 4), ('why_it_works', 3), ('tradeoffs', 2)):
        lst = out.get(k)
        if not isinstance(lst, list) or len(lst) < min_n:
            errors.append(f'{k} 条数不足 {min_n}')
            continue
        for i, item in enumerate(lst):
            text_key = 'reason' if k == 'why_it_works' else 'text'
            if not isinstance(item, dict) or len(text_of(item.get(text_key)).strip()) < 15:
                errors.append(f'{k}[{i}] 文本缺失')
            label_key = {'steps': 'label', 'why_it_works': 'problem', 'tradeoffs': 'title'}[k]
            if not isinstance(item, dict) or not text_of(item.get(label_key)).strip():
                errors.append(f'{k}[{i}] 小标题缺失')
            check_refs((item or {}).get('facts'), f'{k}[{i}]')

    if errors:
        raise ValueError('；'.join(errors[:8]))


def to_storage_text(out):
    clean_obj = lambda d: text_of(d.get('text')).strip()
    return {
        'why': clean_obj(out['why']),
        'goal': clean_obj(out['goal']),
        'idea': clean_obj(out['idea']),
        'steps': [{'label': text_of(s['label']).strip(), 'text': text_of(s['text']).strip()} for s in out['steps']],
        'why_it_works': [{'problem': text_of(w['problem']).strip(), 'reason': text_of(w['reason']).strip()} for w in out['why_it_works']],
        'tradeoffs': [{'title': text_of(t['title']).strip(), 'text': text_of(t['text']).strip()} for t in out['tradeoffs']],
        'context_link': clean_obj(out['context_link']),
    }


def stage3_synthesize(pack_text, verified, target_info, syn_cfg):
    facts_text = '\n'.join(
        f"{v['fid']} [{v['topic']} · {v['doc_id']}] 事实：{v['fact']}｜已核验原文：「{v['quote']}」"
        for v in verified
    )
    base_user = (text_of(syn_cfg['instruction']) +
                 '\n\n输出 JSON 结构示例：' + json.dumps(syn_cfg['example_json'], ensure_ascii=False) +
                 f'\n\n======== 已核验事实卡（共 {len(verified)} 条） ========\n' + facts_text +
                 f'\n\n======== 输入文档原文（仅供查语境，不可脱离事实卡另造细节） ========\n' + pack_text)

    valid_ids = {v['fid'] for v in verified}
    last_err = ''
    for attempt in range(2):
        user = base_user + (f'\n\n上次输出存在以下问题，请只修正这些问题后完整重发 JSON：{last_err}' if last_err else '')
        raw = llm_json([
            {'role': 'system', 'content': text_of(syn_cfg['system_prompt'])},
            {'role': 'user', 'content': user},
        ])
        try:
            clean_for_storage(raw, valid_ids)
            return to_storage_text(raw)
        except ValueError as e:
            last_err = str(e)
            print(f'warn: 阶段 3 第 {attempt + 1} 次校验未过 —— {last_err}', file=sys.stderr)
    raise SystemExit('阶段 3 事实引用校验两次未通过，已中止，正式文案未改动。')


def refresh_latest_pointer(archive_dir=ARCHIVE_DIR, current_json=CURRENT):
    """把页面展示槽位 site['最新解读'] 设为当前存档里笔记日期最新的一篇；存档为空则完全不动页面文件。"""
    archive_dir = Path(archive_dir)
    if not archive_dir.is_dir():
        return None
    items = [json.loads(p.read_text(encoding='utf-8')) for p in sorted(archive_dir.glob('*.json'))]
    if not items:
        return None
    latest = max(items, key=lambda x: (x.get('date') or '', x.get('createdAt') or ''))
    cur = json.loads(Path(current_json).read_text(encoding='utf-8'))
    cur.setdefault('site', {})['最新解读'] = latest
    Path(current_json).write_text(json.dumps(cur, ensure_ascii=False, indent=1) + '\n', encoding='utf-8')
    return latest['noteId']


def save_to_project_archive(record, archive_dir=ARCHIVE_DIR, current_json=CURRENT):
    """把单篇解读存到项目内部目录 interpretations/<noteId>.json：不同笔记各存一个文件、互不覆盖。"""
    archive_dir = Path(archive_dir)
    archive_dir.mkdir(parents=True, exist_ok=True)
    out_p = archive_dir / f"{record['noteId']}.json"
    tmp_p = archive_dir / f".{record['noteId']}.json.tmp"
    tmp_p.write_text(json.dumps(record, ensure_ascii=False, indent=1) + '\n', encoding='utf-8')
    tmp_p.replace(out_p)
    refresh_latest_pointer(archive_dir, current_json)
    count = len(list(archive_dir.glob('*.json')))
    return count, out_p


def run_one_note(target_id='', slug='', archive_dir=ARCHIVE_DIR, current_json=CURRENT, cfg=None):
    """单篇完整三阶段流程：全部通过校验后才写新文件；任何失败向外抛，绝不触碰已有存档。"""
    cfg = cfg or json.loads(PROMPTS.read_text())['interpret']
    target_info, ctx_docs = select_documents(target_slug=slug, target_id=target_id)
    all_docs, pack_text = build_doc_pack(target_info, ctx_docs)
    print(f"  锁定输入：《{target_info['title']}》+ 关联文档 {len(ctx_docs)} 篇（全文不截断）")
    for d in all_docs:
        print(f"    {d['doc_id']} {d['date']} [{d['category']}] 《{d['title']}》 [{d['relation']}] 字数={d['chars']}")

    verified, n_raw, n_drop = stage2_extract(pack_text, all_docs, cfg['extract'])
    print(f'  证据核验：摘录 {n_raw} 条，逐字比对通过 {len(verified)} 条（剔除 {n_drop} 条）')

    text_parts = stage3_synthesize(pack_text, verified, target_info, cfg['synthesize'])
    sources = [{
        'doc_id': d['doc_id'], 'slug': d['slug'], 'id': d['id'], 'title': d['title'], 'date': d['date'],
        'category': d['category'], 'lifecycle': d['lifecycle'], 'status': d['status'], 'path': d['path'],
        'relation': d['relation'], 'sha256': d['sha256'], 'chars': d['chars'],
    } for d in all_docs]
    record = {
        'noteId': target_info['id'],
        'slug': target_info['slug'],
        'date': target_info['date'],
        'status': target_info['status'],
        'category': target_info['category'],
        'lifecycle': target_info['lifecycle'],
        'title': target_info['title'],
        'createdAt': datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ'),
        **text_parts,
        'sources': sources,
        'evidence_stats': {'extracted': n_raw, 'verified': len(verified)},
    }
    return save_to_project_archive(record, archive_dir=archive_dir, current_json=current_json)


def load_head_note_ids():
    """读取 git HEAD 提交的 data/arch-notes.json 中已有笔记的完整标识集合（日期-主题）。

    返回 None 表示无 git 基线（如未提交仓库），调用方决定回退策略。
    """
    r = subprocess.run(['git', '-c', f'safe.directory={HERE}', '-C', str(HERE), 'show', 'HEAD:data/arch-notes.json'],
                       capture_output=True, text=True, check=False)
    if r.returncode != 0:
        print(f'warn: 读取 HEAD:data/arch-notes.json 失败（{r.stderr.strip()[:120]}），无 git 基线', file=sys.stderr)
        return None
    try:
        d = json.loads(r.stdout)
        return {f"{x['d']}-{x['n']}" for x in d.get('notes', [])}
    except Exception:
        return None


def load_pending(pending_file=PENDING_FILE):
    p = Path(pending_file)
    if not p.is_file():
        return []
    try:
        d = json.loads(p.read_text(encoding='utf-8'))
        return [x for x in d.get('pending', []) if isinstance(x, str)]
    except Exception as e:
        print(f'warn: 待重试清单读取失败（{e}），按空清单处理', file=sys.stderr)
        return []


def save_pending(ids, pending_file=PENDING_FILE):
    p = Path(pending_file)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({'pending': sorted(set(ids))}, ensure_ascii=False, indent=1) + '\n', encoding='utf-8')


def auto_select_targets(archive_dir=ARCHIVE_DIR, by_id=None, pending_file=PENDING_FILE):
    """选出本轮自动解读目标：(HEAD 相对上游新增 并集 待重试清单) 中仍未存档的架构笔记。

    历史文件绝不覆盖（已有 interpretations/<id>.json 一律排除）。
    返回 (本轮执行列表, 全部待处理候选列表)。候选全集用于写回剩余 pending（失败与溢出下轮重试）。
    """
    if by_id is None:
        by_id, _, _ = load_graph_adjacency()
    arch_ids = sorted(nid for nid, n in by_id.items()
                      if n.get('category') == 'architecture' and n.get('zhPath'))
    arch_set = set(arch_ids)
    head_ids = load_head_note_ids()
    if head_ids is not None:
        fresh = [nid for nid in arch_ids if nid not in head_ids]
        basis = 'git HEAD 新增 + 待重试清单'
    else:
        fresh = arch_ids[-20:]  # 无 git 基线时只看最近一小批未存档笔记，避免全库补算
        basis = '无 git 基线（最近未存档）+ 待重试清单'
    prev_pending = load_pending(pending_file)
    combined = {nid for nid in (fresh + prev_pending) if nid in arch_set}
    unarchived = sorted(
        (nid for nid in combined if not (Path(archive_dir) / f'{nid}.json').is_file()),
        key=lambda nid: (by_id[nid].get('created') or '', nid),
        reverse=True,
    )
    targets = unarchived[:AUTO_MAX_PER_RUN]
    print(f'自动选文依据：{basis}；新增候选 {len(fresh)}、遗留待重试 {len(prev_pending)}、合计待处理 {len(unarchived)}、本轮执行 {len(targets)}')
    return targets, unarchived


def run_auto(dry_run=False, archive_dir=ARCHIVE_DIR, current_json=CURRENT, pending_file=PENDING_FILE):
    """CI 自动模式：生成新入库决策解读并跨天续跑失败/溢出项。

    任何单篇失败只记警告、不覆盖已有文件、不阻断后续同步与发布；失败与未执行候选写回 pending 清单下轮重试。
    """
    archive_dir = Path(archive_dir)
    by_id, _, _ = load_graph_adjacency()
    targets, all_candidates = auto_select_targets(archive_dir=archive_dir, by_id=by_id, pending_file=pending_file)
    if not all_candidates:
        print('无新增或待重试的未存档决策笔记，跳过解读生成（不改动任何已有文件）')
        return 0
    if dry_run:
        print('[dry-run] 本轮将解读：', targets)
        print('[dry-run] 处理后仍留待下轮：', [x for x in all_candidates if x not in targets])
        return 0

    def write_output(key, value):
        gh_out = os.environ.get('GITHUB_OUTPUT')
        if gh_out:
            with open(gh_out, 'a', encoding='utf-8') as f:
                f.write(f'{key}={str(value).lower()}\n')

    ok, failed, created = [], [], []
    for nid in targets:
        # 二次防线：进入前再确认文件不存在，历史文件绝不覆盖
        if (archive_dir / f'{nid}.json').is_file():
            print(f'跳过已存在存档：{nid}')
            ok.append(nid)
            continue
        print(f'-- 开始解读 {nid} --')
        try:
            _, out_p = run_one_note(target_id=nid, archive_dir=archive_dir, current_json=current_json)
            ok.append(nid)
            created.append(nid)
            print(f'完成并存档：{out_p.name}')
        except (Exception, SystemExit) as e:
            failed.append(nid)
            print(f'warn: {nid} 解读失败（{e}），保留已有存档、记入待重试清单，不影响后续数据同步与发布', file=sys.stderr)

    remaining = [nid for nid in all_candidates if nid not in ok]
    try:
        save_pending(remaining, pending_file=pending_file)
    except Exception as e:
        print(f'warn: 写入待重试清单失败（{e}）', file=sys.stderr)
    shown = None
    try:
        shown = refresh_latest_pointer(archive_dir=archive_dir, current_json=current_json)
    except Exception as e:
        print(f'warn: 刷新页面最新解读指针失败（{e}），保留页面原有文件、继续正常退出', file=sys.stderr)
    write_output('produced', bool(created))
    print(f'自动解读结束：本轮新存档 {len(created)} 篇（成功合计 {len(ok)}），失败 {len(failed)} 篇；遗留待重试 {len(remaining)} 篇；页面展示存档 {shown}。流程正常结束。')
    return 0


def main():
    argv = sys.argv[1:]
    if '--auto' in argv:
        rc = run_auto(dry_run='--dry-run' in argv)
        sys.exit(rc)
    slug = next((a for a in argv if not a.startswith('--')), '')
    _, out_p = run_one_note(slug=slug)
    # 手动成功的篇目若曾在待重试清单中，一并清除
    nid = out_p.stem
    pend = [x for x in load_pending() if x != nid]
    if pend != load_pending():
        save_pending(pend)
    shown = json.loads(CURRENT.read_text(encoding='utf-8'))['site']['最新解读']['noteId']
    print(f'手动解读完成，存档文件 {out_p.name}，当前页面展示最新存档：{shown}')


if __name__ == '__main__':
    main()
