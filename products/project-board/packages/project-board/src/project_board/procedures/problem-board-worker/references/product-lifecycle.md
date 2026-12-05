---
id: project-board.worker-reference.product-lifecycle
title: The Product Lifecycle And Its Phases
summary: Every change moves through the same phases in order, from its product-tree area to captured knowledge; each phase has an owner, an entry condition and the evidence that ends it, and no phase starts before the one it depends on has ended.
tags: [procedure, problem-board, lifecycle, phases]
keywords: [lifecycle, phases, plan, build, review, merge, deploy, check, live test, release, capture, close, field build, serving build, keeper hand-off]
see_also:
  - ./coordinator/deploy-before-you-ask-for-a-test.md
  - ./coordinator/reload-refresh-restart.md
  - ./collaboration/rule-5-the-merge-gate.md
  - ./pm-center.md
  - ./knowledge-keeper.md
---

# The Product Lifecycle And Its Phases

The operator, 5 Dec 2026: "this means our project docs are not mature. procedures are not mature. its in overall
board skill. which in overall tells about the product lifecycle and how to run phases on it."

A project's team builds its product in phases. Every change, from a one-line fix to a feature, goes through the same
ones in the same order. A phase starts only when the phase it depends on has ended with its evidence; running two
dependent phases side by side wastes the second one (a test of a build that lacks the change can only fail, and is
paid for twice). The coordinator keeps the phases synchronized across the team and its machines, because it alone
knows every machine and what runs on each.

| Phase | Owner | Starts when | Ends with (evidence) | How |
| --- | --- | --- | --- | --- |
| 0. Place | the item's author | a need is named | the item, its product-tree area, and what PM Center already holds for that area (knowledge, tests, procedures, journal) | [Work through PM Center](pm-center.md); [collaboration Rule 14](collaboration/rule-14-search-before-you-file-an-item.md) |
| 1. Build | the builder | the item is routed | a pushed branch at an exact head, its tests run, the change's documentation in the same change | [collaboration Rule 2](collaboration/rule-2-work-on-a-branch-exchange-through-a-change-request.md), [Rule 13](collaboration/rule-13-a-behaviour-change-carries-its-documentation-in-the.md) |
| 2. Review | an independent reviewer | a head is named | GO or changes, at that exact head; a later head needs the delta reviewed | [source and review](source-and-review.md) |
| 3. Merge | the merger the route names | GO at the head | the merge commit on the ref the deployment releases | [collaboration Rule 5](collaboration/rule-5-the-merge-gate.md) |
| 4. Deploy | the coordinator | the merge | every place the change runs is at a build that carries it: a runtime window, a field build or field wheel on our own machines, a client switch | [Deploy before you ask for a test](coordinator/deploy-before-you-ask-for-a-test.md), [Reload, refresh, restart](coordinator/reload-refresh-restart.md) |
| 5. Check | the coordinator | each deployment | on each place, the build actually serving, read live, carries the change | the same |
| 6. Live test | the tester the route names | phase 5 for every place the test touches | the result, naming machine and build; the tester first reads the serving build itself and stops if it is not the named one | the same; [test window](test-window.md) |
| 7. Release | the package's releaser | the change is wanted beyond our machines | the published version (date and time, `YYYY.MM.DD.HHMM`), checked on each platform; it never gates phases 4 to 6 on our own machines | the package's own release procedure |
| 8. Capture | the author hands off; the keeper integrates | a milestone of the area | a signed hand-off, and the area's knowledge, tests and journal updated | [knowledge keeper](knowledge-keeper.md); [journaling](journaling.md) |
| 9. Close | the coordinator | phases 6 and 8 for the item | the item done with its evidence and links | [Accept, return, cancel](coordinator/accept-return-cancel.md) |

**Where a change runs** decides phase 4. A project's environment file names its places: for example a board app on
its runtime, a package on the machine that serves it, a client on each host, the machine an experiment runs on. One
change can run in several places, and each is its own deployment.

**When a phase cannot start yet,** the item's route says what it waits for and on whom ("test after spark1 is at
pm-center 2026.12.05.2016"). Nothing dependent is asked for "meanwhile".
