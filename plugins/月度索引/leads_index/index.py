"""月度索引: a finished month's material from 消息月报, with its place in the archive, for tools that read the archive.

An add-on beside 消息月报, not part of it: it only reads a month's finished output (cards, cache, report, status) and
the archive, and writes one file per month into its own folder, 月度索引_YYYY-MM.jsonl, in the format
wechat-archive-leads, version 1: UTF-8, one JSON object per line; the first line is the header, every other line one
entry (a card, a topic, a link, an event of the month, or a line of the report). Paths are relative to the archive.

It calls no model. It extracts and cuts the month again with 消息月报's own code (imported, never changed) and keeps
a message's place only where the cache proves it: a block counts as reproduced when its key, a hash of its whole text
with every message number, time, sender and body, is the key of an answer kept for the month (proof 'hash').
"""
import hashlib, itertools, json, os, re, time
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from urllib.parse import unquote

from mr import __version__ as MR_VERSION, config
from mr.archive import Archive, month_bounds, stamp
from mr.checks import ids
from mr.extract import extract_month
from mr.jobs import lock_holder
from mr.mask import scrub
from mr.media import read_transcript
from mr.selection import Selection
from mr.triage import build_chunks

from . import __version__

FORMAT, VERSION = 'wechat-archive-leads', 1
TS = '%Y-%m-%d %H:%M'
# A report's message link: "[#123](<relative path#msg-…>)" or "[#123](file:///…#msg-…)".
LINK = re.compile(r'\[#\d+\]\((?:<([^<>]+?)#(msg-[0-9A-Za-z]+)>|(file:///[^()\s]+?)#(msg-[0-9A-Za-z]+))\)')
ANCHOR = re.compile(r'<a id="(msg-[0-9A-Za-z]+)"></a>')
KIND_IDS = {'card': 'c', 'topic': 't', 'link': 'l', 'event': 'e', 'report': 'r'}


def file_name(month):
    return f'月度索引_{month}.jsonl'


def _text(v):
    if isinstance(v, str):
        return v
    if isinstance(v, list):
        return '、'.join(_text(x) for x in v)
    return '' if v is None else str(v)


def _clean(v):
    return scrub(_text(v).strip())[0]


class Places:
    """Checks every place against the archive as it is now: the document is there and holds the anchor."""

    def __init__(self, root):
        self.root = Path(root)
        self.docs = {}
        self.dropped = 0

    def has(self, doc, anchor):
        if doc not in self.docs:
            try:
                self.docs[doc] = set(ANCHOR.findall((self.root / doc).read_text(encoding='utf-8')))
            except (OSError, ValueError):
                self.docs[doc] = set()
        return anchor in self.docs[doc]

    def refs(self, pairs):
        """[{doc, anchors}] for [(doc, anchor)], grouped by document in order; places the archive no longer shows are left out."""
        by_doc = {}
        for doc, anchor in pairs:
            if not self.has(doc, anchor):
                self.dropped += 1
                continue
            if anchor not in by_doc.setdefault(doc, []):
                by_doc[doc].append(anchor)
        return [{'doc': d, 'anchors': a} for d, a in by_doc.items()]


