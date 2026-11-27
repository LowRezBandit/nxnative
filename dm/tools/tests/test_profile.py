#!/usr/bin/env python3
"""Unit tests for scripts/profile.py."""
import io
import json
import plistlib
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO / 'scripts'))
import profile  # noqa: E402


SAMPLE_LOG = """\
launcher: env DM_OPMODE=1 (/Users/test/env.txt)
launcher: env DM_FPS_TARGET=60 (/Users/test/env.txt)
[dm] build: commit abc123456789, shader chain 3b559c4b8d80, profile 0100726014352000
[dm] main: base 0x109a78000 size 0x3320000
[dm] [longframe] frame 367 (7.00 s) whole frame 25.0 ms, submit+present 24.9 ms, GPU 9.4 ms; new pipelines 0 + shader libraries 0, 0.0 ms in all; texture uploads 631 first + 0 re-uploads, 33.7 MB / 10.3 ms; draws with a hybrid pipeline 0
[dm] [nvn-mtl] display link: frames stood in the present queue while the game kept up, the acquire waited 1 more tick (16.7 ms) to let them out (drain #1, frame 1799)
[dm] [longframe] frame 1800 (30.00 s) whole frame 33.5 ms, submit+present 3.2 ms, GPU 8.0 ms; new pipelines 0 + shader libraries 0, 0.0 ms in all; texture uploads 0 first + 0 re-uploads, 0.0 MB / 0.0 ms; draws with a hybrid pipeline 0
[dm] [longframe] frame 1900 (31.67 s) whole frame 86.3 ms, submit+present 86.2 ms, GPU 6.0 ms; new pipelines 2 + shader libraries 0, 83.4 ms in all; texture uploads 0 first + 4 re-uploads, 0.0 MB / 0.2 ms; draws with a hybrid pipeline 0
[dm] [longframe] frame 2000 (33.33 s) whole frame 32.1 ms, submit+present 3.4 ms, GPU 8.2 ms; new pipelines 0 + shader libraries 0, 0.0 ms in all; texture uploads 0 first + 0 re-uploads, 0.0 MB / 0.0 ms; draws with a hybrid pipeline 0
[dm] hitch dump 1: no present for 32.1 ms
[dm]   0x1001 'main thread' prio 28 core 0 mask 0xf run 0x0/0x0 state 1 svc 0x18 lr=main+0x1234 at: [x0=0x0] main+0xf43430 main+0x100
[dm] [nvn] timing up to frame 1800: frame time p50 16.67 / p95 17.20 / max 33.50 ms (300 frames); frame work p50 16.66 / p95 17.18 / max 33.50 ms (300 frames); NVN submit+present p50 3.20 / p95 3.60 / max 4.50 ms (300 frames); GPU p50 8.00 / p95 8.80 / max 9.50 ms (300 frames);
[dm] [nvn] frame interval up to frame 1800: >16.7ms 148 / 300 frames, p99 18.50 ms
[dm] [nvn] on-screen up to frame 1800: 300 frames, dropped 1 (discarded 0), p99 16.67 ms; intervals at the hold / one vsync longer / two or more 299 / 1 / 0; footprint 2800 MiB; brightness -1.00; thermal -1
[dm] [nvn] power up to frame 1800: CPU energy 0.65 W, 10.8 mJ per frame (60.0 fps); CPU 62% (100 = one core), 99% of it on performance cores; wakeups 1800/s
[dm] [nvn] translation detail up to frame 1800: submit per frame 7.40 M cycles (0.24 cycles per instruction), CPU 3.200 ms of which kernel 0.140 ms, wall clock 3.202 ms; mean clock 2.31 GHz (cycles / CPU time); this thread's QoS 0; allocator pools 3, GPU waits so far 0; real-time declared computation 3.50 ms; main thread yields per frame 160 / 0.040 ms
[dm] [nvn-mtl] system memory at frame 1800: free 200 MB, wired 3800 MB, compressed 400 MB, file-backed 5000 MB, purgeable 700 MB, of 16384 MB; residency set 2200 MB; memory pressure events warn 0, critical 0, back to normal 0
[dm] audio #0 device callbacks 4000: 240-240 frames each, 4.0 blocks queued on average at callback; in these 2000, 0 underruns, 0.0 ms zero-padded
[dm] [nvn-mtl] display link up to tick 1805: ticks 300, presents 1801, empty ticks 5, old frames dropped by merging 1; standing frames drained 3 times; late latch took 500 presents, timed out 1 times
"""


