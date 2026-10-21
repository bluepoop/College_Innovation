"""Stage table and full-resolution image together, rolling back on failure."""
from pathlib import Path
from tempfile import TemporaryDirectory
import os
import shutil


def save_with_image(path, writer, image):
    target = Path(path)
    image_target = target.with_suffix('.png')
    if target == image_target:
        raise ValueError('表格文件不能使用 PNG 扩展名')
    with TemporaryDirectory(prefix='.broad-save-', dir=target.parent) as directory:
        stage = Path(directory)
        table_file = stage / target.name
        image_file = stage / image_target.name
        writer(table_file)
        image.save(image_file, format='PNG')
        destinations = [(table_file, target), (image_file, image_target)]
        backups = {}
        for i, (_, destination) in enumerate(destinations):
            if destination.exists():
                backup = stage / f'backup-{i}'
                shutil.copy2(destination, backup)
                backups[destination] = backup
        written = []
        try:
            for source, destination in destinations:
                os.replace(source, destination)
                written.append(destination)
        except Exception:
            for destination in reversed(written):
                if destination in backups:
                    os.replace(backups[destination], destination)
                else:
                    destination.unlink()
            raise
