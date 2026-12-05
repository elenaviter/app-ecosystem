Part of [coordinator](../coordinator.md).

## Deploy before you ask for a test

The operator, 5 Dec 2026: "i noticed it quite often when you waste the test iteration which cost time and tokens
while attempt to test what os not deployed."; "you are the team who wotk in a centralized way. you know that you have
machines and that you need to get them to versions which you exoect to have before etstng"; "this happens from time
to time, quite often, which means that you do not synchronize the phases of "before to test that we need to deploy
the version which has that" whatever that deployment mean."

A live test is a phase that follows a deployment phase, never one that runs beside it. The coordinator owns the
order, because it is the one that knows every machine and what runs on it. A test against a build that lacks the
change can only fail or pass by accident, and both are paid for twice: the install, then the test again.

**The order, for every change that needs a live check:**

1. **Merged.** The change is on the ref the deployment releases.
2. **Placed.** Name every place the change runs. A project's environment file lists its places (for example: the
   board app on its runtime; a package installed on the machine that serves it; a client on each host; the machine
   an experiment runs on). One change can run in more than one place: a page in the board and a program on a
   serving machine are two deployments.
3. **Deployed.** Bring each of those places to a build that carries the change, through its own route: a runtime
   window for a board reload, a field build or field wheel on our own machines (no published release needed), a
   client switch. Releases follow; they never gate our own test.
4. **Checked.** On each place, read the build that is actually serving (a live status, the installed package's
   version and its changelog, `pb source status`), and confirm it carries the change. A recorded value, a
   message or a memory is not a check.
5. **Then the test is asked for,** and the request names, for each place: the machine, the build, and the change
   it carries, with the check's output.

**The tester's first step.** Before spending on a live test, the tester reads the serving build on the named
machine with the same check, in one command. When it is not the named build, or the request names none, the
tester stops at once and answers the coordinator with what it read. That costs one command instead of a walk.

**When a deployment is not possible yet** (a window is not due, a release is building), the test waits, and the
item's route says so: "test after <place> is at <build>". A test is never asked "meanwhile".