class ProfileTest(unittest.TestCase):
    def test_parse_log_metrics_and_longframes(self):
        parsed = profile.parse_log(SAMPLE_LOG)
        m = parsed['metrics']
        self.assertEqual(parsed['meta']['commit'], 'abc123456789')
        self.assertEqual(m['ft_p50'], 16.67)
        self.assertEqual(m['ft_p95'], 17.2)
        self.assertEqual(m['ft_p99'], 18.5)
        self.assertEqual(m['gpu_p50'], 8.0)
        self.assertEqual(m['cpu_pct'], 62)
        self.assertEqual(m['yields_per_frame'], 160)
        self.assertEqual(m['longframes_total'], 4)
        self.assertEqual(m['lf_submit_stall'], 1)
        self.assertEqual(m['lf_drain_wait'], 1)
        self.assertEqual(m['lf_pso_compile'], 1)
        self.assertEqual(m['lf_game_cpu'], 1)
        self.assertEqual(m['lf_game_cpu_steady'], 1)
        self.assertEqual(m['hitch_dumps'], 1)
        self.assertEqual(m['hitch_top_pcs'], [('main+0xf43430', 1)])

    def test_parse_sample_output_maps_main_offset(self):
        sample_txt = """\
Analysis of sampling dmhost (pid 1234) every 1 millisecond
Sort by top of stack, same collapsed (when >= 5):
        0x109a78100 (in ???)        42
        mtl_present_wait            10
"""
        top = profile.parse_sample_output(sample_txt, main_base=0x109a78000, main_size=0x3320000)
        self.assertEqual(top[0], {'symbol': 'main+0x100', 'samples': 42})
        self.assertEqual(top[1], {'symbol': 'mtl_present_wait', 'samples': 10})

    def test_ingest_dedup_compare_and_reports(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            out = tmp / 'profiles'
            app = tmp / 'Game.app'
            (app / 'Contents').mkdir(parents=True)
            (app / 'Contents/Info.plist').write_bytes(plistlib.dumps({
                'DMTitleID': '0100726014352000', 'CFBundleName': 'Diablo II',
                'CFBundleShortVersionString': '1.0.35', 'DMCommit': 'abc123456789',
                'DMChain': '3b559c4b8d80', 'LSSupportsGameMode': True,
            }))
            log1 = tmp / 'run1.log'
            log1.write_text(SAMPLE_LOG, encoding='utf-8')
            added, _, rep = profile.ingest_log(log1, profile.read_app_info(app), out, note='baseline')
            self.assertTrue(added)
            self.assertTrue(rep.is_file())
            # Dedup identical log
            added2, _, _ = profile.ingest_log(log1, profile.read_app_info(app), out, note='dup')
            self.assertFalse(added2)

            # Second build with improved p95 and 0 steady CPU spikes
            log2_txt = SAMPLE_LOG.replace('commit abc123456789', 'commit def987654321').replace('p95 17.20', 'p95 16.80').replace('frame 2000 (33.33 s)', 'frame 200 (3.33 s)')
            log2 = tmp / 'run2.log'
            log2.write_text(log2_txt, encoding='utf-8')
            added3, _, _ = profile.ingest_log(log2, profile.read_app_info(app), out, note='zlib opt')
            self.assertTrue(added3)

            buf = io.StringIO()
            with redirect_stdout(buf):
                profile.main(['compare', '0100726014352000', '--out', str(out)])
            cmp_out = buf.getvalue()
            self.assertIn('abc123456789', cmp_out)
            self.assertIn('def987654321', cmp_out)
            self.assertIn('**BETTER**', cmp_out)
            self.assertTrue((out / 'summary.md').is_file())


if __name__ == '__main__':
    unittest.main()
