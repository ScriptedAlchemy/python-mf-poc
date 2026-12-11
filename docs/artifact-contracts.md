# Artifact contracts

Each manifest has a `release_id`: a SHA-256 digest of its canonical JSON
contract, including the archive digest, exposes, remote dependencies, shared
configuration, and Python metadata. The self-referential `buildInfo.hash` and
`python.releaseId` fields and the builder's `pluginVersion` are excluded.
Object-key order and JSON whitespace do not affect the ID. This identifies
the declared release; it is not a signature or a claim of publisher identity.

The builder writes this ID into the existing `metaData.buildInfo.hash` field.
Legacy manifests without that field also have a derived identity when read by
the runtime. Source bytes continue to be checked against the exact archive
digest and size before any module is executed.

## Versioned Python metadata

The default manifest remains the existing schema (version 0). Its wire fields
remain readable by existing consumers. Schema 1 is an explicit publisher
choice for consumers using a runtime that understands the new metadata.
New runtimes continue to read schema 0; old runtimes cannot read schema 1.

Schema 1 adds the following optional fields under `python`:

| Field | Meaning |
| --- | --- |
| `schemaVersion` | `1`; unknown revisions fail before loading source. |
| `releaseId` | Identity of this complete manifest contract. |
| `requiresPython` | Supported interpreter release constraints. |
| `requiredCapabilities` | Runtime capabilities required by this artifact. |
| `installedRequirements` | Distribution names mapped to exact PEP 440 versions, or `"*"` for presence. |
| `distributions` | Exact bundled distribution versions, retaining epochs, post releases and local labels. |

Runtime loads check environment prerequisites after reading the manifest and
before fetching its source archive. A missing installed prerequisite is an error with
provisioning guidance; the runtime never runs pip to alter the host environment.
Static type generation validates the manifest schema and archive integrity but
does not require the producer's interpreter, installed distributions, or runtime
capabilities. It reads declarations without executing provider code.

The runtime recognizes `python-source-v1`, `private-imports`, `share-scopes`,
`release-identity`, `package-resources`, `distribution-metadata`, and
`typed-contracts`. Declare only capabilities the remote requires. A capability
check confirms runtime support; application features such as generated typed
bindings still need to be selected by the host.

`requiresPython` accepts comma-intersected numeric release constraints such as
`">=3.11,<4"`, `"~=3.11.2"`, or `">=3.11,!=3.13.*"`. Operators are `>=`, `>`,
`<=`, `<`, `==`, `!=`, and `~=`; wildcard suffixes are supported for `==` and
`!=`. These checks compare the interpreter's numeric release tuple. Other
syntax is rejected explicitly. Package dependency markers and resolution
belong to build tooling, rather than this interpreter preflight.

Installed requirements use exact distribution identity, for example
`{"torch": "2.7.0+cpu", "pydantic": "*"}`. Version ranges are not accepted in
this field. The negotiated federation API version remains semver-compatible;
exact distribution versions are retained separately and do not change share
selection or singleton rules.

Adding compatibility metadata does not make an archive able to provide native
extensions. Such packages remain installed prerequisites of the interpreter.
