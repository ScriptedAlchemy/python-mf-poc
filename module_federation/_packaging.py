"""Read existing Python packaging outputs without importing their code."""

from __future__ import annotations

import base64
import csv
import importlib.metadata
import re
import sys
from dataclasses import dataclass
from email.parser import BytesParser, Parser
from hashlib import sha256
from io import StringIO
from pathlib import Path, PurePosixPath
from zipfile import BadZipFile, ZipFile

from ._build_inputs import InputError, is_native_file
from .config import _exact_pep440_key
from .container.manifest import is_relative_file


@dataclass
class DistributionInput:
    name: str
    version: str
    files: dict[str, Path | bytes]


def _native(relative: str, name: str) -> None:
    if is_native_file(relative):
        raise InputError(
            f"{name} contains a compiled extension or native library ({relative}) and cannot be bundled. "
            'Install an ABI-compatible version in the host and share it with import = "installed", singleton = true.'
        )


def _python_floor(tags: list[str]) -> tuple[int, int] | None:
    """The oldest generic Python 3 tag accepted by the portable-wheel subset."""
    minors = []
    for value in tags:
        if not value.endswith("-none-any"):
            continue
        for interpreter in value.removesuffix("-none-any").split("."):
            if interpreter == "py3":
                return (3, 0)
            if match := re.fullmatch(r"py3(0|[1-9][0-9]*)", interpreter):
                minors.append(int(match[1]))
    return (3, min(minors)) if minors else None


def _identity(metadata: bytes, where: str) -> tuple[str, str]:
    values = BytesParser().parsebytes(metadata)
    name, version = values.get("Name"), values.get("Version")
    if (
        not name or re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?", name) is None
        or not version or _exact_pep440_key(version) is None
    ):
        raise InputError(f"{where} has missing or invalid distribution Name/Version metadata")
    return name, version


def _record(files: dict[str, Path | bytes], directory: str) -> None:
    """RECORD describes the published archive layout, including relocated wheel purelib files."""
    relative = f"{directory}/RECORD"
    output = StringIO(newline="")
    rows = csv.writer(output, lineterminator="\n")
    for path, source in sorted(files.items()):
        if path == relative:
            continue
        data = source.read_bytes() if isinstance(source, Path) else source
        digest = base64.urlsafe_b64encode(sha256(data).digest()).rstrip(b"=").decode("ascii")
        rows.writerow((path, f"sha256={digest}", len(data)))
    rows.writerow((relative, "", ""))
    files[relative] = output.getvalue().encode("utf-8")


def read_wheel(path: Path) -> DistributionInput:
    """Normalize a pure-Python wheel's import tree, resources, types and distribution metadata."""
    try:
        with ZipFile(path) as archive:
            names = [info.filename for info in archive.infolist() if not info.is_dir()]
            if len(names) != len(set(names)):
                raise InputError(f"Wheel {path} contains duplicate file names")
            metadata_files = [name for name in names if len(PurePosixPath(name).parts) == 2 and name.endswith(".dist-info/METADATA")]
            if len(metadata_files) != 1:
                raise InputError(f"Wheel {path} must contain exactly one .dist-info/METADATA")
            metadata_file = metadata_files[0]
            directory = metadata_file.rpartition("/")[0]
            name, version = _identity(archive.read(metadata_file), str(path))
            if f"{directory}/WHEEL" not in names or f"{directory}/RECORD" not in names:
                raise InputError(f"Wheel {path} is missing WHEEL or RECORD metadata")
            wheel = BytesParser().parsebytes(archive.read(f"{directory}/WHEEL"))
            if not re.fullmatch(r"1\.[0-9]+", wheel.get("Wheel-Version", "")):
                raise InputError(f"Wheel {path.name} has an unsupported Wheel-Version; only major version 1 is supported")
            tags = wheel.get_all("Tag", [])
            if wheel.get("Root-Is-Purelib", "").lower() != "true" or not tags or any(
                not tag.endswith("-none-any") for tag in tags
            ):
                raise InputError(
                    f"Wheel {path.name} is not a portable pure-Python wheel (tags: {', '.join(tags) or 'missing'}). "
                    'Install its compatible native/platform distribution in the host and share it with import = "installed", singleton = true.'
                )
            floor = _python_floor(tags)
            if floor is None:
                raise InputError(f"Wheel {path.name} needs a portable Python 3 interpreter tag, such as py3-none-any")
            if tuple(sys.version_info[:2]) < floor:
                raise InputError(f"Wheel {path.name} requires Python >={floor[0]}.{floor[1]}; use a compatible build interpreter")
            files: dict[str, Path | bytes] = {}
            data_directory = f"{directory.removesuffix('.dist-info')}.data"
            for member in names:
                if not is_relative_file(member):
                    raise InputError(f"Invalid wheel file {member!r} in {path}")
                parts = PurePosixPath(member).parts
                if "__pycache__" in parts or member.endswith((".pyc", ".pyo")):
                    continue
                if parts[0] == directory and parts[-1] in ("RECORD.jws", "RECORD.p7s"):
                    continue
                if member.endswith(".pth"):
                    raise InputError(f"Wheel {path.name} needs a .pth installation hook; supply a non-editable wheel with importable package files")
                relative = member
                if parts[0] == data_directory:
                    if len(parts) < 3 or parts[1] not in ("purelib", "platlib"):
                        raise InputError(
                            f"Wheel {path.name} installs {member!r} outside its import tree. "
                            "Put remote resources inside a Python package before building its wheel."
                        )
                    relative = "/".join(parts[2:])
                _native(relative, name)
                if relative in files:
                    raise InputError(f"Wheel {path.name} has conflicting installed path {relative!r}")
                files[relative] = archive.read(member)
    except (BadZipFile, OSError) as exc:
        raise InputError(f"Cannot read wheel {path}: {exc}") from exc
    _record(files, directory)
    return DistributionInput(name, version, files)


