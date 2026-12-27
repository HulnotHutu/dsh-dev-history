#!/usr/bin/env python3
"""AI 总结层：从 data/arch-notes.json 生成 content/narrative.json 的草稿。

流程：把每月/每区域的紧凑语料（日期、slug、中文标题、状态、被引用数）连同现状文案
交给 DeepSeek 官方 API（OpenAI 兼容接口，密钥取环境变量 DEEPSEEK_API_KEY），逐段重写叙事与精选决策注释；
输出 content/narrative.draft.json 供人工校订——不直接覆盖正式文件。

约束：
  - items 的 slug 只能从数据清单中选择（草稿校验，运行时还有二次降级）；
  - 篇数等统计数字不进叙事（页面另行显示），避免快照数字漂移；
  - site 与 glossary 两节不属于总结对象，原样保留。
用法：python3 tools/summarize.py [--apply]
  无参数：调 AI 重新生成 content/narrative.draft.json；
  --apply：不再调 AI，把已评审的草稿写入 content/narrative.json（保留 .bak）。
"""
import json
import os
import random
import time
import urllib.error
import urllib.request
import re
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parents[1]
DATA = HERE / 'data' / 'arch-notes.json'
CURRENT = HERE / 'content' / 'narrative.json'
DRAFT = HERE / 'content' / 'narrative.draft.json'

# 提示词与代码解耦：全部提示词与输出示例存于配置文件，代码只做加载、校验与拼装。
# 可用环境变量 AI_PROMPTS_FILE 指定另一份配置路径（用于试验新提示词而不改仓库文件）。
PROMPTS_FILE = HERE / 'content' / 'ai-prompts.json'
PROMPT_TASK_KINDS = ('phase', 'region')
_PROMPTS_CACHE = None


def _prompt_text(value, label):
    if isinstance(value, str) and value.strip():
        return value
    if isinstance(value, list) and value and all(isinstance(s, str) for s in value):
        return '\n'.join(value)
    raise SystemExit(f'提示词配置字段 {label} 必须是非空字符串或字符串数组')


def load_prompts():
    """从 JSON 配置加载提示词并校验必要字段；不在代码里保留兜底提示词，避免配置未生效却难以察觉。"""
    path = Path(os.environ.get('AI_PROMPTS_FILE') or PROMPTS_FILE)
    if not path.is_file():
        raise SystemExit(f'提示词配置文件不存在：{path}')
    try:
        cfg = json.loads(path.read_text(encoding='utf-8'))
    except json.JSONDecodeError as e:
        raise SystemExit(f'提示词配置不是合法 JSON：{path}（{e}）')
    if not isinstance(cfg, dict):
        raise SystemExit(f'提示词配置顶层必须是 JSON 对象：{path}')
    try:
        out = {'system_prompt': _prompt_text(cfg.get('system_prompt'), 'system_prompt'),
               'common_rules': _prompt_text(cfg.get('common_rules'), 'common_rules'),
               'tasks': {}}
        tasks = cfg.get('tasks')
        if not isinstance(tasks, dict):
            raise SystemExit('提示词配置缺少对象字段 tasks')
        for kind in PROMPT_TASK_KINDS:
            t = tasks.get(kind)
            if not isinstance(t, dict) or 'example_json' not in t:
                raise SystemExit(f'提示词配置缺少 tasks.{kind} 或其 example_json')
            example_text = json.dumps(t['example_json'], ensure_ascii=False)
            if '{' not in example_text or len(example_text) < 5:
                raise SystemExit(f'tasks.{kind}.example_json 必须是 JSON 对象示例')
            out['tasks'][kind] = {
                'instruction': _prompt_text(t.get('instruction'), f'tasks.{kind}.instruction'),
                'example_text': example_text,
            }
    except SystemExit:
        raise
    except Exception as e:
        raise SystemExit(f'提示词配置解析失败：{path}（{e}）')
    return out


def prompts():
    global _PROMPTS_CACHE
    if _PROMPTS_CACHE is None:
        _PROMPTS_CACHE = load_prompts()
    return _PROMPTS_CACHE

