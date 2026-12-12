# Releasing App Ecosystem products and foundations

Every releasable piece has an explicit source location, version source, release
record, verification gate, and publication path. A release always identifies a
committed repository snapshot. A version bump in a working tree is not a
release.

## Release the pb set

The Project Board client installs from PyPI as four packages at one version:
`app-foundation`, `service-foundation`, `connection-hub` and `project-board`.
`scripts/release-pb` releases them together. `connection-hub-cli` is not part
of the set: it has its own version and is published on its own when it is
releasable. A set release moves only the CLI's first-party dependency floors
in its `pyproject.toml`, so the CLI built from that snapshot needs the set it
was gated with. Its own version, its README (which describes the published
CLI) and the product record's `cli_package` stay. A CLI release whose
dependency metadata differs from a published CLI gets a new version.

`project-board` also pins `pm-center`, PM Center's programs and console, on
the three platforms it has wheels for (W1147), so a fresh machine that serves
a project can show PM Center. applications publishes it with its own
`pm-center-wheels` workflow, not this set. **PM Center comes first:** before
a set that moves the pin, the maintainer runs that workflow on applications
`main` with the pinned version and `publish=true`. `prepare` and `publish` refuse until that exact version is on
PyPI. On those platforms the gate's wheel smoke and `verify` prove that a
clean install opens PM Center: the relay finds the package, and its viewer
answers one read of the built-in content. Elsewhere they say the check did not
run.

`project-board` also pins `project-board-client`, the Go client that `pb agents`
and the relay's work measures run, on the same three platforms. applications
publishes it with its `project-board-client-wheels` workflow **only when the Go
client changes**, never with every set: a set release does not re-publish the
client. The pin names the newest published client and moves only when a new
client is published. `prepare`
and `publish` refuse until the pinned version is on PyPI; the gate's wheel
smoke and `verify` prove that a clean install brings a client program that
runs.

1. **Write the release notes.** *The maintainer who cuts the release.* One short file saying
   what changed since the last release. It becomes the description in each
   release record.
2. **Prepare.** *The maintainer, in the release's own worktree made from
   `origin/main`.*

   ```bash
   git -C <clone> worktree add <workspace>/wt/release-<version> origin/main
   cd <workspace>/wt/release-<version>
   pb worker workspace --path "$PWD" --item <item>   # an agent registers the tree
   scripts/release-pb prepare <YYYY.MM.DD.HHMM> --notes <file> --scratch <run> \
     --project-ref <project> --github-login <owner's login>
   ```

   The script refuses a clone's main checkout, because it switches the
   branch and changes files, and other work reads that checkout.
   `--scratch` names a folder for the environments and distributions, such
   as a `pb worker scratch --new` run. The script makes its own subfolder
   there and removes only that subfolder at the end (`--keep-scratch` leaves
   it). It also removes only the ignored build outputs that the run itself
   made in the set's packages.

   It sets the version in every file of the set and checks that no file
   still names the old one. Each package's own current version is replaced, so
   a package released on its own since the last set (connection-hub and
   app-foundation 2026.12.11.1837) moves with the rest. The managed procedure package
   (`project_board/procedures/`) is left alone: its own revision ledger
   versions it, and a version named there is the release a behaviour came
   with. The gate runs with `PB_REQUIRE_REVISION_RECORDED=1`, so procedure
   content that is not recorded under its revision fails the release instead
   of skipping. It builds and `twine check`s every distribution.
   Then it runs each package's gate the way the publish workflow does: a fresh
   environment, `pip install -e "<path>[test]"` with the set's own packages
   from the wheels just built, no source overlay, the tests, the import
   version, and a wheel smoke. It then commits on `release/<version>`, pushes
   it, and opens the release pull request. It checks that GitHub shows that
   branch, `main` and the gated commit. You should see one line per package
   ending in "passed", a `sha256` line per distribution, then the pull
   request's address. Add `--dry-run` to run all of it, commit nothing, and
   put back the files it changed. A dry run makes no GitHub call and needs no
   `--project-ref`.

   **GitHub goes through the governed route only.** Every GitHub call is
   `pb worker gh` or `pb worker push --owner-key-only` for the named
   `--project-ref`. On Claude Code, also pass
   `--runtime-kind claude-code --runtime-session-id <id>`. There is no
   ambient `gh` login and no deploy key: in `--owner-key-only` mode a failed
   push is never retried through the deploy key, even when the clone has the
   `deploykey` remote. Before each push the script fails closed:
   - the remote must be HTTPS, which only the owner key's credential helper
     answers;
   - `pb worker gh -- api user` must answer as `--github-login`.
3. **Review and merge the release pull request.** *The maintainer.* It
   changes versions and release notes only.
