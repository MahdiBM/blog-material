import hashlib
import json
import os
import stat
import sys
from contextlib import ExitStack


DIRECTORY_FLAGS = os.O_DIRECTORY | os.O_NOFOLLOW
FILE_FLAGS = os.O_NOFOLLOW | os.O_NONBLOCK


def fingerprint(root, path):
    parts = path.split("/")
    if any(part in ("", ".", "..", ".git") for part in parts):
        raise ValueError(f"Invalid snapshot path: {path!r}")

    with ExitStack() as directories:
        parent = root
        for directory in parts[:-1]:
            parent = os.open(directory, DIRECTORY_FLAGS, dir_fd=parent)
            directories.callback(os.close, parent)

        name = parts[-1]
        mode = os.stat(name, dir_fd=parent, follow_symlinks=False).st_mode
        if stat.S_ISLNK(mode):
            target = os.readlink(os.fsencode(name), dir_fd=parent)
            return "link:" + hashlib.sha256(target).hexdigest()
        if stat.S_ISREG(mode):
            with os.fdopen(os.open(name, FILE_FLAGS, dir_fd=parent), "rb") as file:
                if stat.S_ISREG(os.fstat(file.fileno()).st_mode):
                    return "file:" + hashlib.file_digest(file, "sha256").hexdigest()
    return None


def capture(root, paths):
    fingerprints = {}
    for path in paths:
        expected = fingerprint(root, path)
        if expected is not None:
            fingerprints[path] = expected
    return fingerprints


def recover(root, fingerprints):
    recovered = []
    for path, expected in fingerprints.items():
        try:
            actual = fingerprint(root, path)
        except OSError:
            continue
        if actual is not None and actual == expected:
            recovered.append(path)
    return recovered


def main():
    action, directory = sys.argv[1:]
    operation = {"capture": capture, "recover": recover}[action]
    root = os.open(directory, DIRECTORY_FLAGS)
    try:
        json.dump(operation(root, json.load(sys.stdin)), sys.stdout)
    finally:
        os.close(root)


if __name__ == "__main__":
    main()
