# Packaging Python remotes

A federation archive can contain Python modules, package resources, producer
type declarations, and standard distribution metadata. Its import paths belong
to the container. Building or loading an archive does not add its files to the
host's global import path or install its distributions into the host environment.

The runtime remains standard-library only. Existing flat projects keep their
current discovery and sharing behavior. Source layouts, wheel inputs, dependency
resolution, compression, and versioned compatibility declarations are explicit
build options.

## Source roots and package mappings

For a conventional src layout:

~~~toml
[tool.federation]
name = "inventory"
sourceRoots = ["src"]
include = ["inventory/data/*.json", "inventory/templates/*"]

[tool.federation.exposes]
"./api" = "inventory.api"
~~~

The file src/inventory/api.py becomes inventory/api.py in the archive and
imports as inventory.api inside its container. Multiple source roots may
contribute different modules to one archive. Conflicting import names or archive
paths fail the build instead of choosing one input by discovery order.

For an existing directory whose physical path differs from its import name:

~~~toml
[tool.federation]
name = "inventory"
packages = { "company.inventory" = "python_impl" }
include = ["company/inventory/data/*"]

[tool.federation.exposes]
"./api" = "company.inventory.api"
~~~

Here python_impl/__init__.py becomes company/inventory/__init__.py. Parent
namespace packages are created as needed. Package mappings also support
directories without an initializer.

Input paths are resolved relative to the directory containing pyproject.toml.
When sourceRoots is omitted, ordinary configurations use the project directory.
Supplying packages, wheels, or buildBackend changes that implicit default to an
empty list, so source trees and wheel contents are not collected twice. Set
sourceRoots explicitly when combining those inputs with additional source files.
An explicit empty sourceRoots list collects no project source tree.

Producer .pyi files and py.typed markers are included automatically. Other
project data is selected with include globs, matched against normalized archive
paths. Exclude globs match normalized archive paths and original project-relative
paths. Automatic source discovery skips hidden directories, virtual environments,
build outputs, bytecode, node_modules, tests, and typed facades carrying the
federation generator's exact ownership marker.

## Use an existing wheel or build backend

Wheel inputs use the files already selected by the project's packaging backend,
including data, types, metadata, licenses, and entry-point definitions:

~~~toml
[tool.federation]
name = "inventory"
wheels = ["wheelhouse/inventory-1.2.0-py3-none-any.whl"]

[tool.federation.exposes]
"./api" = "inventory.api"
~~~

Keep wheel inputs separate from the federation output directory. For example,
generate the wheel into wheelhouse, then run federation build to publish dist.
The wheels setting takes concrete local file paths.

Alternatively, use the project's existing build-system declaration:

~~~sh
python -m pip install "module-federation[build]"
~~~

~~~toml
[tool.federation]
name = "inventory"
buildBackend = true

[tool.federation.exposes]
"./api" = "inventory.api"
~~~

This invokes the optional PyPA build frontend as a subprocess, asks the configured
backend for a wheel, and packages that wheel's contents. Backend configuration
and build isolation remain the frontend's responsibility. The temporary wheel
is removed after the build. The build frontend is a build-time dependency.

Direct wheel inputs must be portable Python 3 wheels with a purelib root,
an ABI tag of none, and a platform tag of any. A version-specific generic tag
such as py312 requires a compatible build interpreter. Versioned manifests also
carry that tag's minimum Python version for host preflight, including when the
wheel's METADATA omits Requires-Python. Wheel purelib and platlib data
subtrees are normalized into the archive's import tree. Files intended for
environment-wide scripts, headers, or data directories are rejected with an
actionable message; put remote resources inside an importable package.
Editable-install .pth hooks are unsupported because the container does not
modify or execute the host's installation hooks.

Standard METADATA, WHEEL, entry-point definitions, and license files are retained.
RECORD is regenerated for the published paths. Installation-local provenance
such as INSTALLER and direct_url.json, bytecode, and signatures over the old
RECORD are omitted. Metadata queries describe the distributions owned by that
container's archive; they do not describe every provider selected by sharing.

## Resolve transitive dependencies with pip

By default, a bundled share still includes only its explicitly selected
distribution, and supplying a wheel does not install its dependencies.
To resolve dependencies of wheel inputs and bundled shares together:

~~~toml
[tool.federation]
name = "inventory"
buildBackend = true
bundleDependencies = true
constraints = ["constraints.txt"]
manifestVersion = 1

[tool.federation.exposes]
"./api" = "inventory.api"
~~~

