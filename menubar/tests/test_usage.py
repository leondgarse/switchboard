import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor


HOOK = Path(__file__).resolve().parents[1] / 'statusline.sh'


class UsageTests(unittest.TestCase):
    def test_competing_sessions_and_reset(self):
        with tempfile.TemporaryDirectory() as home:
            path = Path(home) / '.cache/switchboard/menubar/usage.json'
            now = int(time.time())

            def write(five, weekly):
                limits = {key: {'used_percentage': pct, 'resets_at': now + seconds}
                          for key, pct, seconds in [('five_hour', five, 3600), ('seven_day', weekly, 86400)]
                          if pct is not None}
                return subprocess.check_output(['sh', str(HOOK)], text=True,
                                               input=json.dumps({'rate_limits': limits}),
                                               env=dict(os.environ, HOME=home))

            with ThreadPoolExecutor(4) as pool:
                jobs = [pool.submit(write, *pair) for pair in [(11, 92), (4, 94), (1, 92), (None, 86)]]
                self.assertEqual(jobs[0].result(), '5h 11% · wk 92%')
                for job in jobs:
                    job.result()

            modified = path.stat().st_mtime_ns
            write(None, 86)
            self.assertEqual(path.stat().st_mtime_ns, modified)
            limits = json.loads(path.read_text())['rate_limits']
            self.assertEqual(limits['five_hour']['used_percentage'], 11)
            self.assertEqual(limits['seven_day']['used_percentage'], 94)
            limits['five_hour']['resets_at'] = now - 1
            path.write_text(json.dumps({'rate_limits': limits}))
            write(2, None)
            limits = json.loads(path.read_text())['rate_limits']
            self.assertEqual(limits['five_hour']['used_percentage'], 2)
            self.assertEqual(limits['seven_day']['used_percentage'], 94)

    def test_agy_partial_and_stale_updates(self):
        with tempfile.TemporaryDirectory() as home:
            path = Path(home) / '.cache/switchboard/menubar/agy-usage.json'

            def save(key, remaining, reset='2099-01-01T00:00:00.123Z'):
                bucket = dict(remaining_fraction=remaining, reset_time=reset)
                return subprocess.check_output(['sh', str(HOOK)], text=True,
                                               input=json.dumps({'quota': {key: bucket}}),
                                               env=dict(os.environ, HOME=home))

            with ThreadPoolExecutor(3) as pool:
                jobs = [pool.submit(save, key, remaining) for key, remaining in
                        [('gemini-weekly', 0.94414175), ('gemini-5h', 0.5), ('gemini-weekly', 1)]]
                self.assertEqual(jobs[0].result(), 'gem 6%')
                for job in jobs:
                    job.result()
            save('gemini-weekly', 0, '2020-01-01T00:00:00Z')
            save('3p-5h', 1, None)
            save('gemini-5h', 0.8)
            quota = json.loads(path.read_text())['quota']
            self.assertEqual(quota['gemini-weekly']['remaining_fraction'], 0.94414175)
            self.assertEqual(quota['gemini-5h']['remaining_fraction'], 0.5)
            self.assertIn('observed_at', quota['3p-5h'])