# DeepSeek 官方 OpenAI 兼容接口 + response_format: json_object（结构化输出）。
# 约束：messages 里须含 "JSON" 字样；不设 max_tokens（防 JSON 截断）；模型不支持时降级重试。
# 密钥只认 DEEPSEEK_API_KEY 环境变量（CI 由 secrets.DEEPSEEK_API_KEY 注入），不读本地私有配置文件。
# 默认模型 deepseek-flash；如需临时换模型用 DEEPSEEK_MODEL 环境变量覆盖，不改代码。
MODEL = os.environ.get('DEEPSEEK_MODEL', 'deepseek-flash')
BASE_URL = os.environ.get('DEEPSEEK_BASE_URL', 'https://api.deepseek.com')
AI_TIMEOUT = int(os.environ.get('DEEPSEEK_TIMEOUT', '180'))
# 阶段/区域任务彼此独立，并发调 AI；默认 4 路避免瞬时并发过高触发限流。
PARALLEL = int(os.environ.get('DEEPSEEK_PARALLEL', '4'))
# 瞬时故障（超时、连接失败、限流、5xx）重试次数；默认首次失败后最多再重试 3 次。
MAX_RETRIES = int(os.environ.get('DEEPSEEK_MAX_RETRIES', '3'))
RETRY_BASE_DELAY = float(os.environ.get('DEEPSEEK_RETRY_DELAY', '5'))
# 可重试的 HTTP 状态码；401 鉴权失败、402 余额不足与普通 400 参数错误不重试。
RETRYABLE_HTTP = {408, 409, 429, 500, 502, 503, 504}


def endpoint():
    return BASE_URL.rstrip('/') + '/chat/completions'


def api_key():
    key = os.environ.get('DEEPSEEK_API_KEY', '').strip()
    if not key:
        sys.exit('未找到 DEEPSEEK_API_KEY：请设置环境变量 DEEPSEEK_API_KEY')
    return key


def retry_delay(attempt, err=None):
    """指数退避加随机抖动；429 响应带 Retry-After 秒数时优先采用。"""
    if isinstance(err, urllib.error.HTTPError) and err.headers:
        ra = err.headers.get('Retry-After')
        if ra:
            try:
                return min(float(ra), 120.0)
            except ValueError:
                pass
    return min(RETRY_BASE_DELAY * (2 ** attempt) + random.uniform(0, 3), 60.0)


def chat(messages, structured):
    body = {'model': MODEL, 'messages': [{'role': 'system', 'content': prompts()['system_prompt']}] + messages}
    if structured:
        body['response_format'] = {'type': 'json_object'}
    for attempt in range(MAX_RETRIES + 1):
        # 每次重试重建 Request，避免复用已失败的连接状态。
        req = urllib.request.Request(endpoint(), data=json.dumps(body).encode(),
                                     headers={'Authorization': 'Bearer ' + api_key(),
                                              'Content-Type': 'application/json'})
        err, retryable = None, True
        try:
            # 默认单次超时 180 秒，超时可通过 DEEPSEEK_TIMEOUT 调整。
            with urllib.request.urlopen(req, timeout=AI_TIMEOUT) as r:
                resp = json.loads(r.read())
            content = resp['choices'][0]['message']['content']
            if not isinstance(content, str) or not content.strip():
                raise ValueError('模型返回空内容')
            return content
        except urllib.error.HTTPError as e:
            # 429 限流与 5xx 等服务端错误可重试；其余 HTTP 错误（如 response_format 不支持的 400、
            # 鉴权失败的 401/403）原样抛出，保留上层 response_format 降级能力。
            err = e
            retryable = e.code in RETRYABLE_HTTP
        except (urllib.error.URLError, TimeoutError, ConnectionError,
                ValueError, KeyError, IndexError, TypeError) as e:
            # 网络连接/超时、响应体非合法 JSON、响应字段缺失或为空内容均视为可重试异常。
            err = e
        if not retryable:
            if isinstance(err, urllib.error.HTTPError):
                raise err
            raise RuntimeError(f'LLM 接口调用失败：{err}') from err
        if attempt >= MAX_RETRIES:
            raise RuntimeError(f'LLM 接口重试 {MAX_RETRIES} 次后仍失败：{err}') from err
        delay = retry_delay(attempt, err)
        if isinstance(err, urllib.error.HTTPError):
            err.close()
        print(f'warn: LLM 调用失败（{err}），{delay:.1f}s 后重试（第 {attempt + 1}/{MAX_RETRIES} 次）',
              file=sys.stderr)
        time.sleep(delay)


