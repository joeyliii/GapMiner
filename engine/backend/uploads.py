"""Expand PDF/ZIP uploads in memory and locate an original member for the browser."""
import io
import stat
import struct
import zipfile
import zlib
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import BinaryIO

MAX_ARCHIVE_BYTES = 200 * 1024 * 1024
_MAX_DEPTH = 12


class UploadError(ValueError):
    pass


@dataclass
class UploadedPDF:
    name: str
    data: bytes
    upload_index: int
    member_indices: list[int]


def _member_name(entry: zipfile.ZipInfo) -> str:
    name = entry.filename
    if not entry.flag_bits & 0x800:
        try:
            name = name.encode("cp437").decode("utf-8")
        except UnicodeError:
            pass
    parts = PurePosixPath(name.replace("\\", "/")).parts
    if (entry.is_dir() or not parts or stat.S_ISLNK(entry.external_attr >> 16)
            or any(p in ("/", "..") or p.casefold() == "__macosx" or p.startswith("._") for p in parts)):
        return ""
    return parts[-1]


def _walk(data, label, upload_index, indices, budget, wanted):
    if len(indices) >= _MAX_DEPTH:
        raise UploadError(f"{label} 的 ZIP 嵌套层级过深。")
    try:
        # UploadFile already provides a seekable stream. Read the central directory
        # before expanding any members, without copying the complete upload again.
        stream = io.BytesIO(data) if isinstance(data, bytes) else data
        with zipfile.ZipFile(stream) as archive:
            entries = archive.infolist()
            budget[0] -= sum(e.file_size for e in entries)
            if budget[0] < 0:
                raise UploadError(f"{label} 解包后超过单包 200 MB 上限（含嵌套 ZIP）。")
            if wanted is None:
                positions = range(len(entries))
            elif wanted and type(wanted[0]) is int and 0 <= wanted[0] < len(entries):
                positions = [wanted[0]]
            else:
                raise UploadError("指定的原文不在此压缩包内。")
            for i in positions:
                entry = entries[i]
                name = _member_name(entry)
                ext = PurePosixPath(name).suffix.lower()
                if ext not in (".pdf", ".zip"):
                    continue
                if entry.flag_bits & 1:
                    raise UploadError(f"{label} 包含需要密码的成员，请先解锁压缩包。")
                # Read through ZipExtFile for CRC verification, with an explicit upper bound.
                with archive.open(entry) as member:
                    content = member.read(entry.file_size + 1)
                if len(content) != entry.file_size:
                    raise UploadError(f"{label} 内的 {name} 长度与 ZIP 目录不一致。")
                path = [*indices, i]
                if ext == ".pdf":
                    if wanted is None or len(wanted) == 1:
                        yield UploadedPDF(name, content, upload_index, path)
                else:
                    yield from _walk(content, label, upload_index, path, budget,
                                     None if wanted is None else wanted[1:])
    except (zipfile.BadZipFile, EOFError, OSError, RuntimeError, UnicodeError, struct.error, zlib.error) as err:
        raise UploadError(f"{label} 压缩包损坏或压缩格式不可读，请重新打包。") from err


def expand_uploaded_files(files: list[tuple[str, bytes | BinaryIO]]) -> list[UploadedPDF]:
    expanded = []
    for index, (name, data) in enumerate(files):
        name = PurePosixPath(name.replace("\\", "/")).name
        if name.lower().endswith(".zip"):
            before = len(expanded)
            expanded.extend(_walk(data, name, index, [], [MAX_ARCHIVE_BYTES], None))
            if len(expanded) == before:
                raise UploadError(f"{name} 中没有可用的 PDF 文件。")
        elif name.lower().endswith(".pdf"):
            expanded.append(UploadedPDF(name, data if isinstance(data, bytes) else data.read(), index, []))
        else:
            raise UploadError(f"{name} 的格式不受支持，请上传 PDF 或 ZIP。")
    if not expanded:
        raise UploadError("请至少上传一份 PDF 或含 PDF 的 ZIP。")
    return expanded


def read_source_pdf(data: bytes | BinaryIO, label: str, member_indices: list[int]) -> bytes:
    if not member_indices or len(member_indices) > _MAX_DEPTH or any(type(n) is not int or n < 0 for n in member_indices):
        raise UploadError("无效的 ZIP 原文位置。")
    members = list(_walk(data, label, 0, [], [MAX_ARCHIVE_BYTES], member_indices))
    if len(members) != 1:
        raise UploadError("未找到对应的原始 PDF。")
    return members[0].data