def distribution_files(dist: importlib.metadata.Distribution) -> DistributionInput:
    """Retain portable installed files and standard metadata, excluding installation-local provenance."""
    text = dist.read_text("METADATA") or dist.read_text("PKG-INFO")
    if text is None:
        raise InputError("Installed distribution has no METADATA or PKG-INFO; build a wheel for this package")
    metadata = text.encode("utf-8")
    name, version = _identity(metadata, "Installed distribution")
    entries = dist.files
    if not entries:
        raise InputError(f"{name}=={version} has no installed file record; build and supply a wheel instead")
    metadata_dirs = {
        entry.parts[0] for entry in entries if len(entry.parts) > 1 and entry.parts[0].endswith(".dist-info")
    }
    if len(metadata_dirs) > 1:
        raise InputError(f"{name}=={version} contains multiple distribution metadata directories")
    directory = next(iter(metadata_dirs), f"{name.replace('-', '_')}-{version}.dist-info")
    files: dict[str, Path | bytes] = {}
    for entry in entries:
        parts = entry.parts
        if (
            not parts or parts[0] in ("..", "bin", "Scripts") or "__pycache__" in parts
            or parts[0].endswith(".egg-info") or entry.suffix in (".pyc", ".pyo")
            or (parts[0] == directory and entry.name in ("INSTALLER", "REQUESTED", "direct_url.json", "RECORD"))
        ):
            continue
        if parts[0] == directory and entry.name in ("RECORD.jws", "RECORD.p7s"):
            continue
        relative = entry.as_posix()
        if entry.suffix == ".pth":
            raise InputError(f"{name}=={version} needs a .pth installation hook; build and supply a non-editable wheel instead")
        if not is_relative_file(relative):
            raise InputError(f"Invalid bundled file {relative!r}")
        _native(relative, name)
        source = dist.locate_file(entry)
        files[relative] = source if isinstance(source, Path) else entry.read_binary()
    # Some editable/legacy installations have an incomplete file record. Keep
    # their standard metadata, but never follow backend-specific editable hooks.
    files.setdefault(f"{directory}/METADATA", metadata)
    for file in ("WHEEL", "entry_points.txt", "top_level.txt"):
        if (value := dist.read_text(file)) is not None:
            files.setdefault(f"{directory}/{file}", value.encode("utf-8"))
    _record(files, directory)
    return DistributionInput(name, version, files)


def distribution_identities(files: dict[str, Path | bytes]) -> list[dict[str, str]]:
    """Exact producer identities available to versioned manifest writers."""
    records = []
    for relative, source in sorted(files.items()):
        if len(PurePosixPath(relative).parts) != 2 or not relative.endswith(".dist-info/METADATA"):
            continue
        data = source.read_bytes() if isinstance(source, Path) else source
        name, version = _identity(data, relative)
        metadata = Parser().parsestr(data.decode("utf-8"))
        record = {"name": name, "version": version, "metadata": relative.rpartition("/")[0]}
        if requires := metadata.get("Requires-Python"):
            record["requiresPython"] = requires
        wheel_source = files.get(f"{record['metadata']}/WHEEL")
        if wheel_source is not None:
            wheel_data = wheel_source.read_bytes() if isinstance(wheel_source, Path) else wheel_source
            floor = _python_floor(BytesParser().parsebytes(wheel_data).get_all("Tag", []))
            if floor is not None and floor[1]:
                minimum = f">={floor[0]}.{floor[1]}"
                record["requiresPython"] = ",".join(filter(None, (record.get("requiresPython"), minimum)))
        records.append(record)
    return records
