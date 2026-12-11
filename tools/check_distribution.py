"""Exercise built artifacts outside the checkout, without runtime dependencies."""

from __future__ import annotations

import argparse
import os
from pathlib import Path, PurePosixPath
import subprocess
import sys
import tarfile
from tempfile import TemporaryDirectory
import venv


def artifact(directory: Path, pattern: str) -> Path:
    matches = list(directory.glob(pattern))
    if len(matches) != 1:
        raise ValueError(f"Expected one {pattern} in {directory}, found {len(matches)}; use a clean build directory")
    return matches[0].resolve()


def write(path: Path, contents: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(contents, encoding="utf-8")


def check_wheel(wheel: Path, root: Path, env: dict[str, str], check_types: bool) -> None:
    environment = root / "venv"
    venv.EnvBuilder(with_pip=True).create(environment)
    scripts = environment / ("Scripts" if os.name == "nt" else "bin")
    python = scripts / ("python.exe" if os.name == "nt" else "python")
    federation = scripts / ("federation.exe" if os.name == "nt" else "federation")

    def run(*args: str | Path) -> None:
        subprocess.run([str(arg) for arg in args], cwd=root, env=env, check=True)

    run(python, "-I", "-m", "pip", "install", "--no-deps", "--no-index", wheel)
    run(python, "-I", "-c", "\n".join([
        "from importlib import metadata, resources",
        "import module_federation",
        "assert module_federation.__version__ == metadata.version('module-federation'), 'Installed version metadata disagrees with __version__'",
        "assert resources.files('module_federation').joinpath('py.typed').is_file(), 'Wheel is missing module_federation/py.typed'",
    ]))
    write(root / "remote" / "pyproject.toml", '''[tool.federation]
name = "catalog"
version = "1.0.0"
[tool.federation.exposes]
"./pricing" = "pricing"
''')
    write(root / "remote" / "pricing.py", "def total_cents(quantity: int) -> int:\n    return 1200 * quantity\n")
    write(root / "pyproject.toml", '''[tool.federation]
name = "shop"
[tool.federation.remotes]
catalog = "remote/dist/mf-manifest.json"
''')
    run(federation, "build", "--project", "remote")
    run(python, "-I", "-m", "module_federation", "types", "--project", ".")
    write(root / "consumer.py", '''from typing import TYPE_CHECKING
from module_federation import create_instance
from module_federation.config import load_config

host = create_instance(load_config(".").user_options())
if TYPE_CHECKING:
    from catalog import pricing
else:
    pricing = host.load_remote("catalog/pricing")

assert pricing.total_cents(3) == 3600
''')
    run(python, "-I", "consumer.py")

    if check_types:
        write(root / "mypy.ini", "[mypy]\nmypy_path = .federation/types\n")
        command = [
            sys.executable, "-I", "-m", "mypy", "--python-executable", str(python),
            "--config-file", "mypy.ini", "--no-incremental", "--cache-dir", os.devnull,
            "--no-pretty", "--show-error-codes",
        ]
        run(*command, "consumer.py")
        write(root / "invalid.py", '''from module_federation import Remote
from catalog import pricing
Remote(42, "remote/dist/mf-manifest.json")
pricing.total_cents("3")
''')
        result = subprocess.run([*command, "invalid.py"], cwd=root, env=env, capture_output=True, text=True)
        errors = [line for line in result.stdout.splitlines() if ": error:" in line]
        if result.returncode != 1 or len(errors) != 2 or not all("[arg-type]" in line for line in errors):
            raise AssertionError(f"Expected two consumer argument errors, got:\n{result.stdout}{result.stderr}")
    print("Installed wheel: CLI, remote loading, generated types and metadata passed", flush=True)


def check_sdist(sdist: Path, root: Path, env: dict[str, str]) -> None:
    with tarfile.open(sdist) as archive:
        for member in archive.getmembers():
            parts = PurePosixPath(member.name).parts
            if len(parts) > 4 and parts[1] == "examples":
                project_path = parts[4:]
                if any(part in {".federation", "venv", "dist", "build"} or part.startswith(".venv") for part in project_path):
                    raise ValueError(f"Source distribution includes an example cache or build output: {member.name}")
        archive.extractall(root, filter="data")
    projects = [path for path in root.iterdir() if (path / "pyproject.toml").is_file()]
    if len(projects) != 1:
        raise ValueError(f"Expected one source project in {sdist}")
    subprocess.run([sys.executable, "-m", "pytest", "-q"], cwd=projects[0], env=env, check=True)
    print("Source distribution: packaged test suite passed", flush=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, help="build output directory containing one wheel and one sdist")
    parser.add_argument("--check-types", action="store_true", help="also check installed types with mypy")
    parser.add_argument("--check-sdist", action="store_true", help="also run pytest from the extracted sdist")
    args = parser.parse_args()
    wheel = artifact(args.directory, "*.whl")
    sdist = artifact(args.directory, "*.tar.gz") if args.check_sdist else None
    env = {key: value for key, value in os.environ.items() if key not in {"PYTHONPATH", "PYTHONHOME", "MYPYPATH"}}
    with TemporaryDirectory(prefix="federation-dist-") as temporary:
        root = Path(temporary)
        wheel_root = root / "wheel"
        wheel_root.mkdir()
        check_wheel(wheel, wheel_root, env, args.check_types)
        if sdist is not None:
            source_root = root / "source"
            source_root.mkdir()
            check_sdist(sdist, source_root, env)


if __name__ == "__main__":
    main()