def call_ai(kind, payload):
    """按任务类型 kind（phase/region）从配置拼装提示词调 DeepSeek API；不支持 response_format 时降级为普通调用再剥壳。"""
    cfg = prompts()
    task_cfg = cfg['tasks'][kind]
    user = (cfg['common_rules'] + '\n\n' + task_cfg['instruction'] +
            '\n\n输出 JSON 结构示例：' + task_cfg['example_text'])
    user += '\n\n' + payload
    messages = [{'role': 'user', 'content': user}]
    try:
        return json.loads(chat(messages, structured=True))
    except urllib.error.HTTPError as e:
        detail = e.read().decode(errors='replace')[:200]
        if 'response_format' not in detail and e.code != 400:
            raise
        print('warn: 端点不支持 response_format，降级为普通调用', file=sys.stderr)
    text = chat(messages, structured=False).strip()
    fence = re.search(r'```(?:json)?\s*(\{[\s\S]*\})\s*```', text)
    if fence:
        text = fence.group(1)
    start, end = text.find('{'), text.rfind('}')
    if start == -1 or end == -1:
        raise RuntimeError('AI 输出中没有 JSON：' + text[:200])
    return json.loads(text[start:end + 1])


def brief_bg(note, limit=130):
    """提取笔记的问题背景（zh.p 开头一段），压平换行与代码标记，供模型理解具体动机。"""
    zh = note.get('zh') or {}
    p = re.sub(r'\s+', ' ', (zh.get('p') or '').replace('`', '')).strip()
    if len(p) > limit:
        p = p[:limit] + '…'
    return p


def corpus(notes, counts, with_bg=True):
    """紧凑语料：每篇一行（日期/slug/状态/被引用数/中文标题），with_bg 时附问题背景摘录。"""
    lines = []
    for x in notes:
        zt = (counts.get('_zt', {}).get(x['n']) or x['en'].get('t') or x['n'])
        s = {'a': '已封存', 'i': '现行', 'r': '仅远端'}[x['s']]
        line = f"{x['d']} {x['n']} [{s}] —— {zt}"
        if with_bg:
            bg = brief_bg(x)
            if bg:
                line += f"\n  问题背景：{bg}"
        lines.append(line)
    return '\n'.join(lines)


ZWSP = '\u200B'


def clean_text(s):
    """格式化一段 AI 文本：去零宽字符/markdown 残留，折叠空白，单个 em dash 规范为 ——。"""
    s = (s or '').replace(ZWSP, '')
    s = re.sub(r'\[([^\]]+)\]\([^)]*\)', r'\1', s)
    s = s.replace('**', '').replace('`', '').replace('#', '')
    s = re.sub(r'\s+', ' ', s).strip()
    s = re.sub(r'(?<!—)—(?!—)', '——', s)
    return s


def normalize_points(raw):
    """整理 AI 输出的分点列表：只保留 label 与 text 均非空的条目并做文本清洗。"""
    pts = []
    if isinstance(raw, list):
        for it in raw:
            if not isinstance(it, dict):
                continue
            label = clean_text(it.get('label'))
            text = clean_text(it.get('text'))
            if label and text:
                pts.append({'label': label, 'text': text})
    return pts


