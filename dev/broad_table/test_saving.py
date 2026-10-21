import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from PIL import Image
from table.core import Sheet, save_project, load_project
from dev.broad_table.saving import save_with_image


class SavingTests(unittest.TestCase):
    def test_original_image_and_editable_project(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / '实验.json'
            sheets = [Sheet('one', [['1']], {(1, 1): ['label']})]
            save_with_image(path, lambda target: save_project(target, sheets), Image.new('RGB', (50, 40), 'red'))
            self.assertEqual(load_project(path), sheets)
            with Image.open(path.with_suffix('.png')) as image:
                self.assertEqual(image.size, (50, 40))
                self.assertEqual(image.getpixel((0, 0)), (255, 0, 0))

    def test_rollback_if_second_replace_fails(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'test.json'
            path.write_text('old table')
            path.with_suffix('.png').write_bytes(b'old image')
            replace = os.replace
            def fail_image(source, destination):
                if Path(source).suffix == '.png':
                    raise OSError('simulated write error')
                replace(source, destination)
            with patch('dev.broad_table.saving.os.replace', side_effect=fail_image):
                with self.assertRaises(OSError):
                    save_with_image(path, lambda target: Path(target).write_text('new table'), Image.new('RGB', (2, 2)))
            self.assertEqual(path.read_text(), 'old table')
            self.assertEqual(path.with_suffix('.png').read_bytes(), b'old image')
