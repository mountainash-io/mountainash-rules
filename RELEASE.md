# Candidate verification and publishing

[README](README.md) · [Contributing](CONTRIBUTING.md)

`build-and-release-package.yml` deliberately separates the branch-aware,
sibling-wheel **development rehearsal** from public-PyPI readiness. The rehearsal
builds settings, auth-client, data, transport, files and mountainash sibling wheels
from checked-out sources, then verifies rules' wheel and an sdist-derived wheel in
fresh external environments. Its evidence records artifact hashes, sibling revisions
and hashes, install reports, module origins, and full/direct SBOMs.

The opt-in `verify-public` job downloads the exact rehearsal wheel/sdist and
evidence artifact IDs, rechecks the `release.json` filenames and hashes, builds a
fresh wheel from the sdist, and verifies both wheels in temporary environments. It
uses public PyPI only for dependencies and build tools, source-checks static and
backend-reported dynamic build requirements, retains their actual install reports,
never consults the sibling wheelhouse, and rejects missing or non-public
install-report sources. The rebuilt wheel is verification evidence only; it is
never published.

Public verification requires compatible PyPI wheels for dependencies and build
tools. Source-only dependencies cannot pass and are not built implicitly; the
candidate's own sdist is still rebuilt through the controlled path.

For a no-publication public-only rehearsal on any allowed branch:

```sh
gh workflow run build-and-release-package.yml --repo mountainash-io/mountainash-rules \
  --ref develop -f verify_public=true -f fallback_branch=develop
```

Open PRs and manual runs are rehearsal-only and never upload. Merging a PR performs
no release action. Versions are the PEP 440 string in
`src/mountainash_rules/__version__.py` (e.g. `0.1.0`), set by the owner in the
`release/*` PR; CalVer is retired.

To publish, tag a commit that is on `main` with `v` plus exactly that version, then
approve the protected `pypi` deployment:

```sh
../mountainash-central/05.devops/releases/shared/release.sh mountainash-rules   # checks, tags v<__version__> on main, follows the run, confirms PyPI
```

The tag push runs the workflow. `build-and-verify` first requires the tag to equal
`v<__version__>`, the version to be canonical PEP 440, and the tagged commit to be an
ancestor of `origin/main`. `preflight-pypi-environment` requires reviewers on `pypi`
and exactly one deployment policy, the tag pattern `v*` (no branch policies).
`verify-public` must pass, and the `publish` job (the only one with `id-token: write`)
then waits for environment approval. It uploads the exact verified wheel/sdist with
unchanged OIDC and hash confirmation; no rebuild, asset replacement, or
`skip-existing` fallback is used. Post-publication installation accepts only
`distribution==version` from public PyPI and rejects every local/non-public
dependency source. Manual runs expose `verify_public` (false by default) and
`fallback_branch` (`develop` or `main`); tag pushes use `main` as the fallback.

See the [shared release procedures](https://github.com/mountainash-io/mountainash-central/blob/main/05.devops/releases/shared/README.md)
for the distinction between source/wheelhouse rehearsal, public-only readiness, and
actual publication.