class Book:
    """The entries of one month's file."""

    def __init__(self, month, places, archive):
        self.month, self.places, self.archive = month, places, archive
        self.rows, self.n = [], Counter()

    def _chat(self, chat):
        if not chat:
            return {}
        return {'chat': chat, 'name': self.archive.names.get(chat, chat), 'folder': self.archive.folders.get(chat, '')}

    def add(self, kind, title, text, chat=None, infos=None, pairs=None, **extra):
        """infos: the cited messages ({doc, anchor, ts}); pairs: (doc, anchor) without times."""
        row = {'id': '', 'kind': kind, 'month': self.month, 'title': title, 'text': text, 'refs': []}
        row.update(self._chat(chat))
        if infos:
            row['refs'] = self.places.refs([(i['doc'], i['anchor']) for i in infos])
            if row['refs']:
                row['from'] = stamp(min(i['ts'] for i in infos)).strftime(TS)
                row['to'] = stamp(max(i['ts'] for i in infos)).strftime(TS)
        elif pairs:
            row['refs'] = self.places.refs(pairs)
        row.update({k: v for k, v in extra.items() if v not in (None, '', [])})
        self.n[kind] += 1
        row['id'] = f'{KIND_IDS[kind]}{self.n[kind]}'
        self.rows.append(row)
        return row

    def card(self, card, infos):
        """infos: the cited messages when their places are known, else None (the card keeps its chat and date)."""
        sensitive = card.get('sensitivity') == '仅定位'
        who = card.get('who')
        who = [_clean(w) for w in (who if isinstance(who, list) else [who]) if _text(w).strip()]
        weight = card.get('importance')
        confidence = _text(card.get('confidence')).strip()[:1]
        row = self.add('card', '' if sensitive else _clean(card.get('title')), '' if sensitive else _clean(card.get('summary')),
                       chat=card.get('chat'), infos=infos, who=who, when=_text(card.get('when')).strip(), type=_text(card.get('kind')).strip(),
                       weight=int(weight) if isinstance(weight, (int, float)) and 1 <= weight <= 5 else None,
                       confidence=confidence if confidence in ('高', '中', '低') else None,
                       mine=card.get('我参与'), open=True if card.get('open_loop') else None,
                       locate_only=(_text(card.get('sensitive_category')).strip() or '敏感') if sensitive else None)
        return bool(row['refs'])

    def scan(self, chat, answer, info):
        """The topics worth keeping (value 3 and up) and the links of one scanned block; info(sid) gives a cited message or None."""
        if not isinstance(answer, dict) or answer.get('_refused'):
            return
        for t in answer.get('topics') or []:
            if not isinstance(t, dict):
                continue
            value = t.get('value') if isinstance(t.get('value'), (int, float)) else 0
            infos = [i for i in map(info, ids(t.get('msg_ids'))) if i]
            if value >= 3 and infos:
                self.add('topic', _clean(t.get('title')), _clean(t.get('summary')), chat=chat, infos=infos, weight=min(5, int(value)))
        for link in answer.get('links') or []:
            if not isinstance(link, dict):
                continue
            infos = [i for i in map(info, ids(link.get('msg_id'))) if i][:1]
            if infos:
                self.add('link', _clean(link.get('title')), _clean(link.get('why')), chat=chat, infos=infos, weight=3)

    def report(self, text, run_dir, with_details):
        """The month's events from the report, and with_details: each linked line of its per-chat sections."""
        def pairs(block):
            out = []
            for rel, a1, url, a2 in LINK.findall(block):
                target = unquote(url[len('file:///'):]) if url else os.path.normpath(os.path.join(run_dir, rel))
                try:
                    doc = Path(os.path.relpath(target, self.places.root)).as_posix()
                except ValueError:          # another drive
                    continue
                if not doc.startswith('../'):
                    out.append((doc, a1 or a2))
            return out

        def plain(block):
            block = LINK.sub('', block)
            block = re.sub(r'[（(]\s*[，,、;；\s]*[）)]', '', block)
            return _clean(re.sub(r'[ \t]+\n', '\n', block))

        part = re.search(r'\n## 本月要事\n(.*?)(?=\n## |\Z)', text, re.S)
        part = part.group(1) if part else ''
        blocks = [b.strip() for b in re.split(r'\n(?=### )', part)] if '\n### ' in '\n' + part else \
                 [l.strip() for l in part.split('\n') if re.match(r'\s*(?:[-*]|\d+\.)\s', l)]
        for block in blocks:
            if not block:
                continue
            head, _, rest = block.partition('\n')
            title = plain(re.sub(r'^(?:###\s*|[-*]\s*|\d+\.\s*)', '', head)).lstrip('★ ').strip()
            if title:
                self.add('event', title, plain(rest), pairs=pairs(block), weight=4)
        if not with_details:
            return
        part = re.search(r'\n## 分类详情\n(.*?)(?=\n## |\Z)', text, re.S)
        section = ''
        for line in part.group(1).split('\n') if part else []:
            if line.startswith('#### '):
                section = plain(line[5:])
            elif line.startswith('### '):
                section = ''
            elif section and LINK.search(line):
                self.add('report', section, plain(line).lstrip('-* ').strip(), pairs=pairs(line))