def _check_summary_fields(owner, label, issues):
    lead = owner.get('lead') or ''
    if not (30 <= len(lead) <= 100):
        issues.append(f"[{label}] lead 长度 {len(lead)} 字，建议 45-75 字")
    pts = owner.get('points') or []
    if not (3 <= len(pts) <= 4):
        issues.append(f"[{label}] points 条数为 {len(pts)}，建议 3-4 条")
    for pt in pts:
        if len(pt['label']) > 10:
            issues.append(f"[{label}] 分点小标题偏长({len(pt['label'])}字)：{pt['label']}")
        if not (30 <= len(pt['text']) <= 100):
            issues.append(f"[{label}] 分点「{pt['label']}」长度 {len(pt['text'])} 字，建议 50-85 字")


def normalize_draft(draft, notes, current):
    """slug 对账 + 格式化。返回 (draft, 需人工关注列表)。"""
    issues = []
    d_month = {x['n']: x['d'][:7] for x in notes}
    known = set(d_month)
    cur_name = {p['key']: p['name'] for p in current.get('phases', [])}

    for p in draft['phases']:
        p['name'] = cur_name.get(p['key'], p['name'])
        p['lead'] = clean_text(p.get('lead'))
        p['points'] = normalize_points(p.get('points'))
        if p.get('para'):
            p['para'] = clean_text(p.get('para'))
        else:
            p.pop('para', None)
        p['note'] = clean_text(p.get('note'))
        seen, keep, misplaced = set(), [], []
        for it in p.get('items', []):
            slug = it.get('slug', '').strip()
            if slug not in known:
                issues.append(f"[{p['name']}] 未知 slug 已剔除：{slug}")
                continue
            if slug in seen:
                issues.append(f"[{p['name']}] 重复条目已去重：{slug}")
                continue
            seen.add(slug)
            it = {'slug': slug, 'gloss': clean_text(it.get('gloss'))}
            if len(it['gloss']) > 40:
                issues.append(f"[{p['name']}] gloss 超长({len(it['gloss'])}字)需人工改写：{slug}")
            month = d_month[slug]
            if month != p['key']:
                misplaced.append(it)
                continue
            keep.append(it)
        if misplaced:
            by_target = {}
            for it in misplaced:
                by_target.setdefault(d_month[it['slug']], []).append(it)
            for tm, items in by_target.items():
                tgt = next((q for q in draft['phases'] if q['key'] == tm), None)
                moved = [it['slug'] for it in items]
                if tgt is not None:
                    tgt['items'].extend(items)
                    issues.append(f"[{p['name']}] 月份错位已迁移 -> {tgt['name']}：{', '.join(moved)}")
                else:
                    issues.append(f"[{p['name']}] 月份错位且无目标阶段，已丢弃：{', '.join(moved)}")
        p['items'] = sorted(keep, key=lambda it: it['slug'])
        _check_summary_fields(p, p['name'], issues)

    for r in draft['regions']:
        r['lead'] = clean_text(r.get('lead'))
        r['points'] = normalize_points(r.get('points'))
        if r.get('desc'):
            r['desc'] = clean_text(r.get('desc'))
        else:
            r.pop('desc', None)
        _check_summary_fields(r, r['name'], issues)
        seen = set()
        keep = []
        for it in r.get('items', []):
            slug = it.get('slug', '').strip()
            if slug not in known:
                issues.append(f"[{r['name']}] 未知 slug 已剔除：{slug}")
                continue
            if slug in seen:
                continue
            seen.add(slug)
            keep.append({'slug': slug, 'gloss': clean_text(it.get('gloss'))})
        r['items'] = keep
    return draft, issues


