"""Write Magma archives with a stable member order and metadata."""

import gzip
import stat
import tarfile


def write_tar_gz(directory, destination, name):
    paths = sorted(directory.rglob("*"), key=lambda path: path.relative_to(directory).as_posix())
    with destination.open("wb") as raw, \
            gzip.GzipFile(filename="", mode="wb", fileobj=raw, mtime=0, compresslevel=6) as compressed, \
            tarfile.open(fileobj=compressed, mode="w|") as stream:
        for path in (directory, *paths):
            relative = name if path == directory else f"{name}/{path.relative_to(directory).as_posix()}"
            info = stream.gettarinfo(str(path), arcname=relative)
            info.mtime = info.uid = info.gid = 0
            info.uname = info.gname = ""
            if info.isdir():
                info.mode = 0o755
                stream.addfile(info)
            elif info.isfile():
                info.mode = 0o755 if info.mode & (stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH) else 0o644
                with path.open("rb") as data:
                    stream.addfile(info, data)
            else:
                raise ValueError(f"Magma archives require regular files and directories: {relative}")
