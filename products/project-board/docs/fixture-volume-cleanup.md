---
id: project-board-fixture-volume-cleanup
title: Docker test fixture volume cleanup
summary: Preview stale local Docker test-fixture volumes on the worker's machine.
tags:
  - project-board
  - testing
  - docker
---

# Docker test fixture volume cleanup

Run this from an enrolled worker on the machine that owns the test fixtures.
The command uses the local Docker Unix socket and writes a candidate plan
in Project Board's local state directory.

Start with a dry run. This is also the command to use in a daily check that
reports cleanup candidates.

```sh
pb worker fixture-volumes --project-ref "$project_ref" --work-ref "$work_ref"
```

By default the plan selects dangling, unconfigured local volumes older than
24 hours with the exact label `kdcube.test-fixture=problem-board-suite`.
The command prints the candidate count, the plan file and its digest.

For legacy anonymous fixtures, add `--inventory "$inventory"` to the dry run.
The inventory is a TSV with the columns `created`, `name`, `size` and
`label_group`. Each data row uses the observed Docker creation time through
seconds, a 64-digit lowercase hexadecimal volume name and the group
`anonymous`. The current Docker inspection must match the creation time and
anonymous label.

The plan records what the worker inspected. Removal requires a governed host
authorization and an execution mechanism that can keep the reviewed volume
identity stable through deletion.