def _write(out, month, book, proof, cards_total, cards_placed, source=None, coverage=None):
    positions = 'exact' if cards_placed == cards_total else 'partial' if cards_placed else 'report'
    header = {'format': FORMAT, 'version': VERSION, 'month': month,
              'made_at': datetime.now().astimezone().isoformat(timespec='seconds'),
              'generator': f'月度索引 {__version__}（消息月报 {MR_VERSION} 的切分）',
              'positions': positions, 'proof': proof, 'entries': dict(book.n)}
    if source:
        header['source'] = source
    if coverage:
        header['coverage'] = coverage
    Path(out).mkdir(parents=True, exist_ok=True)
    path = Path(out) / file_name(month)
    tmp = path.with_suffix('.tmp')
    with tmp.open('w', encoding='utf-8', newline='\n') as f:
        f.write(json.dumps(header, ensure_ascii=False) + '\n')
        for row in book.rows:
            f.write(json.dumps(row, ensure_ascii=False, separators=(',', ':')) + '\n')
    tmp.replace(path)
    return path, header


def _source(messages, read_at):
    if not messages and not read_at:
        return None
    out = {'messages': messages}
    if read_at:
        out['read_at'] = datetime.fromtimestamp(read_at).astimezone().isoformat(timespec='seconds')
    return out


def _coverage(packets, skipped):
    return {'chats_read': len(packets), 'messages_read': sum(p['messages'] for p in packets),
            'chats_skipped': len(skipped), 'messages_skipped': sum(s['messages'] for s in skipped)}


# ---------- made from a finished month ----------
def _shifted(packet, delta):
    """The packet with every message number moved by delta: how the chat was numbered when other chats before it held
    more or fewer messages."""
    move = lambda s: f'm{int(s[1:]) + delta}'
    p = dict(packet)
    p['lines'] = [dict(l, sid=move(l['sid']), reply_to=move(l['reply_to']) if l['reply_to'] else None) for l in packet['lines']]
    p['at_me'] = [move(s) for s in packet['at_me']]
    p['quote_me'] = [move(s) for s in packet['quote_me']]
    p['unanswered'] = move(packet['unanswered']) if packet.get('unanswered') else None
    return p


