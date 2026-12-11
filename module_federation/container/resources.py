"""Standard resource and distribution APIs over one verified container archive."""

from __future__ import annotations

import importlib.metadata as import_metadata
import importlib.resources as resources
import io
import os
import re
import sys
from collections.abc import Callable, Iterator
from importlib.resources.abc import Traversable, TraversableResources
from pathlib import PurePosixPath
from types import ModuleType
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from .scope import ContainerScope


class ResourceSource(Protocol):
    def read_bytes(self, member: str) -> bytes: ...
    def names(self) -> tuple[str, ...]: ...


class ArchivePath(Traversable):
    def __init__(self, source: ResourceSource, path: str, check_live: Callable[[], None]) -> None:
        self.source, self.path, self.check_live = source, path.strip("/"), check_live

    @property
    def name(self) -> str:
        return PurePosixPath(self.path).name

    @property
    def parent(self) -> ArchivePath:
        parent = str(PurePosixPath(self.path).parent)
        return ArchivePath(self.source, "" if parent == "." else parent, self.check_live)

    def is_file(self) -> bool:
        self.check_live()
        return self.path in self.source.names()

    def exists(self) -> bool:
        """Distribution.files also asks locate_file() paths whether they exist."""
        return self.is_file() or self.is_dir()

    def is_dir(self) -> bool:
        self.check_live()
        prefix = self.path + "/" if self.path else ""
        return any(name.startswith(prefix) and name != self.path for name in self.source.names())

    def iterdir(self) -> Iterator[ArchivePath]:
        self.check_live()
        if not self.is_dir():
            raise NotADirectoryError(self.path)
        prefix = self.path + "/" if self.path else ""
        children = sorted({name[len(prefix):].split("/", 1)[0] for name in self.source.names() if name.startswith(prefix)})
        return iter(self.joinpath(child) for child in children if child)

    def joinpath(self, *descendants: str | os.PathLike[str]) -> ArchivePath:
        parts = [self.path]
        for descendant in descendants:
            value = os.fspath(descendant)
            if value.startswith("/") or ".." in PurePosixPath(value).parts or "\\" in value:
                raise ValueError("Archive resources require relative POSIX paths without '..'")
            parts.extend(part for part in PurePosixPath(value).parts if part != ".")
        return ArchivePath(self.source, "/".join(part for part in parts if part), self.check_live)

    def __truediv__(self, child: str | os.PathLike[str]) -> ArchivePath:
        return self.joinpath(child)

    def read_bytes(self) -> bytes:
        with self.open("rb") as stream:
            return stream.read()

    def read_text(self, encoding: str | None = None, errors: str | None = None) -> str:
        with self.open("r", encoding=encoding, errors=errors) as stream:
            return stream.read()

    def open(self, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        self.check_live()
        if mode not in ("r", "rt", "rb"):
            raise ValueError("Container resources are read-only")
        if not self.is_file():
            if self.is_dir():
                raise IsADirectoryError(self.path)
            raise FileNotFoundError(self.path)
        data = io.BytesIO(self.source.read_bytes(self.path))
        if mode == "rb":
            if args or kwargs:
                raise ValueError("Binary resource reads do not accept text options")
            return data
        return io.TextIOWrapper(data, *args, **kwargs)


class ArchiveReader(TraversableResources):
    def __init__(self, source: ResourceSource, path: str, check_live: Callable[[], None]) -> None:
        self.root = ArchivePath(source, path, check_live)

    def files(self) -> ArchivePath:
        self.root.check_live()
        return self.root


class ContainerResources(ModuleType):
    """Resolve string package names in this scope before using importlib.resources."""

    def __init__(self, scope: ContainerScope) -> None:
        super().__init__(resources.__name__, resources.__doc__)
        self._scope = scope

    def __getattr__(self, name: str) -> Any:
        if name in {"open_binary", "open_text", "read_binary", "read_text", "path", "contents", "is_resource"}:
            function = getattr(resources, name)

            def scoped(package: Any, *args: Any, **kwargs: Any) -> Any:
                return function(self._package(package, sys._getframe(1).f_globals), *args, **kwargs)

            return scoped
        return getattr(resources, name)

    def _package(self, anchor: Any, caller: dict[str, Any]) -> Any:
        self._scope._check_live()
        if isinstance(anchor, str):
            top = anchor.partition(".")[0]
            if top in self._scope.owned or top in self._scope.shared_names:
                return self._scope._import(anchor, caller, None, ("__name__",))
        return anchor

    def files(self, anchor: Any = None, **kwargs: Any) -> Traversable:
        if "package" in kwargs:
            if anchor is not None:
                raise TypeError("Pass either anchor or package")
            anchor = kwargs.pop("package")
        if kwargs:
            raise TypeError(f"Unexpected resource arguments: {', '.join(kwargs)}")
        if anchor is None:
            anchor = sys._getframe(1).f_globals.get("__package__")
        return resources.files(self._package(anchor, sys._getframe(1).f_globals))


def _normalized(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


class _EntryPoint(import_metadata.EntryPoint):
    def load(self) -> Any:
        distribution = self.dist
        assert isinstance(distribution, ArchiveDistribution)
        scope = distribution.scope
        module = scope._import(self.module, {}, None, ("__name__",))
        value = module
        for attr in self.attr.split(".") if self.attr else ():
            value = getattr(value, attr)
        return value


class ArchiveDistribution(import_metadata.Distribution):
    def __init__(self, scope: ContainerScope, source: ResourceSource, directory: str) -> None:
        self.scope, self.source, self.directory = scope, source, directory

    def read_text(self, filename: str) -> str | None:
        self.scope._check_live()
        path = f"{self.directory}/{filename}"
        if path not in self.source.names():
            return None
        return self.source.read_bytes(path).decode("utf-8")

    def locate_file(self, path: Any) -> Any:
        return ArchivePath(self.source, "", self.scope._check_live).joinpath(str(path))

    @property
    def entry_points(self) -> import_metadata.EntryPoints:
        points = []
        for point in super().entry_points:
            scoped = _EntryPoint(point.name, point.value, point.group)
            object.__setattr__(scoped, "dist", self)
            points.append(scoped)
        return import_metadata.EntryPoints(points)


class ContainerMetadata(ModuleType):
    """Container-owned distributions take precedence, without global discovery changes."""

    def __init__(self, scope: ContainerScope, source: ResourceSource) -> None:
        super().__init__(import_metadata.__name__, import_metadata.__doc__)
        self._scope, self._source = scope, source
        self._owned: dict[str, ArchiveDistribution] | None = None

    def __getattr__(self, name: str) -> Any:
        return getattr(import_metadata, name)

    def _distributions(self) -> dict[str, ArchiveDistribution]:
        self._scope._check_live()
        if self._owned is None:
            owned = {}
            for member in self._source.names():
                if member.count("/") == 1 and member.endswith(".dist-info/METADATA"):
                    distribution = ArchiveDistribution(self._scope, self._source, member.rpartition("/")[0])
                    name = distribution.metadata.get("Name")
                    if name:
                        owned[_normalized(name)] = distribution
            self._owned = owned
        return self._owned

    def distribution(self, name: str) -> import_metadata.Distribution:
        own = self._distributions().get(_normalized(name))
        return own if own is not None else import_metadata.distribution(name)

    def distributions(self, **kwargs: Any) -> Iterator[import_metadata.Distribution]:
        if kwargs.get("path") is not None or kwargs.get("context") is not None:
            return iter(import_metadata.distributions(**kwargs))
        owned = self._distributions()
        name = kwargs.get("name")
        local = [owned[_normalized(name)]] if name and _normalized(name) in owned else list(owned.values()) if not name else []
        fallback = (dist for dist in import_metadata.distributions(**kwargs) if _normalized(dist.metadata.get("Name", "")) not in owned)
        return iter([*local, *fallback])

    def version(self, name: str) -> str:
        return self.distribution(name).version

    def metadata(self, name: str) -> Any:
        return self.distribution(name).metadata

    def files(self, name: str) -> Any:
        return self.distribution(name).files

    def requires(self, name: str) -> list[str] | None:
        return self.distribution(name).requires

    def entry_points(self, **params: Any) -> import_metadata.EntryPoints:
        points = import_metadata.EntryPoints(point for dist in self.distributions() for point in dist.entry_points)
        return points.select(**params)

    def packages_distributions(self) -> dict[str, list[str]]:
        owned = self._distributions()
        result = {
            package: [name for name in names if _normalized(name) not in owned]
            for package, names in import_metadata.packages_distributions().items()
        }
        for dist in owned.values():
            top_level = dist.read_text("top_level.txt")
            packages = top_level.split() if top_level else {
                str(path).split("/", 1)[0].removesuffix(".py") for path in dist.files or ()
                if ".dist-info" not in str(path) and ("/" in str(path) or str(path).endswith(".py"))
            }
            for package in packages:
                result.setdefault(package, []).append(dist.metadata["Name"])
        return {package: names for package, names in result.items() if names}
