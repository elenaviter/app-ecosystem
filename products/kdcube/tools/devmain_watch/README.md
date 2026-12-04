# dev-main watch

A health watch for a maintainer's local KDCube runtime that also serves the Problem Board (the `dev-main` host).
Every minute it checks the runtime read-only, decides, runs **at most one safe recovery action**, records the
incident and alerts. It needs no credential and no third-party package.

## What it checks

| Check | Problem code | Safe action |
| --- | --- | --- |
| Docker engine answers; the VM's network is not hung (`virtio_net … TX timeout`, `no route to host`) | `docker_unreachable` | `docker desktop restart`, on the second consecutive pass |
| The referent stack's app containers are up (chat-proc, chat-ingress, metrics, web-proxy) | `stack_down` | `kdcube start --workdir <referent>` on the images already built |
| chat-proc and kdcube-secrets are healthy | `service_unhealthy` | none: a person decides |
| No Redis `Too many connections` in chat-ingress over the last two minutes | `redis_pool_exhausted` | restart chat-ingress, on the second consecutive pass |
| The board answers `project.plan.index`; the relay is not in backoff | `board_down` | relay kickstart, only when the stack is healthy and the relay sits in backoff |
| Host-vault certificates: critical at 7 days or less | `vault_cert_critical` | none: renewal is a person's step |
| Host-vault certificates: 8 to 30 days left; free disk below 20 GB | warnings `vault_cert_expiring`, `disk_low` | none, ever |

**Never:** a refresh, a rollback, a prune or any removal, a descriptor change, a Card change. Those are runtime
windows agreed with the other teams, or the operator's decision.

## Limits

- At most one action per pass, and none within 15 minutes of the last one.
- After three actions in one incident it stops and hands the incident to a person (`handed_off`).
- While `~/.kdcube/devmain-watch/WINDOW` exists (an installer writes it at a runtime window's START and removes it
  at the ALL CLEAR), it only observes.

## Records and alerts

Under `~/.kdcube/devmain-watch/`:
- `incidents/<id>.json`: every pass of an incident, with its checks, verdict and action receipt (command name, exit
  code, duration). It never holds command output or values.
- `ACTIVE`: one line while an incident is open. Coordinators check it in their recurring guard turn, and relay it
  session to session when the board is down. The watch never writes to a session socket.
- `state.json` and `warnings.json`: what the watch remembers between passes.

On an incident, an action or a recovery, it shows a macOS notification and, when the board answers, mails the
project's coordinator. A warning alerts once when it appears or changes.

## Install

```sh
cd products/kdcube/tools/devmain_watch
python3 install.py                 # show what would be installed
python3 install.py --apply         # install, dry-run passes only (decides and records, never acts)
python3 install.py --apply --live  # allow the safe actions
python3 install.py --remove        # uninstall; records stay
python3 -m devmain_watch.run --dry-run --home /tmp/watch   # one pass by hand
```

## Tests

```sh
python3 -m unittest discover -s tests
```

The tests replay two real outages: expired host-vault certificates, and a Docker VM network hang followed by
exited app containers and a relay in backoff. They also cover the limits, the window lock, the warning alerts and
the safe-action set.
