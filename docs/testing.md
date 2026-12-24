# Tests

Every pull request runs the tests of what it changes, and of everything in this repository that imports it. The same
workflow, started by hand, runs all of them: [Tests](../.github/workflows/tests.yml).

## On a pull request

Each part shows as a check of its own:

| A change in | Runs the tests of |
|---|---|
| `products/connection-hub` | the Connection Hub package, its command line, its app and its page, the KDCube services app, the example |
| `packages/app-foundation` | `app-foundation`, and everything above |
| `packages/service-foundation` | `service-foundation`, and everything above |
| `products/connection-hub/packages/connection-hub-go` | what a change in `products/connection-hub` runs, and the Go package |
| `products/kdcube/apps/kdcube-services@1-0` | the KDCube services app |
| `products/kdcube/tools` | the maintainer tools |
| `examples/connection-hub` | the example |
| the workflow or `.github/ci` | everything |

Which part imports which stands in [`changed_parts.py`](../.github/ci/changed_parts.py). A new package or app gets a
row there. A change of documentation alone runs none. `harness-foundation`, `capabilities-foundation` and
`economics-foundation` have no tests yet.

## Everything, by hand

Before a release, or to see how `main` stands:

```bash
gh workflow run tests.yml                                   # main
gh workflow run tests.yml --ref <branch>
gh workflow run tests.yml -f platform=<commit or branch>    # beside another commit of kdcube/kdcube than its main
```

## What the tests get

- **This repository's packages** as they stand in the change, not the published ones.
- **The platform's source**, `kdcube/kdcube` at `main`: some tests of the package and of the apps use it.
- **PostgreSQL and Redis**, empty and thrown away afterwards: each test file has a database and a Redis of its own.
- **No secret.** Nothing in these tests reaches a running service of ours.

Each test file runs in a process of its own. One that fails is run once more, alone, and the second result counts. The
runner is the platform's
[`whole_test_tree.py`](https://github.com/kdcube/kdcube/blob/main/.github/ci/whole_test_tree.py); the same command
works on a computer with Docker.

**A green check says nothing about a skipped test.** The end of each job lists the skipped tests by their reason. Not
covered: the presence helper for macOS (Rust), a sign-in at a real provider, and everything only a running KDCube shows.
[End-to-end acceptance](connection-hub/testing/end-to-end-acceptance.md) covers part of that by hand.