The builder delegates dependency markers, version selection, and dependency
conflicts to pip. It does not implement another dependency resolver. Use the
same pip-compatible constraints produced by the project's dependency workflow.
Nested local constraint files participate in cache identity. Pin the transitive
versions in those files when builds need reproducible dependency selection.
Normal pip index, mirror, and offline wheelhouse configuration applies.

All resolved pure-Python distributions become private container modules.
They are not automatically registered as shared providers: shared still controls
which import names participate in federation's existing version negotiation.
Declared installed shares and installedRequirements remain host prerequisites
and are omitted from the archive. Exact installed versions also constrain pip's
resolution, so a remote cannot resolve against a different native dependency
than the one it declares for its host.

The resolver installs into an isolated staging directory. Completed installations
are published under a per-resolution lock, so concurrent outputs share one
completed result and interrupted builds do not expose partial installations.
The cache key includes requested roots, wheel content, constraint-file content,
exact installed prerequisites, interpreter version, and platform. A completed
resolution is reused without contacting an index. Changing a pinned input
produces a new resolution.

The optional resolver requires pip in the CLI environment. With a uv tool
installation, include pip in that tool environment. The deployed host does not
need pip, the build frontend, or another runtime packaging dependency.

## Native dependencies and exact identity

Compiled extensions and native libraries are not bundled into private source
namespaces. Provision an ABI-compatible installation in the host, share its
import name as installed, and declare the required distribution identity:

~~~toml
[tool.federation]
name = "inference"
buildBackend = true
bundleDependencies = true
manifestVersion = 1
requiresPython = ">=3.11,<4"
installedRequirements = { numpy = "2.0.0" }

[tool.federation.shared.numpy]
import = "installed"
singleton = true
~~~

Use the version selected by the deployment's dependency lock in place of the
example version. A separate distribution field is required on a share when its
import name and distribution name differ.

Versioned manifests retain full distribution versions, including PEP 440 epochs,
post releases, local labels, and additional release components. For example,
1!2.3.post4+vendor.7 remains that exact identity in metadata and in the manifest's
distribution table. Module Federation's shared version negotiation still uses
its existing semver projection and range rules. Exact packaging identity and
shared-version compatibility serve different purposes.

Setting manifestVersion to 1 enables requiresPython, requiredCapabilities, and
installedRequirements. Python constraints from packaged distribution metadata
are combined with an explicit requiresPython constraint. Installed requirements
map distribution names to exact PEP 440 versions, or "*" to require presence.
They are checked before remote code executes. Compatibility declarations with
the legacy manifest format are rejected rather than silently dropped.

See [artifact contracts](artifact-contracts.md) for the complete compatibility
and release-identity contract.

## Read resources and metadata inside remote code

Use standard Python APIs from container-owned modules:

~~~python
from importlib import metadata, resources

settings = resources.files("inventory").joinpath("data/settings.json").read_text(
    encoding="utf-8"
)
version = metadata.version("inventory")

with resources.as_file(resources.files("inventory").joinpath("data/model.bin")) as path:
    consume_file(path)

for point in metadata.entry_points(group="inventory.plugins"):
    plugin = point.load()
~~~

String package names resolve in the container's scope. Resource files are
read-only; as_file provides a temporary local file when a library needs a real
path. Distribution queries prefer archive-owned metadata and fall back to the
host for distributions the archive does not own. Archive-owned entry points load
their modules through the container's import rules.

Two remotes can therefore own different versions of the same pure-Python
distribution and read different package data without registering either version
in global package discovery. Code that opens paths relative to __file__, uses
pkg_resources-specific installation behavior, or expects a mutable installation
directory still needs adaptation to standard resource APIs.

## Compression

The compression option accepts stored, the compatibility-preserving default,
or deflated. Both modes use sorted archive members and fixed file metadata for
repeatable output from identical inputs. Deflated trades CPU time for smaller
transfers. Reproducible compressed bytes also depend on using the same compression
implementation; pin the build environment when comparing artifact hashes across
machines.

## Packaging standards

- [Wheel distribution format](https://packaging.python.org/en/latest/specifications/binary-distribution-format/)
- [PyPA build frontend](https://build.pypa.io/en/stable/)
- [pip install and dependency resolution](https://pip.pypa.io/en/stable/cli/pip_install/)
- [Python distribution metadata APIs](https://docs.python.org/3/library/importlib.metadata.html)
- [Python package resource APIs](https://docs.python.org/3/library/importlib.resources.html)
- [Distributing type information](https://typing.python.org/en/latest/spec/distributing.html)