4. **Publish.** *The maintainer, with the release owner's approval.*

   ```bash
   scripts/release-pb publish <YYYY.MM.DD.HHMM> --scratch <run> \
     --project-ref <project> --github-login <owner's login>
   ```

   It tags the merge commit that brought the version in, pushes the tag
   through the same fail-closed route, and dispatches
   `publish-python-package.yml` once with `package=pb-set`. It waits only on
   the run whose tag, commit and dispatch time match. The workflow
   publishes the four packages one after another in dependency order. Before
   its tests, each runs its own install as a dry run until it resolves the
   ones before it three times in a row: a file the index already serves can
   still be missing from the next request (W1016). The first failure
   cancels the rest, so project-board is never published against a
   foundation that failed. The command waits for the run and then verifies.
5. **Verify.** *Done by `publish`; run it again at any time.*

   ```bash
   scripts/release-pb verify <YYYY.MM.DD.HHMM> --scratch <run>
   ```

   It checks each version on PyPI and installs `project-board==<version>` in
   a clean environment. It checks `pb --version` and that the install resolved
   the whole set at that version. Then it prints the line hosts run:
   `pb source use-release --expect-version <version>`.

**A `connection-hub` or `app-foundation` release on its own moves project-board with it.** In the same window, project-board's floors on `connection-hub[client]` and `app-foundation[data-bus]` are raised on `main` to the new version, and project-board's tests and clean-wheel smoke run against the new wheels before publishing. Machines install pb from `main`, so pb never floats onto a Connection Hub version it was not tested with.

If a run fails, correct it with a new version: PyPI versions are immutable,
and a failed run has published only the packages before the failure.

The gate below is the reference for what each step checks, and for releasing
any other piece.

## Release units

| Piece | Source | Version source | Release record | Publication |
| --- | --- | --- | --- | --- |
| Connection Hub product | `products/connection-hub` | `products/connection-hub/release.yaml` | `products/connection-hub/release.yaml` | Product tag and component workflows |
| `connection-hub` Python distribution | `products/connection-hub/packages/connection-hub` | `pyproject.toml` and `connection_hub.__version__` | Product `release.yaml` | `publish-python-package.yml` |
| `connection-hub-cli` Python distribution | `products/connection-hub/packages/connection-hub-cli` | `pyproject.toml` and `connection_hub_cli.__version__` | Product `release.yaml` | `publish-python-package.yml` |
| Connection Hub macOS presence helper | `products/connection-hub/packages/connection-hub-presence-helper-macos` | Product `release.yaml`; injected into the binary and app metadata by `build-app.sh --version` | Product `release.yaml` | Signed and notarized zip plus manifest on the matching GitHub release |
| Connection Hub KDCube app | `products/connection-hub/apps/connection-hub@1-0` | Bundle release record | `products/connection-hub/apps/connection-hub@1-0/release.yaml` | KDCube bundle source ref |
| `app-foundation` | `packages/app-foundation` | `pyproject.toml` and `app_foundation.__version__` | `packages/app-foundation/release.yaml` when released | `publish-python-package.yml` |
| `service-foundation` | `packages/service-foundation` | `pyproject.toml` and `service_foundation.__version__` | `packages/service-foundation/release.yaml` when released | `publish-python-package.yml` |
| `harness-foundation` | `packages/harness-foundation` | `pyproject.toml` and `harness_foundation.__version__` | `packages/harness-foundation/release.yaml` when released | `publish-python-package.yml` |
| `capabilities-foundation` | `packages/capabilities-foundation` | `pyproject.toml` and `capabilities_foundation.__version__` | `packages/capabilities-foundation/release.yaml` | `publish-python-package.yml` |
| `economics-foundation` | `packages/economics-foundation` | `pyproject.toml` and `economics_foundation.__version__` | `packages/economics-foundation/release.yaml` | `publish-python-package.yml` |
| `project-board` | `products/project-board/packages/project-board` | `pyproject.toml` and `project_board.__version__` | `products/project-board/packages/project-board/release.yaml` | `publish-python-package.yml` |

## Version and tag contract

Author release versions as `YYYY.MM.DD.HHMM` in Berlin time, for example
`2026.09.01.1120`. This is a PEP 440 release version. Python package indexes and
installers may display its canonical form without leading zeroes, such as
`2026.9.1.1120`; both forms identify the same Python version.

The repository tag is the exact authored version. A product release record
contains:

- the exact version in `product.ref` and `config.version`;
- a description of the changes in that source snapshot;
- the released component paths and each published component version.

Shared foundations use the same fields in their package-local `release.yaml`
when they are released. One tag may cover several pieces only when the same
committed snapshot intentionally releases them together.

## Release gate

For each piece selected for release:

1. Update its release record with the exact version and changes.
2. Update each published package's `pyproject.toml`, import `__version__`, and
   README to the same authored version.
