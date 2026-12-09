# Releasing

`.github/workflows/release.yml` publishes `module-federation` to PyPI. You start it by hand. It authenticates with PyPI Trusted Publishing, which exchanges a GitHub OIDC token for a short-lived upload token. No API token is stored in the repository or in GitHub secrets.

## One-time setup on PyPI

A PyPI owner of the project does this once.

1. Open https://pypi.org/manage/project/module-federation/settings/publishing/.
2. Add a GitHub Actions publisher with these values.

   | Field | Value |
   | --- | --- |
   | Owner | `ScriptedAlchemy` |
   | Repository name | `python-mf-poc` |
   | Workflow name | `release.yml` |
   | Environment name | `pypi` |

To publish to TestPyPI as well, add the same publisher at https://test.pypi.org/manage/account/publishing/ with the environment name `testpypi`. TestPyPI accepts a pending publisher for a project that does not exist there yet.

If the repository is renamed or moved, update the publisher. PyPI matches the owner, repository, workflow file, and environment exactly.

## Publish a release

1. Set `version` in `pyproject.toml` and merge that change to `main`. PyPI never accepts the same version twice. Version 0.0.1 is taken by the placeholder that reserved the name.
2. Start the workflow from `main`.

   ```bash
   gh workflow run release.yml --ref main -f repository=pypi
   ```

   The Actions tab has the same control under **Release**, **Run workflow**.

The workflow runs three jobs in order.

1. **Test and build.** It runs the test suite and the upstream oracle, stops if the index already has this version, builds the sdist and wheel, and checks their metadata.
2. **Publish.** It uploads both files through Trusted Publishing.
3. **Tag and GitHub release.** For PyPI only, it creates the tag `v<version>` at the released commit and a GitHub release with the two files attached.

## Try it on TestPyPI first

```bash
gh workflow run release.yml --ref <branch> -f repository=testpypi
```

The `pypi` environment accepts runs from `main` only. The `testpypi` environment accepts any branch, so a release can be rehearsed before it merges.

## When a run fails

- **`invalid-publisher` in the publish job.** PyPI found no trusted publisher that matches this repository, workflow file, and environment. Compare the four values above with the publisher on PyPI.
- **"already on pypi.org" in the build job.** Bump the version.
- **The publish job waits for approval.** The environment has required reviewers. Approve the deployment in the run's page.