def _answers(folder, name):
    """Every answer kept under this cache name, newest last; refusals and unreadable files left out."""
    out = []
    for f in sorted(folder.glob(name + '-*.json'), key=lambda f: f.stat().st_mtime):
        try:
            a = json.loads(f.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            continue
        if isinstance(a, dict) and not a.get('_refused'):
            out.append(a)
    return out


def selections(home, default_skip):
    """{digest: Selection} for every selection the month may have been read with: today's, the one before it, and the
    same with any part of their hand-made exclusions taken away (the list mostly grows)."""
    found = []
    for name in ('会话选择.json', '会话选择.bak'):
        try:
            found.append(json.loads((Path(home) / name).read_text(encoding='utf-8')))
        except (OSError, ValueError):
            pass
    if not found:
        found = [{'skip_categories': list(default_skip), 'exclude': {}, 'include': {}}]
    out = {}
    for data in found:
        sel = Selection.of(data)
        out.setdefault(config.digest(sel.data), sel)
    excluded = {}
    for data in found:
        excluded.update(data.get('exclude') or {})
    items = sorted(excluded.items())
    if len(items) <= 20:
        for data in found:
            for r in range(len(items) + 1):
                for combo in itertools.combinations(items, r):
                    sel = Selection.of({**data, 'exclude': dict(combo)})
                    out.setdefault(config.digest(sel.data), sel)
    return out


def _transcripts(archive, settings, selection, start, end):
    """Voice text already beside the clips, as a run reads it."""
    margin = settings['context_hours'] * 3600
    out = {}
    for r in archive.voices(start - margin, end + margin):
        if selection.reason(r['chat'], archive.category(r['chat']), r['chat'] in archive.excluded):
            continue
        text = read_transcript(archive.path(r['main_path']))
        if text:
            out[r['anchor']] = text
    return out


def remake(archive, settings, month, chosen, out, say=print):
    """The month's file, from its cards, cache and report, written into out. chosen: {digest: Selection} from selections()."""
    run_dir = Path(settings['output_root']) / month
    try:
        status = json.loads((run_dir / 'status.json').read_text(encoding='utf-8'))
        cards = [json.loads(l) for l in (run_dir / 'cards.jsonl').read_text(encoding='utf-8').splitlines() if l.strip()]
        report = (run_dir / f'月报_{month}.md').read_text(encoding='utf-8')
    except (OSError, ValueError):
        say(f'{month}：没有完成的月报，跳过')
        return None
    if status.get('state') not in ('done', 'done-with-problems'):
        say(f'{month}：月报没有完成，跳过')
        return None
    started = time.time()
    selection = chosen.get((status.get('fingerprint') or {}).get('selection'))
    restored = selection is not None
    if not restored:
        # Not known how it was read: read every chat the categories allow, and keep only what the cache proves.
        any_sel = next(iter(chosen.values()))
        selection = Selection.of({'skip_categories': any_sel.skip_categories, 'include': any_sel.include, 'exclude': {}})
    start, end = month_bounds(month)
    packets, index, skipped, _ = extract_month(archive, start, end, settings['context_hours'], selection,
                                               _transcripts(archive, settings, selection, start, end))
    cache = run_dir / 'cache'
    kept = {s: {f.stem.rsplit('-', 1)[0] for f in (cache / s).glob('*.json')} if (cache / s).is_dir() else set() for s in ('read_a', 'scan_b')}

    # Where a chat's numbers may have moved: its @我 rows keep the number and time they had, its cards their date.
    by_chat_ts = defaultdict(list)
    by_chat_day = defaultdict(lambda: defaultdict(list))
    for sid, i in index.items():
        by_chat_ts[(i['chat'], i['ts'])].append(int(sid[1:]))
        by_chat_day[i['chat']][stamp(i['ts']).strftime('%Y-%m-%d')].append(int(sid[1:]))
    seen = defaultdict(Counter)
    try:
        at_rows = json.loads((run_dir / 'at_me.json').read_text(encoding='utf-8'))
    except (OSError, ValueError):
        at_rows = []
    for it in at_rows if isinstance(at_rows, list) else []:
        old = next(iter(ids(it.get('msg_id'))), '')
        now = by_chat_ts.get((it.get('chat'), it.get('ts')))
        if re.fullmatch(r'm\d+', old) and now and len(now) == 1:
            seen[it['chat']][int(old[1:]) - now[0]] += 1
    votes = defaultdict(Counter)
    for c in cards:
        day = re.match(r'\d{4}-\d{2}-\d{2}', _text(c.get('when')))
        here = by_chat_day.get(c.get('chat'), {}).get(day.group(0), []) if day else []
        if len(here) > 4000:
            continue
        for s in ids(c.get('msg_ids'))[:6]:
            if re.fullmatch(r'm\d+', s):
                for j in here:
                    votes[c['chat']][int(s[1:]) - j] += 1
    common = [d for d, _ in sum(seen.values(), Counter()).most_common(30)]
    card_chats = {c.get('chat') for c in cards}

    proven = {}          # number as the run had it -> the message now
    replayed = set()     # (chat, cited numbers) of every card in a reproduced answer
    scans = []           # (chat, latest answer, delta) of each reproduced scanned block
    blocks = Counter()
    last = gap = 0       # the shift of the last chat proven; lines of the chats after it that nothing proved
    for p in packets:
        base_chunks = build_chunks([p], settings)
        if not base_chunks:
            gap += len(p['lines'])
            continue
        # The chats in between were not read then (gap), or another chat gained or lost a few messages (band).
        cands = [0, last, last - gap] + list(seen.get(p['chat'], {})) + common
        if p['chat'] in card_chats:
            cands += [d for d, _ in votes.get(p['chat'], Counter()).most_common(25)]
        if (p['chat'] in card_chats or p['chat'] in seen) and len(p['lines']) <= 3000:
            cands += [x + sign * k for k in range(1, 61) for x in (last - gap, last) for sign in (1, -1)]
        best, best_hit, best_chunks = 0, 0, base_chunks
        for delta in dict.fromkeys(cands):
            chunks = base_chunks if delta == 0 else build_chunks([_shifted(p, delta)], settings)
            hit = sum(c['key'] in kept[c['stage']] for c in chunks)
            if hit > best_hit:
                best, best_hit, best_chunks = delta, hit, chunks
            if hit == len(chunks):
                break
        blocks['all'] += len(base_chunks)
        blocks['proven'] += best_hit
        if not best_hit:
            gap += len(p['lines'])
            continue
        last, gap = best, 0
        lines_then = {f'm{int(l["sid"][1:]) + best}' for l in p['lines']}
        for c in best_chunks:
            if c['key'] not in kept[c['stage']]:
                continue
            for sid in c['sids']:
                proven[sid] = index[f'm{int(sid[1:]) - best}']
            answers = _answers(cache / c['stage'], c['key'])
            if c['stage'] == 'read_a':
                for a in answers:
                    got = [x for x in a.get('cards') or [] if isinstance(x, dict)]
                    replayed.update((p['chat'], tuple(ids(x.get('msg_ids')))) for x in got)
                    have = [{'title': x.get('title') or '（仅定位）', 'summary': x.get('summary', ''), 'msg_ids': x.get('msg_ids', [])} for x in got]
                    text = c['text'] + '\n\n## 已经写好的结论卡\n\n' + json.dumps(have, ensure_ascii=False)
                    for r in _answers(cache / 'recall_a', 'rec-' + hashlib.sha256(text.encode('utf-8')).hexdigest()[:20]):
                        replayed.update((p['chat'], tuple(ids(x.get('msg_ids')))) for x in r.get('cards') or [] if isinstance(x, dict))
            else:
                for a in answers:
                    for e in a.get('escalations') or []:
                        found = [m for m in ids(e.get('msg_ids')) if m in lines_then] if isinstance(e, dict) else []
                        for r in _answers(cache / 'escalate', f'{c["key"]}-{found[0]}') if found else []:
                            replayed.update((p['chat'], tuple(ids(x.get('msg_ids')))) for x in r.get('cards') or [] if isinstance(x, dict))
                if answers:
                    scans.append((p['chat'], answers[-1]))

    places = Places(archive.root)
    book = Book(month, places, archive)
    placed = 0
    for card in cards:
        cited = ids(card.get('msg_ids'))
        ok = (bool(cited) and (card.get('chat'), tuple(cited)) in replayed
              and all(s in proven and proven[s]['chat'] == card.get('chat') for s in cited))
        placed += book.card(card, [proven[s] for s in cited] if ok else None)
    for chat, answer in scans:
        book.scan(chat, answer, proven.get)
    book.report(report, run_dir, with_details=placed < len(cards))
    path, header = _write(out, month, book, 'hash', len(cards), placed,
                          _source(status.get('source_messages'), status.get('source_read_at')),
                          _coverage(packets, skipped) if restored else None)
    say(f'{month}：卡片 {placed}/{len(cards)} 张有位置，块 {blocks["proven"]}/{blocks["all"]} 重现'
        + ('' if restored else '，读取范围无法还原') + f'；' + '、'.join(f'{k} {v}' for k, v in book.n.items())
        + (f'；{places.dropped} 处位置归档里已没有' if places.dropped else '') + f'（{time.time() - started:.0f} 秒）')
    return header


def finished_months(settings):
    """The months 消息月报 has finished: a month folder with its cards."""
    reports = Path(settings['output_root'])
    if not reports.is_dir():
        return []
    return sorted(p.name for p in reports.iterdir() if p.is_dir() and re.fullmatch(r'\d{4}-\d{2}', p.name) and (p / 'cards.jsonl').exists())


def out_of_date(settings, out):
    """(missing, stale): finished months with no index file, and those whose report is newer than their index."""
    reports, out = Path(settings['output_root']), Path(out)
    missing, stale = [], []
    for m in finished_months(settings):
        f = out / file_name(m)
        if not f.exists():
            missing.append(m)
            continue
        newest = max((p.stat().st_mtime for p in (reports / m / 'cards.jsonl', reports / m / f'月报_{m}.md') if p.exists()), default=0)
        if newest > f.stat().st_mtime:
            stale.append(m)
    return missing, stale


def place_problem(settings, out):
    """Why out cannot hold the index, or None. It may not be, be inside or contain 消息月报's 原始材料 or 正式月报; it may not
    be or contain the 月报 folder or the archive folder (the 月度索引 folder inside the 月报 folder is the default)."""
    if not str(out or '').strip():
        return '没有设置月度索引的文件夹'
    o = Path(out).resolve()
    reports = config.reports_root(settings)
    final = config.final_dir(settings)
    places = [(f'月报的{config.MATERIAL}文件夹', settings.get('output_root'), True),
              (f'{config.FINAL}文件夹', final, True),
              ('月报文件夹', reports, False),
              ('归档目录', settings.get('archive_root'), False)]
    for label, where, not_inside in places:
        if not where or not str(where).strip():
            continue
        other = Path(where).resolve()
        if o == other or o in other.parents or (not_inside and other in o.parents):
            return (f'月度索引的文件夹不能是{label}，也不能在它里面或包含它：{other}' if not_inside else
                    f'月度索引的文件夹不能是{label}本身，也不能包含它：{other}')
    return None


def build(settings, months, out, say=print):
    """The file for each finished month given ('all': every month with cards) into out. Calls no model and writes
    nothing but out (and, like every mr command, keeps 消息月报's archive index current); a month 消息月报 is running
    now is skipped. Returns the exit code: 0 when every month got its file."""
    if months == ['all']:
        months = finished_months(settings)
    bad = [m for m in months if not re.fullmatch(r'\d{4}-\d{2}', m)]
    if bad:
        say('月份要写成 YYYY-MM，或者 all：' + '、'.join(bad))
        return 2
    problem = place_problem(settings, out)
    if problem:
        say(problem)
        return 2
    if not months:
        say('没有要写的月份')
        return 0
    archive = Archive(settings['archive_root'], settings['output_root'])       # 消息月报's own index, as every mr command uses it
    chosen = selections(config.HOME, settings['default_skip_categories'])
    failed = 0
    for month in months:
        held = lock_holder(settings['output_root'], month)
        if held and held['pid'] != os.getpid():          # this process holds it when called at the end of the month's run
            say(f'{month}：消息月报正在处理这个月（进程 {held["pid"]}），跳过')
            header = None
        else:
            header = remake(archive, settings, month, chosen, out, say)
        failed += header is None
    archive.close()
    say(f'完成：{len(months) - failed}/{len(months)} 个月写出月度索引')
    return 1 if failed else 0
