"""月度索引 from a month 消息月报 has finished: no model is called and nothing outside the index folder is written."""
import importlib.util, json, re, shutil, subprocess, sys, tempfile, unittest
from pathlib import Path
from unittest import mock
from archive_fixture import write_chat
from mr import ROOT, config, jobs, pipeline, plugins
from mr.checks import ids
from mr.llm import Models
from mr.pipeline import Pipeline, digest
from mr.selection import Selection
from leads_index import index

REPO = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location('package_plugin', REPO.parents[1] / 'tools' / 'package_plugin.py')
package_plugin = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(package_plugin)
MONTH = '2026-10'
SECRET = 'zq81lmnp'


def day_of(user, sid):
    """The date a block shows above the message, as a reader writes it on a card."""
    day = ''
    for line in user.split('\n'):
        if line.startswith('## 20'):
            day = line[3:13]
        elif line.startswith(sid + ' '):
            return day
    return day


def answer_for(stage, user):
    sids = re.findall(r'\bm\d+\b', user.split('## 已经写好的结论卡')[0])
    tag = digest(user)[:6]
    cite = f' [{sids[0]}]' if sids else ''
    if stage == 'read_a':
        cards = [{'title': f'结论 {tag}', 'summary': f'摘要 {tag}，密码：{SECRET}', 'who': '张三', 'when': day_of(user, sids[-1]), 'kind': '决定',
                  'msg_ids': [sids[-1]], 'importance': 4, 'confidence': '高', 'sensitivity': '正常', 'open_loop': True}]
        if '私聊' in user:
            cards.append({'title': f'账号 {tag}', 'summary': '发来了登录信息', 'who': '张三', 'when': day_of(user, sids[1]), 'msg_ids': [sids[1]],
                          'importance': 3, 'confidence': '中', 'sensitivity': '仅定位', 'sensitive_category': '账号密码'})
        return {'chat_note': f'概况 {tag}', 'cards': cards}
    if stage == 'recall_a':
        return {'cards': [{'title': f'补充 {tag}', 'summary': f'漏掉的 {tag}', 'who': '张三', 'when': day_of(user, sids[0]),
                           'msg_ids': [sids[0]], 'importance': 3, 'confidence': '中', 'sensitivity': '正常'}]}
    if stage == 'scan_b':
        return {'note': f'群里在聊 {tag}', 'topics': [{'title': f'话题 {tag}', 'summary': f'要点 {tag}', 'msg_ids': [sids[0], sids[2]], 'value': 4},
                                                  {'title': '闲聊', 'summary': '无关', 'msg_ids': [sids[1]], 'value': 1}],
                'links': [{'title': f'文章 {tag}', 'why': '讲价格', 'msg_id': sids[3]}], 'images': [], 'escalations': []}
    if stage == 'verify':
        return {'results': [{'i': i, 'verdict': '对', 'note': ''} for i in range(user.count('=== 卡片 '))]}
    if stage == 'compose_category':
        return {'markdown': f'#### 张三\n\n- 分类详情 {tag}{cite}\n'}
    if stage == 'compose_main':
        return {'overview': f'总览 {tag}', 'actions': '无', 'key_events': f'### ★ 要事 {tag}\n\n经过{cite}', 'insights': f'洞察 {tag}'}
    raise AssertionError(f'没有准备 {stage} 的回答')


def ask(self, stage, key, name, system, user, json_mode, validate, images, slot, answer_name=None):
    answer = answer_for(stage, user)
    if validate:
        validate(answer)
    self._receipt(stage=stage, key=key, answer=answer_name, model_id=name, provider='p', model='m-main', api='chat', attempt=0, seconds=0.1,
                  **self._usage(100, 10), finish='stop', status='ok')
    return answer


def no_call(*a, **k):
    raise AssertionError('月度索引不应调用模型')


def msg(n, day, who, sid, text):
    return (f'msg-{n:024x}', f'2026-10-{day:02d} 09:{n % 60:02d}:00', who, '文本', sid, '', [text], [])


