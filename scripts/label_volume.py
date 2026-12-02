"""Explicitly label an operator-verified physical media directory.

Verify the host mount first. The application never creates these markers.
"""
import argparse
import os
from pathlib import Path
import uuid


def label_volume(path):
    path = Path(path).absolute()
    if path.resolve() != path:
        raise ValueError('Media path must not contain symlinks')
    root_fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        value = str(uuid.uuid4())
        fd = os.open('.mover-volume-id', os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                     0o644, dir_fd=root_fd)
        try:
            os.write(fd, (value + '\n').encode('ascii'))
            os.fsync(fd)
        finally:
            os.close(fd)
        os.fsync(root_fd)
        return value
    finally:
        os.close(root_fd)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('path', help='Existing media directory on a physical volume whose host mount you have verified')
    args = parser.parse_args()
    print(label_volume(args.path))
