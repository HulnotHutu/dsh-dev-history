#!/usr/bin/env python3
"""单篇决策 AI 解读：让模型通读最新（或指定 slug）决策全文、关联前序笔记与模块 README，
按“起因/目的/整体思路/流程步骤/为什么有效/取舍风险/链条位置”生成辅助理解稿。

提示词存放在 content/ai-prompts.json 的 interpret 键，不写死在代码里。
结果写入 content/narrative.json 的 site['最新解读']（本地构建后即进入预览，不自动 Git 提交）。
用法：python3 -B tools/interpret.py [slug]
"""
import base64
import json
import re
import sys
import urllib.request
from pathlib import Path

from summarize import chat

HERE = Path(__file__).resolve().parents[1]
DATA = HERE / 'data' / 'arch-notes.json'
CURRENT = HERE / 'content' / 'narrative.json'
PROMPTS = HERE / 'content' / 'ai-prompts.json'
REPO_CONTENTS_API = 'https://api.github.com/repos/deepseek-ai/deepseek-harness/contents/'


def text_of(value):
    if isinstance(value, list):
        return '\n'.join(str(s) for s in value)
    return str(value or '')


def fetch_pkg_readme(rel_path):
    """通过 GitHub Contents API 拉取上游 master 上的包 README 原文，失败时返回空字符串。"""
    url = REPO_CONTENTS_API + rel_path + '?ref=master'
    req = urllib.request.Request(url, headers={'Accept': 'application/vnd.github+json',
                                               'User-Agent': 'dsh-dev-history-interpreter'})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            d = json.loads(r.read())
        raw = base64.b64decode(d['content']).decode('utf-8', errors='replace')
    except Exception as e:
        print(f'warn: 拉取模块文档失败 {rel_path} —— {e}', file=sys.stderr)
        return ''
    raw = re.sub(r'^---\n.*?\n---\n', '', raw, flags=re.S)
    raw = re.sub(r'\[([^\]]+)\]\([^)]+\)', r'\1', raw)
    raw = re.sub(r'<[^>]+>', '', raw)
    raw = re.sub(r'```[a-z]*\n', '', raw).replace('```', '')
    return raw[:6500]


def build_context(slug):
    data = json.loads(DATA.read_text())
    notes = {x['n']: x for x in data['notes']}
    if slug:
        target = notes[slug]
    else:
        candidates = [x for x in data['notes'] if (x.get('zh') or {}).get('dc')]
        target = sorted(candidates, key=lambda x: (x['d'], x['n']))[-1]
    zh = target.get('zh') or {}
    status_map = {'a': '已封存（历史归档，可能不代表当前实现）', 'i': '现行', 'r': '仅远端'}

    parts = [
        f"笔记标题：{zh.get('t') or target['en'].get('t')}",
        f"提出日期：{target['d']}；状态：{status_map.get(target['s'], target['s'])}",
        f"笔记标识 slug：{target['n']}",
        '\n【起因原文】\n' + (zh.get('p') or target['en'].get('p') or ''),
        '\n【决策原文】\n' + (zh.get('dc') or target['en'].get('dc') or ''),
        '\n【备选与落选原文】\n' + (zh.get('alt') or target['en'].get('alt') or ''),
        '\n【代价原文】\n' + (zh.get('cs') or target['en'].get('cs') or ''),
    ]

    rel_slugs = []
    for ref in (zh.get('out') or []):
        if ref in notes and ref != target['n'] and ref not in rel_slugs:
            rel_slugs.append(ref)
    if rel_slugs:
        rel_blocks = []
        for r in rel_slugs[:3]:
            rz = notes[r].get('zh') or {}
            rel_blocks.append(
                f"关联笔记《{rz.get('t') or r}》（{notes[r]['d']}，slug: {r}）：\n"
                f"动机：{rz.get('p') or ''}\n决策要点：{(rz.get('dc') or '')[:900]}"
            )
        parts.append('\n【正文中直接引用的关联决策笔记】\n' + '\n\n'.join(rel_blocks))

    readme_paths = []
    dc_raw = zh.get('dc') or ''
    for m in re.finditer(r'\]\((?:\.\./)+((?:packages|apps)/[^)\s]+\.zh\.md)\)', dc_raw):
        pth = m.group(1)
        if pth not in readme_paths:
            readme_paths.append(pth)
    readmes = []
    for pth in readme_paths[:2]:
        content = fetch_pkg_readme(pth)
        if content:
            readmes.append(f"模块文档 {pth} 摘录：\n{content}")
    if readmes:
        parts.append('\n【方案对应模块的说明文档（辅助理解机制细节）】\n' + '\n\n'.join(readmes))

    return target, '\n'.join(parts), rel_slugs


def main():
    slug = sys.argv[1] if len(sys.argv) > 1 and not sys.argv[1].startswith('--') else ''
    cfg = json.loads(PROMPTS.read_text())['interpret']
    target, context, rel_slugs = build_context(slug)

    user = (text_of(cfg['common_rules']) if cfg.get('common_rules') else '') + '\n\n' + text_of(cfg['instruction']) \
        + '\n\n输出 JSON 结构示例：' + json.dumps(cfg['example_json'], ensure_ascii=False) \
        + '\n\n======== 给定材料 ========\n' + context
    messages = [
        {'role': 'system', 'content': text_of(cfg['system_prompt'])},
        {'role': 'user', 'content': user},
    ]
    try:
        out = json.loads(chat(messages, structured=True))
    except Exception:
        txt = chat(messages, structured=False)
        s, e = txt.find('{'), txt.rfind('}')
        out = json.loads(txt[s:e + 1])

    required = ('why', 'goal', 'idea', 'steps', 'why_it_works', 'tradeoffs', 'context_link')
    missing = [k for k in required if k not in out]
    if missing or not isinstance(out.get('steps'), list) or not out['steps']:
        raise SystemExit(f'AI 解读输出缺少必要字段：{missing}')

    cur = json.loads(CURRENT.read_text())
    zh = target.get('zh') or {}
    cur.setdefault('site', {})['最新解读'] = {
        'slug': target['n'],
        'date': target['d'],
        'status': target['s'],
        'title': (zh.get('t') or target['en'].get('t') or target['n']).replace('`', ''),
        'rel_slugs': rel_slugs[:3],
        'why': out['why'],
        'goal': out['goal'],
        'idea': out['idea'],
        'steps': out['steps'],
        'why_it_works': out['why_it_works'],
        'tradeoffs': out['tradeoffs'],
        'context_link': out['context_link'],
    }
    CURRENT.write_text(json.dumps(cur, ensure_ascii=False, indent=1) + '\n')
    print(f"已生成解读 -> site['最新解读']：{target['n']}（{target['d']}）")


if __name__ == '__main__':
    main()