def read(path):
    lines = Path(path).read_text(encoding='utf-8').splitlines()
    return json.loads(lines[0]), [json.loads(l) for l in lines[1:]]


def comparable(rows):
    return sorted(json.dumps({k: v for k, v in r.items() if k != 'id'}, ensure_ascii=False, sort_keys=True) for r in rows)


def expected(pipe):
    """What the run itself knew: every card at the messages it cited, every kept topic and link of its scanned blocks."""
    book = index.Book(pipe.month, index.Places(pipe.archive.root), pipe.archive)
    total = placed = 0
    for chat, cards in pipe.cards.items():
        for card in cards:
            infos = [pipe.index[s] for s in ids(card.get('msg_ids'))]
            total += 1
            placed += book.card(card, infos)
    for c in pipe.chunks:
        if c['stage'] == 'scan_b':
            book.scan(c['chat'], index._answers(pipe.run_dir / 'cache' / 'scan_b', c['key'])[-1], pipe.index.get)
    book.report((pipe.run_dir / f'月报_{pipe.month}.md').read_text(encoding='utf-8'), pipe.run_dir, with_details=placed < total)
    return book.rows


def tree(root, leave_out):
    return {p: p.stat().st_mtime_ns for p in Path(root).rglob('*') if p.is_file() and leave_out not in p.parents}


class IndexTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = base = Path(self.tmp.name)
        self.archive = base / '归档'
        # Each chat can be written again with a message added at its start, as a later import would.
        self.writers = {
            'zhang': lambda extra=(): write_chat(self.archive, '01_私聊/张三', '张三', MONTH, 'zhang', 'me', list(extra) + [
                msg(i, 1 + i // 4, '张三' if i % 2 else '我', 'zhang' if i % 2 else 'me', f'私聊第 {i} 句，谈合同和付款') for i in range(12)]),
            'big@chatroom': lambda extra=(): write_chat(self.archive, '05_群/大群', '大群', MONTH, 'big@chatroom', 'me', list(extra) + [
                msg(100 + i, 1 + i // 10, f'群友{i % 7}', f'u{i % 7}', f'群里第 {i} 句，讨论新模型的价格') for i in range(40)], members=300),
            'work@chatroom': lambda extra=(): write_chat(self.archive, '03_工作/项目组', '项目组', MONTH, 'work@chatroom', 'me', list(extra) + [
                msg(300 + i, 2 + i // 5, '我' if i % 3 == 0 else '同事', 'me' if i % 3 == 0 else 'col', f'项目第 {i} 句，排期和验收') for i in range(15)], members=8)}
        for write in self.writers.values():
            write()
        home = mock.patch.object(config, 'HOME', base / 'home')
        home.start()
        self.addCleanup(home.stop)
        for patch in (mock.patch.object(Models, '_ask', ask), mock.patch.object(pipeline, 'RETRY_PAUSES', (0, 0)), mock.patch('builtins.print')):
            patch.start()
            self.addCleanup(patch.stop)
        p = {'base_url': 'http://127.0.0.1:9', 'api': 'chat', 'key': {'type': 'none'}}
        self.models = {'providers': {'p': p}, 'models': {'main': {'provider': 'p', 'model': 'm-main', 'params': {}, 'vision': False, 'price': {}, 'note': ''}},
                       'stages': {s: 'main' for s in config.EXTERNAL_STAGES}, 'fallback': {'enabled': False, 'models': ['', '']}}
        # As the window has them: the 月报 folder chosen, its 原始材料 (output_root) worked out from it.
        self.settings = config.with_folders({**config.load_settings(), 'archive_root': str(self.archive), 'reports_root': str(base / '月报'),
                                             'asr': False, 'vision': False, 'notify': False})
        self.out = base / '月报' / '月度索引'
        self.file = self.out / index.file_name(MONTH)

    def run_month(self):
        pipe = Pipeline(ROOT, MONTH, self.settings, self.models)
        self.addCleanup(pipe.archive.close)
        self.assertEqual(pipe.run(), 0)
        return pipe

    def build(self):
        with mock.patch.object(Models, '_ask', no_call):
            code = index.build(self.settings, [MONTH], self.out, say=lambda t: None)
        return code, *read(self.file)

    def anchors_exist(self, rows):
        for r in rows:
            for ref in r['refs']:
                text = (self.archive / ref['doc']).read_text(encoding='utf-8')
                for a in ref['anchors']:
                    self.assertIn(f'<a id="{a}"></a>', text)

    def test_the_run_it_reads_from_puts_its_report_in_正式月报(self):
        # The material the index reads is in 原始材料; the copy for reading is in 正式月报, its links from there.
        self.run_month()
        work = Path(self.settings['output_root']) / MONTH / f'月报_{MONTH}.md'
        final = self.base / '月报' / '正式月报' / f'月报_{MONTH}.md'
        self.assertEqual(Path(self.settings['output_root']), self.base / '月报' / '原始材料')
        for report in (work, final):
            targets = re.findall(r'\]\(<([^>\n]*#msg-[0-9a-f]+)>\)', report.read_text(encoding='utf-8'))
            self.assertTrue(targets)
            for t in targets:
                path, _, anchor = t.partition('#')
                self.assertIn(f'<a id="{anchor}"></a>', (report.parent / path).read_text(encoding='utf-8'))

    def test_every_kind_at_the_places_the_run_cited(self):
        pipe = self.run_month()
        code, head, rows = self.build()
        self.assertEqual(code, 0)
        self.assertEqual((head['format'], head['version'], head['month'], head['proof'], head['positions']),
                         ('wechat-archive-leads', 1, MONTH, 'hash', 'exact'))
        self.assertTrue(head['generator'].startswith('月度索引 '))
        self.assertEqual(comparable(rows), comparable(expected(pipe)))
        kinds = {r['kind'] for r in rows}
        self.assertEqual(kinds, {'card', 'topic', 'link', 'event'})
        self.assertEqual(head['entries'], {k: sum(r['kind'] == k for r in rows) for k in kinds})
        self.assertEqual(len({r['id'] for r in rows}), len(rows))
        self.assertEqual(head['coverage']['chats_read'], 3)
        self.anchors_exist(rows)
        cards = [r for r in rows if r['kind'] == 'card']
        self.assertTrue(all(r['refs'] and r['from'] and r['chat'] for r in cards))
        sensitive = [r for r in cards if r.get('locate_only')]
        self.assertTrue(sensitive)
        self.assertTrue(all(r['title'] == '' and r['text'] == '' and r['locate_only'] == '账号密码' for r in sensitive))
        text = self.file.read_text(encoding='utf-8')
        self.assertNotIn(SECRET, text)
        self.assertIn('⟦密码', text)
        self.assertFalse([r for r in rows if r['kind'] == 'topic' and r['title'] == '闲聊'])     # below value 3
        self.assertTrue(all(r['refs'] for r in rows if r['kind'] == 'event'))
        self.assertTrue(all(r['folder'] for r in rows if 'chat' in r))

    def test_calls_no_model_and_writes_only_its_own_folder(self):
        pipe = self.run_month()
        pipe.archive.close()
        before = tree(self.base, self.out)
        self.build()
        after = tree(self.base, self.out)
        cache = config.cache_dir()          # 消息月报's archive index, kept current by every mr command
        self.assertEqual({p: t for p, t in after.items() if cache not in p.parents},
                         {p: t for p, t in before.items() if cache not in p.parents})     # report, cards, masks, run cache, settings and the archive untouched
        self.assertFalse(list((self.base / '月报' / MONTH).glob('月度索引*')))
        self.assertEqual({p.name for p in self.out.iterdir()}, {self.file.name})

    def test_more_chats_excluded_afterwards_still_proves(self):
        pipe = self.run_month()
        sel = Selection(config.selection_path(), self.settings['default_skip_categories'])
        sel.set_chat('work@chatroom', '项目组', 'exclude')
        sel.save()
        code, head, rows = self.build()
        self.assertEqual((code, head['positions']), (0, 'exact'))
        self.assertEqual(comparable(rows), comparable(expected(pipe)))
        self.assertEqual(head['coverage']['chats_read'], 3)

    def test_selection_that_cannot_be_restored_proves_by_shifting(self):
        sel = Selection(config.selection_path(), self.settings['default_skip_categories'])
        sel.set_chat('zhang', '张三', 'exclude')
        sel.save()
        pipe = self.run_month()
        config.selection_path().unlink()       # the exclusion is gone and no copy remembers it
        code, head, rows = self.build()
        self.assertEqual((code, head['positions']), (0, 'exact'))
        self.assertNotIn('coverage', head)
        self.assertEqual(comparable(rows), comparable(expected(pipe)))

    def test_archive_changed_after_the_run(self):
        pipe = self.run_month()
        made = expected(pipe)
        changed = pipe.packets[0]['chat']          # every chat after it is numbered one higher now
        self.writers[changed]([msg(90, 1, '我', 'me', '后来补进来的一句')])
        code, head, rows = self.build()
        self.assertEqual((code, head['positions']), (0, 'partial'))
        cards = [r for r in rows if r['kind'] == 'card']
        self.assertTrue(all(not r['refs'] for r in cards if r['chat'] == changed))
        self.assertTrue(all(r['refs'] for r in cards if r['chat'] != changed))
        self.assertTrue([r for r in rows if r['kind'] == 'report'])
        self.anchors_exist(rows)
        old = {(r['chat'], r['when'], r.get('type')) for r in made if r['kind'] == 'card'}
        self.assertEqual({(r['chat'], r['when'], r.get('type')) for r in cards}, old)

    def test_a_second_build_replaces_the_file(self):
        self.run_month()
        _, _, first = self.build()
        _, _, again = self.build()
        self.assertEqual(again, first)
        self.assertFalse(self.file.with_suffix('.tmp').exists())

    def test_a_month_being_made_is_left_alone(self):
        self.run_month()
        other = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])     # another process making the month
        self.addCleanup(other.wait)
        self.addCleanup(other.kill)
        lock = Path(self.settings['output_root']) / MONTH / '.lock'
        lock.write_text(json.dumps({'pid': other.pid, 'created': jobs._created(other.pid)}), encoding='utf-8')
        with mock.patch.object(Models, '_ask', no_call):
            code = index.build(self.settings, [MONTH], self.out, say=lambda t: None)
        self.assertEqual(code, 1)
        self.assertFalse(self.file.exists())

    def install_plugin(self, turn_on=True):
        """As a user does it: install the package, then turn it on with the folder it suggests."""
        pkg = package_plugin.package(REPO, self.base / 'pkg')
        self.assertEqual(plugins.install(pkg), '月度索引')
        if turn_on:
            return plugins.configure('月度索引', self.settings, enabled=True)

    def test_installed_as_a_plugin_a_run_writes_the_month(self):
        self.install_plugin()
        pipe = self.run_month()                # the run holds the month's lock while the plugin writes
        head, rows = read(self.file)
        self.assertEqual(head['positions'], 'exact')
        self.assertEqual(comparable(rows), comparable(expected(pipe)))
        self.file.unlink()
        with mock.patch.object(Models, '_ask', no_call):
            self.assertEqual(plugins.command('月度索引', [MONTH], self.settings, lambda t: None), 0)
        self.assertEqual(comparable(read(self.file)[1]), comparable(rows))

    def test_not_installed_a_run_writes_no_index(self):
        self.run_month()
        self.assertFalse(self.out.exists())
        self.assertFalse(list((self.base / '月报' / MONTH).glob('月度索引*')))

    def test_a_new_user_installs_turns_on_and_backfills(self):
        self.run_month()
        with mock.patch.object(plugins, 'recycle'):
            self.install_plugin(turn_on=False)
        info = plugins.info('月度索引', self.settings)
        self.assertEqual((info['title'], info['values']['out'], info['status']), ('月度索引', str(self.out), None))
        self.assertFalse(self.out.exists())                      # nothing is made before the user turns it on
        line = plugins.configure('月度索引', self.settings, enabled=True)
        self.assertTrue(self.out.is_dir())
        self.assertIn('1 个已生成的月份', line)
        self.assertEqual(plugins.info('月度索引', self.settings)['status']['todo'], 'backfill')
        with mock.patch.object(Models, '_ask', no_call):
            self.assertEqual(plugins.command('月度索引', ['backfill'], self.settings, lambda t: None), 0)
        self.assertTrue(self.file.exists())
        st = plugins.info('月度索引', self.settings)['status']
        self.assertEqual(st['todo'], None)
        self.assertIn('1 个月的索引是最新的', st['text'])
        self.assertTrue(st['text'].endswith('读取来源：' + self.settings['output_root']))
        said = []                                                # nothing left to backfill
        self.assertEqual(plugins.command('月度索引', ['backfill'], self.settings, said.append), 0)
        self.assertIn('要补写 0 个月', said[0])

    def test_a_folder_inside_the_reports_or_archive_is_refused(self):
        self.install_plugin(turn_on=False)
        reports = Path(self.settings['reports_root'])
        for place in (Path(self.settings['output_root']), Path(self.settings['output_root']) / '索引', reports / '正式月报',
                      reports / '正式月报' / '索引', reports, Path(self.settings['archive_root']), self.base):
            with self.assertRaises(plugins.PluginError):
                plugins.configure('月度索引', self.settings, enabled=True, new_values={'out': str(place)})
            self.assertFalse(plugins.enabled('月度索引') and plugins.values('月度索引').get('out') == str(place))
        for place in (reports / '月度索引', Path(self.settings['archive_root']) / '索引'):      # the default, and a folder of its own in the archive
            plugins.configure('月度索引', self.settings, enabled=True, new_values={'out': str(place)})
            self.assertEqual(plugins.values('月度索引')['out'], str(place))

    def test_turned_off_a_run_writes_no_index(self):
        self.install_plugin()
        plugins.configure('月度索引', self.settings, enabled=False)
        self.run_month()
        self.assertFalse(self.file.exists())

    def test_upgrade_keeps_the_settings_and_uninstall_keeps_the_index_unless_asked(self):
        other = self.base / '别处'
        bin_ = []
        with mock.patch.object(plugins, 'recycle', side_effect=lambda paths: bin_.extend(paths) or [shutil.rmtree(p) if Path(p).is_dir() else Path(p).unlink() for p in paths]):
            self.install_plugin()
            plugins.configure('月度索引', self.settings, new_values={'out': str(other)})
            self.install_plugin(turn_on=False)                   # the same package again: an upgrade
            self.assertEqual(plugins.values('月度索引'), {'enabled': True, 'out': str(other)})
            self.assertTrue(bin_)                                # the replaced files went to the Recycle Bin
            self.assertEqual(plugins.info('月度索引', self.settings)['data_paths'], [str(other)])
            plugins.uninstall('月度索引', self.settings)
            self.assertEqual(plugins.installed(), [])
            self.assertTrue(other.is_dir())                      # the index stays unless asked
            self.install_plugin()
            plugins.configure('月度索引', self.settings, new_values={'out': str(other)})
            plugins.uninstall('月度索引', self.settings, with_data=True)
            self.assertFalse(other.exists())

    def test_refuses_the_report_or_archive_folder(self):
        self.run_month()
        for place in (self.settings['output_root'], Path(self.settings['output_root']) / '里面', self.settings['reports_root'],
                      self.settings['archive_root'], Path(self.settings['reports_root']) / '正式月报'):
            self.assertEqual(index.build(self.settings, [MONTH], place, say=lambda t: None), 2)


if __name__ == '__main__':
    unittest.main()