3. Run the piece's complete tests the way the publish workflow runs them: a
   fresh virtual environment, `pip install -e "<path>[test]"` with its
   dependencies from the package index, and no source overlay on
   `PYTHONPATH`. A source overlay supplies packages the published extras may
   not declare; on 2026-09-26 it hid a `connection-hub` test failure that
   stopped that release in CI. `connection-hub` runs
   `products/connection-hub/packages/connection-hub/tests`;
   `connection-hub-cli` runs
   `products/connection-hub/packages/connection-hub-cli/tests`;
   `project-board` runs
   `products/project-board/packages/project-board/tests` and a clean-wheel
   command, procedure-data, source-selection, and relay-bootstrap smoke;
   planning-marker foundations run install, import, and version smoke checks.
4. Build the wheel and source distribution with `python -m build`.
5. Run `python -m twine check` on every artifact.
6. Install the wheel in a fresh virtual environment and verify the imported
   version.
7. Commit the complete release snapshot and push it.
8. Create the exact version tag on that commit and push the tag.
9. Dispatch `.github/workflows/publish-python-package.yml` from that tag with
   `package=<distribution>` and `expected_version=<authored version>`.
10. Wait for the workflow to complete, verify the version through the PyPI
    project API, and install it in a second clean environment.

The workflow repeats tests, build, metadata checks, and clean-wheel smoke. For
Connection Hub it also verifies that the product release record, distribution
metadata, import version, workflow input, and source tag all agree.

## Native macOS helper gate

The Connection Hub macOS presence helper is released with the Connection Hub
product version. Before tagging that product release:

1. Add the helper path and exact version to the product `release.yaml` component
   map.
2. Run locked Rust tests, strict Clippy, formatting, release checking, the
   dependency advisory scan, and the packaging lifecycle suite.
3. Build with `scripts/build-app.sh` using the Developer ID Application
   identity, exact 10-character Team ID, matching provisioning profile, and a
   `notarytool` keychain profile.
4. Complete the real provisioned interactive test while a tester is present.
   Cancellation must dispatch no operation; approval must dispatch one exact
   operation; changed input must require another prompt; cleanup must remove the
   disposable protected item.
5. Verify the candidate's signature, entitlement, embedded profile,
   notarization ticket, Gatekeeper assessment, version, architecture, archive
   checksum, and absence of the interactive-check binary and disposable test
   values.
6. Install, upgrade, and uninstall from clean macOS accounts. A failed candidate
   must preserve the current version, and failed protected-session cleanup must
   preserve the installed helper.
7. Attach `ConnectionHubPresenceHelper-<version>.zip` and
   `manifest-<version>.txt` to the GitHub release for the exact product tag.
   Publish the expected Team ID and archive SHA-256 in the release notes.
8. Verify the documented `connection-hub` integration against the released
   artifact before announcing the user-presence path as supported.

The canonical user and maintainer procedure is
[Protect KDCube Management On macOS With User Presence](connection-hub/macos-user-presence-helper.md).

The repository currently has no workflow that publishes this native artifact.
`publish-python-package.yml` publishes Python distributions only. Add a
reviewed native release workflow or execute and record an explicit supervised
GitHub-release attachment procedure before the first helper release.

PyPI versions are immutable. Correct a release with a new calendar version.
After a package is visible on PyPI, consumers may raise their requirement floor
to the released calendar family.

## PyPI authentication

The workflow uses PyPI trusted publishing through GitHub's OIDC identity. Each
PyPI project needs a one-time trusted-publisher registration for:

```text
owner: elenaviter
repository: app-ecosystem
workflow: publish-python-package.yml
environment: (empty)
```

No PyPI token is stored in this repository. A local manual upload is reserved
for initial recovery and uses a credential supplied outside the repository
without writing it into shell history or logs.

### Build a native CLI artifact

Release builders can package the Go CLI from a clean Applications checkout at
an exact commit. The builder needs Git, Go and a SHA-256 tool. The native build selects the exact Go toolchain
pinned in the Applications module.

```sh
scripts/release-pb build-native /path/to/applications "$commit" linux-amd64 /path/to/new-output
```

The supported targets are `darwin-arm64`, `darwin-amd64`, `linux-arm64` and
`linux-amd64`. The output contains `pb`, its SHA-256 digest, the source commit,
the platform, the pinned Go version, and a deterministic compressed archive with an external checksum. The build
tests the native entrypoint and checks the binary's embedded Git revision
before packaging it. The native entrypoint runs compiled Go commands even
when `PB_PYTHON_CLIENT` is set.

Place the four output directories under a common parent, named for their
platforms. Generate the release manifest after all four builds succeed.

```sh
scripts/release-pb manifest-native "$version" /path/to/targets > manifest.json
```

The manifest records the release version, source commit, Go version and both
checksums for each target. All four outputs must report the same source
commit and Go version.

This build step produces the CLI artifact. Release publication, source
selection and relay-service integration are separate steps.
