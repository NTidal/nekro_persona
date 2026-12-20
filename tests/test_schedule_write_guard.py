from __future__ import annotations
import importlib.util
from pathlib import Path
import tempfile
import unittest

ROOT = Path(__file__).resolve().parent.parent

def load(name):
    spec = importlib.util.spec_from_file_location('_schedule_guard_' + name, ROOT / (name + '.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module

FX = load('life_fixed')
LT = load('life_temp')

class ScheduleWriteGuardTests(unittest.TestCase):
    def test_fixed_save_never_overwrites_corrupt_json(self):
        with tempfile.TemporaryDirectory(prefix='fixed_guard_') as tmp:
            path = FX.path(Path(tmp))
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text('{broken', encoding='utf-8')
            self.assertFalse(FX.save(Path(tmp), {'version': 1, 'items': []}))
            self.assertEqual(path.read_text(encoding='utf-8'), '{broken')

    def test_fixed_save_allows_missing_file(self):
        with tempfile.TemporaryDirectory(prefix='fixed_guard_') as tmp:
            self.assertTrue(FX.save(Path(tmp), {'version': 1, 'items': []}))
            self.assertEqual(FX.load_strict(Path(tmp))['items'], [])

    def test_temp_save_never_overwrites_corrupt_json(self):
        with tempfile.TemporaryDirectory(prefix='temp_guard_') as tmp:
            chat = 'legacy_chat'
            path = LT.path(Path(tmp), chat)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text('{broken', encoding='utf-8')
            self.assertFalse(LT.save(Path(tmp), chat, {'version': 1, 'items': []}))
            self.assertEqual(path.read_text(encoding='utf-8'), '{broken')

    def test_temp_save_allows_missing_file(self):
        with tempfile.TemporaryDirectory(prefix='temp_guard_') as tmp:
            chat = 'legacy_chat'
            self.assertTrue(LT.save(Path(tmp), chat, {'version': 1, 'items': []}))
            self.assertEqual(LT.load_strict(Path(tmp), chat)['chat_key'], chat)

if __name__ == '__main__':
    unittest.main()