def main():
    apply = '--apply' in sys.argv
    check = '--check' in sys.argv
    data = json.loads(DATA.read_text())
    notes, meta = data['notes'], data['meta']
    current = json.loads(CURRENT.read_text()) if CURRENT.is_file() else {'site': {}, 'glossary': [], 'phases': [], 'regions': []}

    if check or apply or '--merge-new' in sys.argv:
        if not DRAFT.is_file():
            sys.exit('缺少 content/narrative.draft.json')
        draft = json.loads(DRAFT.read_text())
        draft, issues = normalize_draft(draft, notes, current)
        DRAFT.write_text(json.dumps(draft, ensure_ascii=False, indent=1))
        print(f'== 对账完成：{len(issues)} 条需人工关注 ==')
        for i in issues:
            print('  !', i)
        if '--merge-new' in sys.argv:
            # 只合入数据中新增的月份（AI 起草），已有月份的改写仍需人工 --apply
            have = {p['key'] for p in current.get('phases', [])}
            newp = [p for p in draft.get('phases', []) if p['key'] not in have]
            current['phases'] = sorted(current.get('phases', []) + newp, key=lambda p: p['key'])
            CURRENT.write_text(json.dumps(current, ensure_ascii=False, indent=1))
            print(f'--merge-new: 合入新阶段 {len(newp)} 个' +
                  ('：' + ', '.join(p['key'] + ' ' + p['name'] for p in newp) if newp else ''))
            print('记得重跑 tools/build.py')
        elif not check:
            backup = CURRENT.with_suffix('.json.bak')
            if CURRENT.is_file():
                backup.write_text(CURRENT.read_text())
            CURRENT.write_text(json.dumps(draft, ensure_ascii=False, indent=1))
            print('已套用已对账的草稿（原文件备份为 narrative.json.bak）；记得重跑 tools/build.py')
        return


    counts, zt = {}, {}
    for x in notes:
        for s in x['en']['out']:
            counts[s] = counts.get(s, 0) + 1
        if x['zh']:
            zt[x['n']] = x['zh']['t']
    counts['_zt'] = zt

    by_month = {}
    for x in notes:
        by_month.setdefault(x['d'][:7], []).append(x)

    draft = {'site': current.get('site', {}), 'glossary': current.get('glossary', []), 'phases': [], 'regions': []}
    known = {x['n'] for x in notes}
    report = []

    # 生成范围 = 现有阶段 ∪ 数据中的月份：新月份（如刚过去的 11 月）自动进入 AI 起草
    months_in_data = sorted({x['d'][:7] for x in notes})
    cur_phases = {p['key']: p for p in current.get('phases', [])}
    ordered_keys = sorted(set(cur_phases) | set(months_in_data))

    def phase_ai(key, cur, payload, seeded):
        """单阶段任务：调 AI 并对账 slug。返回 (条目|None, 报告行|None)。任何单段失败都不外抛。"""
        try:
            out = call_ai('phase', payload)
            if (not isinstance(out, dict) or not isinstance(out.get('items'), list)
                    or not str(out.get('lead') or '').strip() or not normalize_points(out.get('points'))):
                raise RuntimeError('AI 输出缺少有效的 lead、points 或 items')
            bad = [i.get('slug') for i in out['items'] if isinstance(i, dict) and i.get('slug') not in known]
            keep = [{'slug': i['slug'], 'gloss': clean_text(i.get('gloss'))}
                    for i in out['items'] if isinstance(i, dict) and i.get('slug') in known]
        except Exception as e:
            print(f'warn: 阶段 {key} AI 失败，保留现状 —— {e}', file=sys.stderr)
            if seeded:
                return None, (key, '新阶段 AI 失败，本次跳过')
            return cur, (key, '保留现状')
        # 已有阶段沿用人写名称；新阶段采用 AI 命名
        name = cur['name'] if not seeded else (out.get('name') or key)
        entry = {'key': key, 'name': name,
                 'lead': out.get('lead', ''), 'points': normalize_points(out.get('points')),
                 'note': out.get('note', ''),
                 'items': keep}
        line = (f"条目 {len(cur['items'])}->{len(keep)}" +
                ('（新阶段）' if seeded else '') +
                (f'，剔除未知 slug {bad}' if bad else ''))
        return entry, (key, line)

    def region_ai(cur, payload):
        """单区域任务：调 AI 并对账 slug。返回 (条目, 报告行)，任何单段失败均回退现状。"""
        try:
            out = call_ai('region', payload)
            if (not isinstance(out, dict) or not isinstance(out.get('items'), list)
                    or not str(out.get('lead') or '').strip() or not normalize_points(out.get('points'))):
                raise RuntimeError('AI 输出缺少有效的 lead、points 或 items')
            keep = [{'slug': i['slug'], 'gloss': clean_text(i.get('gloss'))}
                    for i in out['items'] if isinstance(i, dict) and i.get('slug') in known]
        except Exception as e:
            print(f'warn: 区域 {cur["name"]} AI 失败，保留现状 —— {e}', file=sys.stderr)
            return cur, (cur['name'], '保留现状')
        entry = {'name': cur['name'], 'lead': out.get('lead', ''),
                 'points': normalize_points(out.get('points')), 'items': keep}
        return entry, (cur['name'], f"条目 {len(cur['items'])}->{len(keep)}")

    # 每段任务只携带自己月份/区域的紧凑语料；13 段互不依赖，交给线程池并发。
    phase_jobs = []
    for key in ordered_keys:
        seeded = key not in cur_phases
        cur = cur_phases.get(key) or {'key': key, 'name': '', 'lead': '', 'points': [], 'note': '', 'items': []}
        pool = by_month.get(key, [])
        payload = (f"阶段：{key}（现状名：{cur['name'] or '（新阶段，由你命名，4-10字平实主题短语）'}）\n"
                   f"当月决策 {len(pool)} 条（附问题背景摘录）：\n{corpus(pool, counts, with_bg=True)}\n\n"
                   f"现状条目：\n{json.dumps(cur, ensure_ascii=False, indent=1)}")
        phase_jobs.append((key, cur, payload, seeded))

    all_arch = [x for x in notes if x['s'] in ('a', 'i', 'r')]
    region_jobs = []
    for cur in current.get('regions', []):
        # 区域语料：现状精选条目与引用最多的条目附问题背景，其余给紧凑标题清单以控制上下文长度。
        cur_slugs = {it['slug'] for it in cur.get('items', [])}
        focus = [x for x in all_arch if x['n'] in cur_slugs or counts.get(x['n'], 0) >= 8]
        focus_set = {x['n'] for x in focus}
        rest = [x for x in all_arch if x['n'] not in focus_set]
        region_corpus = (f"重点候选（附问题背景，{len(focus)} 条）：\n{corpus(focus, counts, with_bg=True)}\n\n"
                         f"其余候选（仅标题，可从中挑选 slug）：\n{corpus(rest, counts, with_bg=False)}")
        payload = (f"架构区域：{cur['name']}\n"
                   f"现状文案与精选条目：\n{json.dumps(cur, ensure_ascii=False, indent=1)}\n\n"
                   f"{region_corpus}")
        region_jobs.append((cur, payload))

    phase_entries, region_entries = {}, {}
    with ThreadPoolExecutor(max_workers=PARALLEL) as ex:
        futs = [ex.submit(phase_ai, *job) for job in phase_jobs]
        futs += [ex.submit(region_ai, *job) for job in region_jobs]
        for fut in futs:
            entry, line = fut.result()
            if entry and 'key' in entry:
                phase_entries[entry['key']] = entry
            elif entry:
                region_entries[entry['name']] = entry
            if line:
                report.append(line)

    draft['phases'] = [phase_entries[k] for k in ordered_keys if k in phase_entries]
    draft['regions'] = [region_entries[cur['name']] for cur in current.get('regions', [])
                        if cur['name'] in region_entries]

    draft, issues = normalize_draft(draft, notes, current)
    DRAFT.write_text(json.dumps(draft, ensure_ascii=False, indent=1))
    print('== AI 草稿生成完毕（已对账）->', DRAFT)
    for i in issues:
        print('  !', i)
    for k, v in report:
        print(f'  {k}: {v}')
    if apply:
        backup = CURRENT.with_suffix('.json.bak')
        if CURRENT.is_file():
            backup.write_text(CURRENT.read_text())
        CURRENT.write_text(json.dumps(draft, ensure_ascii=False, indent=1))
        print('已应用（原文件备份为 narrative.json.bak）；记得重跑 tools/build.py')


if __name__ == '__main__':
    main()
