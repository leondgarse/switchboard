import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


probe = load('codex_probe', ROOT / 'codex-collector.py')
app = load('menubar', ROOT / 'switchboard-menubar.py')


def record(kind, payload, ts='2026-11-12T10:00:00Z'):
    return json.dumps(dict(type=kind, payload=payload, timestamp=ts)) + '\n'


class CodexTests(unittest.TestCase):
    def test_visibility_defaults_config_and_filtering(self):
        cfg = app.Config()
        self.assertTrue(all(app.tool_enabled(cfg, tool) for tool in ('cc', 'agy', 'codex')))
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / 'config.json'
            config_path.write_text(json.dumps({'hosts': [{'name': 'local'}], 'showClaude': False,
                                               'showAgy': False, 'showCodex': True}))
            with patch.object(app, 'CONFIG_PATH', config_path):
                cfg = app.load_config()
        sessions = [app.Session('local', None, kind, kind, 'busy', None, '', '/tmp', time.time(), kind)
                    for kind in ('claude', 'agy', 'codex')]
        original = app.HostResult(app.HostConfig('local'), sessions=sessions, usage=(b'{}', 1),
                                  agy_usage=(b'{}', 1), codex_usage=(b'{}', 1), hook='none')
        visible = app.visible_results([original], cfg)
        self.assertEqual([s.entrypoint for s in visible[0].sessions], ['codex'])
        self.assertEqual(len(original.sessions), 3)
        self.assertIsNone(visible[0].usage)
        self.assertIsNone(visible[0].agy_usage)
        self.assertIsNone(visible[0].hook)
        self.assertIsNotNone(visible[0].codex_usage)
        self.assertEqual(app.shown_tools(visible, cfg), {'cc': False, 'agy': False, 'codex': True})
        cfg.showCodex = False
        self.assertFalse(any(app.shown_tools(visible, cfg).values()))

    def test_status_shapes(self):
        self.assertEqual(app.status_dot('green', 'cc'), '🟦')
        self.assertEqual(app.status_dot('orange', 'codex'), '🟠')
        self.assertEqual(app.status_dot('green', 'codex'), '🔵')
        self.assertEqual(app.status_dot('red', 'agy'), '♦️')
        self.assertEqual(app.status_dot('orange', 'agy'), '🔶')
        self.assertEqual(app.status_dot('green', 'agy'), '🔷')

    def test_lifecycle_and_partial_tail(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'rollout.jsonl'
            path.write_text(record('event_msg', {'type': 'task_started'}) +
                            record('response_item', {'output': 'x' * 150000}) +
                            record('event_msg', {'type': 'task_complete'}, '2026-11-12T10:01:00Z') +
                            record('event_msg', {'type': 'task_started'}, '2026-11-12T10:02:00Z') + '{"partial":')
            state, since, _ = probe.activity_and_limits(path)
            self.assertEqual(state, 'busy')
            self.assertEqual(since, probe.timestamp('2026-11-12T10:02:00Z'))
            with path.open('a') as stream:
                stream.write('\n' + record('event_msg', {'type': 'turn_aborted'}))
            self.assertEqual(probe.activity_and_limits(path)[0], 'idle')
            path.write_text(record('event_msg', {'type': 'token_count'}))
            self.assertEqual(probe.activity_and_limits(path)[0], 'unknown')

    @patch.object(probe.subprocess, 'run')
    def test_shared_daemon_separate_panes(self, run):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            index = root / 'session_index.jsonl'
            index.write_text(''.join(json.dumps(dict(id=cid, thread_name=name)) + '\n'
                                     for cid, name in [('a', 'Old'), ('b', 'Review'), ('a', 'Fix pane')]))
            live = {'a': 123, 'b': 123}
            rows = {cid: ('', '/tmp/project', 'Initial prompt') for cid in live}
            run.return_value.stdout = (
                '%12\tcodex\t/tmp/project\t⠧ Fix pane | project\n'
                '%2\tcodex\t/tmp/project\tReview | project\n'
                '%3\tzsh\t/tmp/project\tReview | project\n'
                '%4\tcodex\t/other/project\tReview | project\n'
                '%5\tcodex\t/tmp/project\tOld | project\n')
            self.assertEqual(probe.codex_panes(root, live, rows), {'a': '%12', 'b': '%2'})
            run.return_value.stdout += '%6\tcodex\t/tmp/project\tReview | project\n'
            self.assertEqual(probe.codex_panes(root, live, rows), {'a': '%12'})
            index.write_text(index.read_text() + '{"id":"b","thread_name":"Fix pane"}\n')
            self.assertEqual(probe.codex_panes(root, live, rows), {})

    @patch.object(probe.subprocess, 'run', side_effect=FileNotFoundError)
    def test_missing_tmux(self, run):
        self.assertEqual(probe.codex_panes(ROOT, {'a': 123}, {'a': ('', '/tmp', 'Fix')}), {})

    def test_stale_lock_is_not_presence(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            locks = root / 'thread-writer-locks'
            locks.mkdir()
            (locks / 'closed.lock').touch()
            self.assertEqual(probe.live_writers(root), {})

    @patch.object(probe.subprocess, 'run')
    def test_collector_excludes_closed_sessions_and_normalizes_quota(self, run):
        run.return_value.stdout = '%9\tcodex\t/tmp/project\tTitle | project\n'
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / 'live.jsonl'
            limits = dict(primary=dict(used_percent=23, window_minutes=300, resets_at=time.time()+1000),
                          secondary=dict(used_percent=7, window_minutes=10080, resets_at=time.time()+10000))
            path.write_text(record('event_msg', {'type': 'task_started'}) +
                            record('event_msg', {'type': 'token_count', 'rate_limits': limits}))
            with sqlite3.connect(root / 'state_5.sqlite') as db:
                db.execute('CREATE TABLE threads(id, rollout_path, cwd, title, archived, updated_at)')
                db.executemany('INSERT INTO threads VALUES(?,?,?,?,0,1)',
                               [('live', str(path), '/tmp/project', 'Title'), ('closed', str(path), '/tmp/old', 'Old')])
            output = io.StringIO()
            with patch.dict(os.environ, CODEX_HOME=tmp), patch.object(probe, 'live_writers', return_value={'live': 123}), contextlib.redirect_stdout(output):
                probe.collect()
            lines = output.getvalue().splitlines()
            self.assertEqual(len(lines), 2)
            session = json.loads(lines[0].split('\t')[0])
            self.assertEqual(session['entrypoint'], 'codex')
            self.assertEqual(session['status'], 'busy')
            self.assertEqual(session['tmux'], '%9')
            self.assertEqual(json.loads(lines[1].split('\t')[2])['rate_limits']['five_hour']['used_percentage'], 23)

    def test_partial_codex_updates(self):
        now = probe.timestamp('2026-11-12T10:10:00Z')

        def event(minute, limit_id='codex', **windows):
            return record('event_msg', dict(type='token_count', rate_limits=dict(limit_id=limit_id, **windows)),
                          f'2026-11-12T10:{minute:02d}:00Z')

        def window(minutes, pct, reset=now+500):
            return dict(window_minutes=minutes, used_percent=pct, resets_at=reset)

        with tempfile.TemporaryDirectory() as tmp, patch.object(probe.time, 'time', return_value=now):
            path = Path(tmp) / 'live.jsonl'
            path.write_text(event(1, primary=window(300, 40), secondary=window(10080, 30)) +
                            event(2, primary=window(300, 41)) +
                            event(3, secondary=window(10080, 99, now-1)) +
                            event(4, 'premium', primary=window(300, 100)) +
                            record('event_msg', {'type': 'task_complete'}, '2026-11-12T10:05:00Z'))
            _, _, limits = probe.activity_and_limits(path)
            self.assertEqual(limits['five_hour']['used_percentage'], 41)
            self.assertEqual(limits['seven_day']['used_percentage'], 30)
            remote = app.HostResult(app.HostConfig('remote'), codex_usage=(
                json.dumps({'rate_limits': limits}).encode(), now))
            local = app.HostResult(app.HostConfig('local'), codex_usage=(
                json.dumps({'rate_limits': {'seven_day': dict(used_percentage=31, resets_at=now+500)}}).encode(),
                now-510))
            five, week, _, _ = app.read_usage([local, remote], tool='codex')
            self.assertEqual((five.pct, week.pct), (41, 31))

    def test_agy_expired_and_fractional_resets(self):
        quota = {'gemini-weekly': dict(remaining_fraction=0.1, reset_time='2020-01-01T00:00:00.123Z'),
                 'gemini-5h': dict(remaining_fraction=0.94414175, reset_time='2099-01-01T00:00:00.123Z'),
                 '3p-5h': dict(remaining_fraction=1, observed_at=time.time()-20000)}
        host = app.HostResult(app.HostConfig('local'), agy_usage=(json.dumps({'quota': quota}).encode(), time.time()))
        usage = app.read_agy_usage([host])
        self.assertIsNone(usage.gemini_weekly)
        self.assertIsNone(usage.tp_5h)
        self.assertEqual(usage.gemini_pct, 6)

    def test_tool_separation_and_latest_quota(self):
        sessions = [app.Session('local', None, kind, kind, 'busy', None, '', '/tmp', time.time(), kind)
                    for kind in ('claude', 'agy', 'codex')]
        host = app.HostResult(app.HostConfig('local'), sessions=sessions)
        for tool, expected in [('cc', 'claude'), ('agy', 'agy'), ('codex', 'codex')]:
            title = app.build_tool_title([host], {}, tool)
            self.assertIn(expected, title)
            for other in ('claude', 'agy', 'codex'):
                if other != expected:
                    self.assertNotIn(other, title)
        def usage(pct):
            return json.dumps({'rate_limits': {'five_hour': {'used_percentage': pct, 'resets_at': time.time()+1000}}}).encode()
        host.codex_usage = (usage(90), 1)
        remote = app.HostResult(app.HostConfig('remote'), codex_usage=(usage(10), 2))
        five, weekly, ts, source = app.read_usage([host, remote], tool='codex')
        self.assertEqual((five.pct, weekly, ts, source), (10, None, 2, 'remote'))
        self.assertIn('wk ?', app.build_tool_title([host, remote], {}, 'codex'))

    def test_balanced_widths_and_hide_usage_first(self):
        now = time.time()
        def make_sess(host_name, sid, name, tool):
            return app.Session(host_name, None, sid, name, 'idle', None, '', '/tmp', now - 10, tool)
        local = app.HostResult(app.HostConfig('Local'), sessions=[make_sess('Local', 'a1', 'switchboard-menubar', 'agy')])
        mac = app.HostResult(
            app.HostConfig('MAC'),
            sessions=[make_sess('MAC', 'x1', 'DocAtlas', 'codex'), make_sess('MAC', 'x2', 'keystone', 'codex')],
            codex_usage=(json.dumps({'rate_limits': {'five_hour': {'used_percentage': 12, 'resets_at': now + 1000}}}).encode(), now),
        )
        rtx = app.HostResult(app.HostConfig('RTX'), sessions=[make_sess('RTX', 'x3', 'case-demos', 'codex')])
        results = [local, mac, rtx]

        widths = app.allocate_tool_widths(results, ['agy', 'codex'], 600.0)
        self.assertGreater(widths['codex'], widths['agy'])
        self.assertAlmostEqual(sum(widths.values()), 600.0, places=3)

        # When balanced within 600px, codex gets more room and keeps both usage and all hosts.
        title = app.render_compact_title(results, {}, widths['codex'], tool='codex')
        self.assertIn('5h 12%', title)
        self.assertIn('MAC', title)
        self.assertIn('RTX', title)
        self.assertIn('🔵', title)

        # When genuinely too tight, 5h/wk usage is dropped so session status stays visible.
        tight_title = app.render_compact_title(results, {}, 180.0, tool='codex')
        self.assertNotIn('5h ', tight_title)
        self.assertNotIn('wk ', tight_title)
        self.assertIn('MAC', tight_title)
        self.assertIn('RTX', tight_title)
        self.assertIn('🔵', tight_title)


if __name__ == '__main__':
    unittest.main()
