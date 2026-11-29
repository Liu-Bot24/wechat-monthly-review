"""月度索引, a plugin of 消息月报: installed from its package in 设置 › 插件, removed there too.

After a month's report is written it writes that month's index into the folder set in the window (config.json beside
this file); the actions backfill (months without an index, or whose report is newer) and rebuild (every finished
month) write it for months already finished: `mr plugin 月度索引 backfill|rebuild|<月份>…`.
"""
from pathlib import Path

from mr import config, plugins as host

from leads_index import index

NAME = Path(__file__).resolve().parent.name


def defaults(settings):
    """The 月度索引 folder inside 消息月报's 月报 folder, until the user picks another."""
    reports = config.reports_root(settings)
    return {'out': str(reports / config.INDEX)} if reports else {}


def prepare(settings, values):
    out = values.get('out')
    problem = index.place_problem(settings, out)
    if problem:
        raise ValueError(problem)
    Path(out).mkdir(parents=True, exist_ok=True)
    missing, stale = index.out_of_date(settings, out)
    todo = len(missing) + len(stale)
    return f'月度索引写到 {out}' + (f'；{todo} 个已生成的月份还没有最新的索引，点「补写」生成' if todo else '')


def status(settings, values):
    out = values.get('out')
    problem = index.place_problem(settings, out)
    if problem:
        return {'text': problem}
    done = len(list(Path(out).glob('月度索引_*.jsonl'))) if Path(out).is_dir() else 0
    missing, stale = index.out_of_date(settings, out)
    total = len(index.finished_months(settings))
    parts = [f'已生成月报的 {total} 个月中，{total - len(missing) - len(stale)} 个月的索引是最新的']
    if missing:
        parts.append(f'{len(missing)} 个月还没有索引')
    if stale:
        parts.append(f'{len(stale)} 个月的月报在索引之后重新生成过')
    if done and not total:
        parts = [f'文件夹里有 {done} 个月的索引；原始材料里没有已生成月报的月份']
    source = f'读取来源：{settings.get("output_root") or "（未设置）"}'    # where finished months and their reports are read
    return {'text': '；'.join(parts) + '。' + source, 'todo': 'backfill' if missing or stale else None}


def data_paths(settings, values):
    out = values.get('out')
    return [out] if out and Path(out).is_dir() else []


def _out(settings, say):
    out = host.effective(NAME, settings).get('out')
    problem = index.place_problem(settings, out)
    if problem:
        say(f'月度索引：{problem}，没有写出')
        return None
    return out


def after_month(month, settings, say):
    out = _out(settings, say)
    if out:
        index.build(settings, [month], out, say)


def command(args, settings, say):
    if not args:
        say('用法：mr plugin 月度索引 backfill｜rebuild｜<月份>…')
        return 2
    out = _out(settings, say)
    if not out:
        return 2
    if args == ['backfill']:
        missing, stale = index.out_of_date(settings, out)
        months = sorted(missing + stale)
        say(f'要补写 {len(months)} 个月' + (f'：{"、".join(months)}' if months else ''))
        return index.build(settings, months, out, say)
    if args in (['rebuild'], ['all']):
        return index.build(settings, ['all'], out, say)
    return index.build(settings, args, out, say)
