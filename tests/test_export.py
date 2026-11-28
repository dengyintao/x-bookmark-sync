"""Export copies media files only and refuses unsafe destinations."""
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from xbm.config import Config
from xbm.db import Store
from xbm.export import ExportError, Exporter, export_media, resolve_destination


class ExportTest(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        root = Path(self.tmp.name)
        self.cfg = Config(data_root=root / 'data',
                          download=__import__('xbm.config', fromlist=['DownloadConfig']).DownloadConfig(dir=str(root / 'media')))
        self.cfg.media_dir.mkdir(parents=True)
        self.store = Store(self.cfg.state_dir / 'xbm.db')
        self.destination = root / 'export'
        self.destination.mkdir()
        self.paths = []
        for index, kind in enumerate(('photo', 'photo', 'video', 'gif', 'hls'), 1):
            tweet = f'100{index}'
            suffix = '.mp4' if kind in ('video', 'hls') else ('.gif' if kind == 'gif' else '.jpg')
            path = self.cfg.media_dir / tweet / f'{tweet}_1{suffix}'
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(f'binary {index}'.encode())
            self.paths.append(path)
            self.store.record_tweet({'tweet_id': tweet, 'author': 'secret author'})
            self.store.add_media(tweet, kind, 'https://example.invalid/file')
            media = self.store.media_for_tweet(tweet)[0]
            self.store.mark_done(media['id'], str(path), path.stat().st_size)
        (self.cfg.media_dir / '1001' / 'meta.json').write_text('{"author":"secret"}')

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def post(self, kind, destination):
        return export_media(self.store, self.cfg, kind, str(destination))

    def test_type_export_is_flat_files_only_and_never_overwrites(self):
        result = self.post('photo', self.destination)
        self.assertEqual((result['total'], result['copied'], result['skipped']), (2, 2, 0))
        names = sorted(p.name for p in self.destination.iterdir())
        self.assertEqual(names, ['1001_1.jpg', '1002_1.jpg'])
        self.assertFalse(any(p.is_dir() for p in self.destination.iterdir()))
        self.assertNotIn('meta.json', names)
        for path in self.destination.iterdir():
            self.assertNotIn(b'secret', path.read_bytes())
        again = self.post('photo', self.destination)
        self.assertEqual((again['copied'], again['skipped']), (2, 0))
        self.assertEqual(sorted(p.name for p in self.destination.iterdir()),
                         ['1001_1.jpg', '1001_1_1.jpg', '1002_1.jpg', '1002_1_1.jpg'])

    def test_video_covers_hls_and_all_skips_missing_files(self):
        result = self.post('video', self.destination)
        self.assertEqual((result['total'], result['copied']), (2, 2))
        self.assertEqual(sorted(p.name for p in self.destination.iterdir()),
                         ['1003_1.mp4', '1005_1.mp4'])
        self.paths[2].unlink()
        result = self.post('video', self.destination)
        self.assertEqual((result['copied'], result['skipped']), (1, 1))

    def test_deleted_and_removed_media_are_not_exported(self):
        self.store.set_deleted(['1001'], False)
        media = self.store.media_for_tweet('1002')[0]
        with self.store._lock, self.store._conn:
            self.store._conn.execute("UPDATE media_files SET status='removed', local_path='' WHERE id=?",
                                     (media['id'],))
        result = self.post('', self.destination)
        self.assertEqual(result['copied'], 3)
        self.assertEqual(sorted(p.name for p in self.destination.iterdir()),
                         ['1003_1.mp4', '1004_1.gif', '1005_1.mp4'])

    def test_destination_validation(self):
        for value in ('', 'relative/dir', '/etc', str(self.cfg.data_root), str(self.cfg.media_dir)):
            with self.assertRaises(ExportError):
                resolve_destination(value, self.cfg)
        with self.assertRaises(ExportError):
            self.post('unknown', self.destination)
        self.assertEqual(resolve_destination(str(self.destination), self.cfg),
                         self.destination.resolve())


if __name__ == '__main__':
    unittest.main()


class BackgroundExportTest(unittest.TestCase):
    def test_background_job_reaches_done_with_progress(self):
        case = ExportTest()
        case.setUp()
        self.addCleanup(case.tearDown)
        self.store, self.cfg, self.destination = case.store, case.cfg, case.destination
        exporter = Exporter()
        exporter.start()
        try:
            job = exporter.submit(self.store, self.cfg, 'photo', str(self.destination))
            self.assertEqual(job['state'], 'queued')
            self.assertEqual(job['total'], 2)
            for _ in range(100):
                latest = exporter.status(job['id'])
                if latest['state'] in ('done', 'error'):
                    break
                self.store._conn.commit()
                import time
                time.sleep(0.02)
            self.assertEqual(latest['state'], 'done')
            self.assertEqual(latest['copied'], 2)
            self.assertEqual(sorted(p.name for p in self.destination.iterdir()),
                             ['1001_1.jpg', '1002_1.jpg'])
            self.assertIsNone(exporter.status('invalid'))
        finally:
            exporter.close()
