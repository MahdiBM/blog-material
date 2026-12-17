import hashlib
import json
import os
import stat
import subprocess
import sys
from contextlib import ExitStack
from pathlib import Path


DIRECTORY_FLAGS = os.O_DIRECTORY | os.O_NOFOLLOW
FILE_FLAGS = os.O_NOFOLLOW | os.O_NONBLOCK


def path_parts(path):
    parts = path.split("/")
    if any(part in ("", ".", "..", ".git") for part in parts):
        raise ValueError(f"Invalid snapshot path: {path!r}")
    return parts


def stage(repository, tree, directory):
    entries = subprocess.check_output(["git", "--no-replace-objects", "ls-tree", "-rz", tree], cwd=repository)
    entries = [entry.split(b"\t", 1) for entry in entries.split(b"\0") if entry]
    directory.mkdir(mode=0o755)
    links = []
    command = ["git", "--no-replace-objects", "cat-file", "--batch"]
    with subprocess.Popen(command, cwd=repository, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as git:
        for metadata, name in entries:
            mode, _, object_id = metadata.split()
            path = directory.joinpath(*path_parts(os.fsdecode(name)))
            path.parent.mkdir(parents=True, exist_ok=True)
            if mode == b"160000":
                path.mkdir()
                continue

            git.stdin.write(object_id + b"\n")
            git.stdin.flush()
            header = git.stdout.readline().split()
            if len(header) != 3 or header[:2] != [object_id, b"blob"]:
                raise ValueError(f"Cannot read snapshot blob {object_id.decode()} for {name!r}")
            size = int(header[2])
            if mode == b"120000":
                links.append((path, os.fsdecode(git.stdout.read(size))))
            else:
                with path.open("xb") as file:
                    while size:
                        chunk = git.stdout.read(min(size, 1024 * 1024))
                        if not chunk:
                            raise EOFError(f"Incomplete snapshot blob for {name!r}")
                        file.write(chunk)
                        size -= len(chunk)
                path.chmod(int(mode, 8) & 0o777)
            if git.stdout.read(1) != b"\n":
                raise ValueError(f"Incomplete snapshot blob for {name!r}")

        git.stdin.close()
        if git.wait() != 0:
            raise subprocess.CalledProcessError(git.returncode, command)

    for path, target in links:
        path.symlink_to(target)
    return b"".join(name + b"\0" for _, name in entries)


def fingerprint(root, path):
    parts = path_parts(path)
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
    action, directory, *arguments = sys.argv[1:]
    if action == "stage":
        tree, destination = arguments
        sys.stdout.buffer.write(stage(directory, tree, Path(destination)))
        return

    operation = {"capture": capture, "recover": recover}[action]
    root = os.open(directory, DIRECTORY_FLAGS)
    try:
        json.dump(operation(root, json.load(sys.stdin)), sys.stdout)
    finally:
        os.close(root)


if __name__ == "__main__":
    main()
