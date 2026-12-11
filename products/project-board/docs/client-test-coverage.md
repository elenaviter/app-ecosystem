# Python client test coverage

## Measurement on 10 December 2026

Commit `dd9f4cd4b8c6ca79b3647c4bb5495f0bfc45c9f8`, tree
`8176b6520fa811eefc5f6407b2b1cf3d0b434f13`, clean checkout. The run used
Python 3.12.3, Coverage.py 7.16.2, pytest 9.1.1 and pytest-xdist 3.8.0.

Line coverage was **78.8%** (42,347 of 53,760 statements). Branch coverage
was **68.2%** (12,673 of 18,582 directions). The instrumented suite returned
exit 1 with 4,884 passed, 8 skipped and 2 failed.

- `tests/test_w933_hashlib_prerequisite.py::test_a_real_python_whose_blake2_cannot_load_is_not_ready`
  received different diagnostic wording with subprocess coverage enabled.
  The test passed without instrumentation.
- `tests/test_relay_resident.py::test_a_standby_machine_waits_quietly_keeps_no_lease_and_serves_when_the_board_admits_it`
  stalled in the four-worker run. The worker was stopped and pytest completed.
  The test passed in isolation and without instrumentation.

The run records observed coverage. The stalled test may have left some paths
unmeasured. The isolated passes do not resolve the parallel-run failure.

### Rewrite priorities

1. Durable state, worker commands and relay recovery. Pin whoami, leases,
   settlement, event delivery, reconnect and restart from outside the executable.
2. Public command and service contracts. Pin outputs, refusal codes, exit
   status, project and profile selection, and procedure verification.
3. Compatibility paths for on-disk state and migrations. Establish which
   deployed data must still open before deciding what migration code to carry.

### Per-module results

Ordered by missed statements plus missed branch directions. The table measures
Python implementation coverage. The conformance suite measures observable
behavior and has a separate set of gaps.

| Module | Lines covered / total | Line % | Branches covered / total | Branch % | Gap |
| --- | ---: | ---: | ---: | ---: | ---: |
| `project_board/client/store.py` | 3,803 / 5,330 | 71.4 | 1,193 / 1,928 | 61.9 | 2,262 |
| `project_board/client/cli.py` | 3,812 / 5,165 | 73.8 | 885 / 1,542 | 57.4 | 2,010 |
| `project_board/client/relay.py` | 4,646 / 5,563 | 83.5 | 1,382 / 1,818 | 76.0 | 1,353 |
| `project_board/client/render.py` | 1,530 / 2,171 | 70.5 | 751 / 1,294 | 58.0 | 1,184 |
| `project_board/client/plan_cutover.py` | 75 / 438 | 17.1 | 0 / 144 | 0.0 | 507 |
| `project_board/client/plan_migration.py` | 38 / 363 | 10.5 | 0 / 168 | 0.0 | 493 |
| `project_board/client/relay_resident.py` | 1,196 / 1,503 | 79.6 | 326 / 446 | 73.1 | 427 |
| `project_board/client/plan_storage.py` | 43 / 244 | 17.6 | 0 / 98 | 0.0 | 299 |
| `project_board/client/console_counts.py` | 63 / 247 | 25.5 | 10 / 120 | 8.3 | 294 |
| `project_board/client/plan_sync.py` | 212 / 410 | 51.7 | 39 / 128 | 30.5 | 287 |
| `project_board/client/journals.py` | 844 / 1,016 | 83.1 | 268 / 376 | 71.3 | 280 |
| `project_board/client/machine_terminal.py` | 982 / 1,147 | 85.6 | 336 / 416 | 80.8 | 245 |
| `project_board/client/reference_migration.py` | 22 / 179 | 12.3 | 0 / 74 | 0.0 | 231 |
| `project_board/contract/project_report_contract.py` | 0 / 164 | 0.0 | 0 / 66 | 0.0 | 230 |
| `project_board/contract/plan_nodes.py` | 85 / 235 | 36.2 | 8 / 82 | 9.8 | 224 |
| `project_board/client/relay_source.py` | 371 / 500 | 74.2 | 101 / 168 | 60.1 | 196 |
| `project_board/client/codex_queue.py` | 26 / 156 | 16.7 | 0 / 48 | 0.0 | 178 |
| `project_board/client/authorization.py` | 364 / 473 | 77.0 | 125 / 180 | 69.4 | 164 |
| `project_board/contract/scoped_collection.py` | 94 / 208 | 45.2 | 13 / 62 | 21.0 | 163 |
| `project_board/client/procedures.py` | 425 / 516 | 82.4 | 154 / 214 | 72.0 | 151 |
| `project_board/client/commands.py` | 15 / 105 | 14.3 | 0 / 60 | 0.0 | 150 |
| `project_board/client/session.py` | 331 / 433 | 76.4 | 111 / 156 | 71.2 | 147 |
| `project_board/client/machine.py` | 448 / 565 | 79.3 | 108 / 134 | 80.6 | 143 |
| `project_board/client/host_config.py` | 646 / 726 | 89.0 | 200 / 262 | 76.3 | 142 |
| `project_board/client/coordinate_queue.py` | 296 / 406 | 72.9 | 59 / 86 | 68.6 | 137 |
| `project_board/client/relay_core_view.py` | 775 / 866 | 89.5 | 180 / 224 | 80.4 | 135 |
| `project_board/client/relay_service.py` | 175 / 273 | 64.1 | 29 / 66 | 43.9 | 135 |
| `project_board/contract/reference_records.py` | 43 / 125 | 34.4 | 8 / 60 | 13.3 | 134 |
| `project_board/client/project_connect.py` | 299 / 386 | 77.5 | 100 / 140 | 71.4 | 127 |
| `project_board/client/release_install.py` | 347 / 424 | 81.8 | 88 / 136 | 64.7 | 125 |
| `project_board/client/first_run.py` | 100 / 181 | 55.2 | 31 / 72 | 43.1 | 122 |
| `project_board/client/mcp_client.py` | 122 / 202 | 60.4 | 21 / 60 | 35.0 | 119 |
| `project_board/client/connect.py` | 515 / 610 | 84.4 | 109 / 130 | 83.8 | 116 |
| `project_board/client/machine_agents.py` | 884 / 963 | 91.8 | 277 / 314 | 88.2 | 116 |
| `project_board/client/relay_trace.py` | 711 / 776 | 91.6 | 163 / 202 | 80.7 | 104 |
| `project_board/contract/plan_assignment_outcomes.py` | 15 / 81 | 18.5 | 0 / 36 | 0.0 | 102 |
| `project_board/client/quarantine.py` | 39 / 113 | 34.5 | 6 / 32 | 18.8 | 100 |
| `project_board/contract/reference_artifacts.py` | 29 / 93 | 31.2 | 1 / 34 | 2.9 | 97 |
| `project_board/client/codex_quota.py` | 95 / 164 | 57.9 | 30 / 54 | 55.6 | 93 |
| `project_board/client/projection.py` | 13 / 74 | 17.6 | 0 / 32 | 0.0 | 93 |
| `project_board/client/contested.py` | 10 / 65 | 15.4 | 0 / 32 | 0.0 | 87 |
| `project_board/client/runtime_launch.py` | 209 / 266 | 78.6 | 88 / 118 | 74.6 | 87 |
| `project_board/client/local_state_maintenance.py` | 388 / 441 | 88.0 | 148 / 180 | 82.2 | 85 |
| `project_board/contract/mailbox_reconciliation_publication.py` | 41 / 95 | 43.2 | 11 / 42 | 26.2 | 85 |
| `project_board/contract/refs.py` | 122 / 174 | 70.1 | 38 / 70 | 54.3 | 84 |
| `project_board/client/limit_state.py` | 341 / 390 | 87.4 | 144 / 176 | 81.8 | 81 |
| `project_board/client/source_control.py` | 214 / 262 | 81.7 | 57 / 90 | 63.3 | 81 |
| `project_board/client/journal_operation_status.py` | 85 / 138 | 61.6 | 13 / 38 | 34.2 | 78 |
| `project_board/client/scope_lease_store.py` | 62 / 107 | 57.9 | 5 / 26 | 19.2 | 66 |
| `project_board/client/scratch.py` | 343 / 384 | 89.3 | 127 / 152 | 83.6 | 66 |
| `project_board/client/coordinate_recovery.py` | 168 / 200 | 84.0 | 39 / 68 | 57.4 | 61 |
| `project_board/client/journal_operations.py` | 176 / 214 | 82.2 | 44 / 66 | 66.7 | 60 |
| `project_board/client/relay_admission.py` | 65 / 109 | 59.6 | 16 / 30 | 53.3 | 58 |
| `project_board/client/knowledge_migration.py` | 315 / 348 | 90.5 | 102 / 126 | 81.0 | 57 |
| `project_board/client/relay_journal_write.py` | 286 / 328 | 87.2 | 79 / 90 | 87.8 | 53 |
| `project_board/contract/delivery_failures.py` | 103 / 134 | 76.9 | 40 / 62 | 64.5 | 53 |
| `project_board/client/card_link.py` | 392 / 419 | 93.6 | 129 / 154 | 83.8 | 52 |
| `project_board/client/outbox_store.py` | 241 / 274 | 88.0 | 104 / 122 | 85.2 | 51 |
| `project_board/contract/plan_index.py` | 62 / 93 | 66.7 | 12 / 32 | 37.5 | 51 |
| `project_board/client/session_delivery.py` | 80 / 110 | 72.7 | 21 / 40 | 52.5 | 49 |
| `project_board/client/knowledge_reads.py` | 181 / 211 | 85.8 | 64 / 82 | 78.0 | 48 |
| `project_board/client/relay_pacing.py` | 300 / 331 | 90.6 | 101 / 116 | 87.1 | 46 |
| `project_board/contract/work_lifecycle.py` | 36 / 65 | 55.4 | 2 / 18 | 11.1 | 45 |
| `project_board/client/agents_local.py` | 250 / 284 | 88.0 | 66 / 74 | 89.2 | 42 |
| `project_board/client/mail_attachments.py` | 131 / 153 | 85.6 | 38 / 58 | 65.5 | 42 |
| `project_board/client/relay_faults.py` | 107 / 137 | 78.1 | 24 / 36 | 66.7 | 42 |
| `project_board/contract/heartbeat_reply.py` | 197 / 220 | 89.5 | 95 / 114 | 83.3 | 42 |
| `project_board/client/claude_profile_commands.py` | 66 / 91 | 72.5 | 16 / 32 | 50.0 | 41 |
| `project_board/client/outbox_outcomes.py` | 15 / 44 | 34.1 | 0 / 12 | 0.0 | 41 |
| `project_board/contract/mailbox_reconciliation_contract.py` | 71 / 94 | 75.5 | 18 / 34 | 52.9 | 39 |
| `project_board/client/mail_history.py` | 130 / 149 | 87.2 | 55 / 74 | 74.3 | 38 |
| `project_board/client/operation_ledger.py` | 96 / 121 | 79.3 | 23 / 36 | 63.9 | 38 |
| `project_board/client/assignment_store.py` | 90 / 110 | 81.8 | 21 / 38 | 55.3 | 37 |
| `project_board/client/claude_profile_migration.py` | 249 / 270 | 92.2 | 84 / 100 | 84.0 | 37 |
| `project_board/client/plan_authority.py` | 43 / 64 | 67.2 | 8 / 24 | 33.3 | 37 |
| `project_board/client/claude_settings.py` | 341 / 363 | 93.9 | 136 / 150 | 90.7 | 36 |
| `project_board/client/pb_update.py` | 158 / 186 | 84.9 | 48 / 56 | 85.7 | 36 |
| `project_board/client/relay_project_files.py` | 225 / 246 | 91.5 | 69 / 82 | 84.1 | 34 |
| `project_board/client/io.py` | 188 / 208 | 90.4 | 41 / 54 | 75.9 | 33 |
| `project_board/client/code_entrypoint.py` | 20 / 40 | 50.0 | 6 / 18 | 33.3 | 32 |
| `project_board/client/reconciliation_receipts.py` | 200 / 220 | 90.9 | 60 / 72 | 83.3 | 32 |
| `project_board/client/relay_logging.py` | 237 / 258 | 91.9 | 59 / 70 | 84.3 | 32 |
| `project_board/client/workspace_migration.py` | 106 / 124 | 85.5 | 48 / 62 | 77.4 | 32 |
| `project_board/client/idempotency_store.py` | 69 / 89 | 77.5 | 21 / 32 | 65.6 | 31 |
| `project_board/client/local_store.py` | 345 / 365 | 94.5 | 115 / 126 | 91.3 | 31 |
| `project_board/client/outbox_drain.py` | 120 / 141 | 85.1 | 30 / 40 | 75.0 | 31 |
| `project_board/client/workspace_report.py` | 138 / 157 | 87.9 | 56 / 68 | 82.4 | 31 |
| `project_board/contract/runtime_account.py` | 44 / 63 | 69.8 | 18 / 30 | 60.0 | 31 |
| `project_board/client/inbox_retire.py` | 133 / 149 | 89.3 | 54 / 68 | 79.4 | 30 |
| `project_board/client/push_index_check.py` | 85 / 105 | 81.0 | 32 / 42 | 76.2 | 30 |
| `project_board/client/core_skills.py` | 240 / 257 | 93.4 | 96 / 108 | 88.9 | 29 |
| `project_board/client/journal_history.py` | 198 / 213 | 93.0 | 60 / 74 | 81.1 | 29 |
| `project_board/client/read_roots.py` | 105 / 123 | 85.4 | 31 / 42 | 73.8 | 29 |
| `project_board/client/run_utility.py` | 214 / 233 | 91.8 | 64 / 74 | 86.5 | 29 |
| `project_board/client/terminal_stream.py` | 154 / 177 | 87.0 | 46 / 52 | 88.5 | 29 |
| `project_board/client/backups.py` | 179 / 195 | 91.8 | 53 / 64 | 82.8 | 27 |
| `project_board/client/keyed_history.py` | 60 / 77 | 77.9 | 14 / 24 | 58.3 | 27 |
| `project_board/client/relay_transcriber.py` | 283 / 300 | 94.3 | 80 / 90 | 88.9 | 27 |
| `project_board/client/agent_process.py` | 137 / 153 | 89.5 | 72 / 82 | 87.8 | 26 |
| `project_board/client/operation_store.py` | 96 / 114 | 84.2 | 26 / 34 | 76.5 | 26 |
| `project_board/client/prerequisites.py` | 241 / 261 | 92.3 | 70 / 76 | 92.1 | 26 |
| `project_board/client/entrypoint.py` | 132 / 147 | 89.8 | 58 / 68 | 85.3 | 25 |
| `project_board/client/host_settings.py` | 169 / 186 | 90.9 | 44 / 52 | 84.6 | 25 |
| `project_board/client/project_setup.py` | 109 / 124 | 87.9 | 41 / 50 | 82.0 | 24 |
| `project_board/client/prose_arguments.py` | 99 / 115 | 86.1 | 52 / 60 | 86.7 | 24 |
| `project_board/client/workspace_sweep.py` | 216 / 232 | 93.1 | 100 / 108 | 92.6 | 24 |
| `project_board/client/agent_services.py` | 131 / 143 | 91.6 | 35 / 46 | 76.1 | 23 |
| `project_board/contract/operation_shapes.py` | 248 / 259 | 95.8 | 137 / 148 | 92.6 | 22 |
| `project_board/client/return_reconciliation.py` | 154 / 167 | 92.2 | 44 / 52 | 84.6 | 21 |
| `project_board/client/mail_delivery.py` | 144 / 156 | 92.3 | 46 / 54 | 85.2 | 20 |
| `project_board/client/pb_report.py` | 99 / 113 | 87.6 | 20 / 26 | 76.9 | 20 |
| `project_board/client/project_folders.py` | 105 / 123 | 85.4 | 36 / 38 | 94.7 | 20 |
| `project_board/contract/mail_addresses.py` | 32 / 43 | 74.4 | 9 / 18 | 50.0 | 20 |
| `project_board/client/source_composite.py` | 65 / 76 | 85.5 | 16 / 24 | 66.7 | 19 |
| `project_board/client/builtins_cache.py` | 156 / 168 | 92.9 | 38 / 44 | 86.4 | 18 |
| `project_board/client/experiment_settings.py` | 108 / 120 | 90.0 | 38 / 44 | 86.4 | 18 |
| `project_board/client/keyring_unlock.py` | 75 / 87 | 86.2 | 20 / 26 | 76.9 | 18 |
| `project_board/client/project_area.py` | 95 / 107 | 88.8 | 30 / 36 | 83.3 | 18 |
| `project_board/client/machine_folders.py` | 72 / 84 | 85.7 | 29 / 34 | 85.3 | 17 |
| `project_board/client/runtime_account.py` | 88 / 99 | 88.9 | 24 / 30 | 80.0 | 17 |
| `project_board/client/experiment_relay.py` | 197 / 204 | 96.6 | 69 / 78 | 88.5 | 16 |
| `project_board/client/relay_failures.py` | 56 / 68 | 82.4 | 14 / 18 | 77.8 | 16 |
| `project_board/client/source_manifest.py` | 78 / 86 | 90.7 | 16 / 24 | 66.7 | 16 |
| `project_board/client/sweep_plan.py` | 100 / 112 | 89.3 | 14 / 18 | 77.8 | 16 |
| `project_board/contract/operation_outcomes.py` | 56 / 64 | 87.5 | 24 / 32 | 75.0 | 16 |
| `project_board/contract/worker_stream.py` | 27 / 38 | 71.1 | 9 / 14 | 64.3 | 16 |
| `project_board/client/github_key.py` | 183 / 196 | 93.4 | 82 / 84 | 97.6 | 15 |
| `project_board/client/journal_running.py` | 143 / 153 | 93.5 | 39 / 44 | 88.6 | 15 |
| `project_board/client/local_wake.py` | 90 / 99 | 90.9 | 6 / 12 | 50.0 | 15 |
| `project_board/client/runtime_model.py` | 109 / 119 | 91.6 | 39 / 44 | 88.6 | 15 |
| `project_board/client/worker_watch.py` | 65 / 74 | 87.8 | 13 / 18 | 72.2 | 14 |
| `project_board/client/workspace_instructions.py` | 158 / 166 | 95.2 | 62 / 68 | 91.2 | 14 |
| `project_board/contract/mail_attachments.py` | 53 / 61 | 86.9 | 28 / 34 | 82.4 | 14 |
| `project_board/contract/plan_host.py` | 14 / 24 | 58.3 | 0 / 4 | 0.0 | 14 |
| `project_board/client/journal_search.py` | 110 / 121 | 90.9 | 14 / 16 | 87.5 | 13 |
| `project_board/client/resume_command.py` | 128 / 134 | 95.5 | 49 / 56 | 87.5 | 13 |
| `project_board/client/claude_profile.py` | 137 / 145 | 94.5 | 36 / 40 | 90.0 | 12 |
| `project_board/client/kept_session.py` | 105 / 108 | 97.2 | 17 / 26 | 65.4 | 12 |
| `project_board/client/reconciliation_replay.py` | 130 / 136 | 95.6 | 42 / 48 | 87.5 | 12 |
| `project_board/client/work_measures.py` | 111 / 121 | 91.7 | 22 / 24 | 91.7 | 12 |
| `project_board/client/account_skills.py` | 119 / 124 | 96.0 | 42 / 48 | 87.5 | 11 |
| `project_board/client/person_path.py` | 69 / 76 | 90.8 | 16 / 20 | 80.0 | 11 |
| `project_board/contract/worker_operation_contract.py` | 36 / 44 | 81.8 | 9 / 12 | 75.0 | 11 |
| `project_board/client/join.py` | 168 / 175 | 96.0 | 35 / 38 | 92.1 | 10 |
| `project_board/client/journal_operation_contract.py` | 16 / 23 | 69.6 | 1 / 4 | 25.0 | 10 |
| `project_board/client/message_timing.py` | 115 / 122 | 94.3 | 33 / 36 | 91.7 | 10 |
| `project_board/contract/worker_identity.py` | 49 / 55 | 89.1 | 8 / 12 | 66.7 | 10 |
| `project_board/client/source_versions.py` | 68 / 77 | 88.3 | 20 / 20 | 100.0 | 9 |
| `project_board/client/worktree_files.py` | 96 / 101 | 95.0 | 26 / 30 | 86.7 | 9 |
| `project_board/client/codex_profile.py` | 73 / 81 | 90.1 | 26 / 26 | 100.0 | 8 |
| `project_board/client/coordinate_contract.py` | 19 / 24 | 79.2 | 5 / 8 | 62.5 | 8 |
| `project_board/client/history_migration.py` | 66 / 71 | 93.0 | 13 / 16 | 81.2 | 8 |
| `project_board/client/knowledge_location.py` | 133 / 137 | 97.1 | 56 / 60 | 93.3 | 8 |
| `project_board/client/project_files.py` | 50 / 55 | 90.9 | 11 / 14 | 78.6 | 8 |
| `project_board/client/relay_channel_status.py` | 129 / 133 | 97.0 | 30 / 34 | 88.2 | 8 |
| `project_board/client/workspace_size.py` | 116 / 122 | 95.1 | 26 / 28 | 92.9 | 8 |
| `project_board/client/heartbeat_team.py` | 92 / 97 | 94.8 | 24 / 26 | 92.3 | 7 |
| `project_board/client/journal_receipt_identity.py` | 34 / 38 | 89.5 | 3 / 6 | 50.0 | 7 |
| `project_board/client/journal_write.py` | 77 / 80 | 96.2 | 20 / 24 | 83.3 | 7 |
| `project_board/client/relay_profiler.py` | 87 / 92 | 94.6 | 14 / 16 | 87.5 | 7 |
| `project_board/contract/errors.py` | 16 / 21 | 76.2 | 0 / 2 | 0.0 | 7 |
| `project_board/client/stop_guard.py` | 35 / 40 | 87.5 | 9 / 10 | 90.0 | 6 |
| `project_board/client/heartbeat_reply.py` | 95 / 98 | 96.9 | 22 / 24 | 91.7 | 5 |
| `project_board/client/journal_settings.py` | 53 / 56 | 94.6 | 10 / 12 | 83.3 | 5 |
| `project_board/client/off_loop.py` | 92 / 96 | 95.8 | 21 / 22 | 95.5 | 5 |
| `project_board/client/reconciliation_publication.py` | 72 / 74 | 97.3 | 19 / 22 | 86.4 | 5 |
| `project_board/client/serial_walker.py` | 41 / 45 | 91.1 | 7 / 8 | 87.5 | 5 |
| `project_board/client/speech_install.py` | 90 / 95 | 94.7 | 14 / 14 | 100.0 | 5 |
| `project_board/contract/operator_mail_contract.py` | 22 / 25 | 88.0 | 4 / 6 | 66.7 | 5 |
| `project_board/contract/resident_view.py` | 47 / 50 | 94.0 | 22 / 24 | 91.7 | 5 |
| `project_board/client/diagnostics.py` | 21 / 23 | 91.3 | 4 / 6 | 66.7 | 4 |
| `project_board/client/journal_receipt_precondition.py` | 18 / 20 | 90.0 | 8 / 10 | 80.0 | 4 |
| `project_board/client/journal_receipt_store.py` | 38 / 40 | 95.0 | 6 / 8 | 75.0 | 4 |
| `project_board/client/machine_index.py` | 70 / 74 | 94.6 | 18 / 18 | 100.0 | 4 |
| `project_board/client/workspace_clone.py` | 34 / 36 | 94.4 | 10 / 12 | 83.3 | 4 |
| `project_board/client/client_program.py` | 31 / 33 | 93.9 | 5 / 6 | 83.3 | 3 |
| `project_board/client/diagnose.py` | 32 / 33 | 97.0 | 12 / 14 | 85.7 | 3 |
| `project_board/client/endpoint_check.py` | 61 / 64 | 95.3 | 12 / 12 | 100.0 | 3 |
| `project_board/client/team_refresh.py` | 22 / 25 | 88.0 | 6 / 6 | 100.0 | 3 |
| `project_board/client/agent_session.py` | 45 / 46 | 97.8 | 15 / 16 | 93.8 | 2 |
| `project_board/client/card_refusal.py` | 46 / 47 | 97.9 | 17 / 18 | 94.4 | 2 |
| `project_board/client/console_messages.py` | 82 / 83 | 98.8 | 17 / 18 | 94.4 | 2 |
| `project_board/client/forget_card.py` | 77 / 79 | 97.5 | 28 / 28 | 100.0 | 2 |
| `project_board/client/mail_budget.py` | 29 / 30 | 96.7 | 3 / 4 | 75.0 | 2 |
| `project_board/client/team_commands.py` | 142 / 143 | 99.3 | 63 / 64 | 98.4 | 2 |
| `project_board/client/wake_recovery.py` | 38 / 39 | 97.4 | 11 / 12 | 91.7 | 2 |
| `project_board/client/wake_trace.py` | 165 / 167 | 98.8 | 62 / 62 | 100.0 | 2 |
| `project_board/contract/assignment_reopen.py` | 20 / 21 | 95.2 | 7 / 8 | 87.5 | 2 |
| `project_board/contract/portable_refs.py` | 48 / 49 | 98.0 | 7 / 8 | 87.5 | 2 |
| `project_board/client/local_work_scanner.py` | 69 / 69 | 100.0 | 15 / 16 | 93.8 | 1 |
| `project_board/client/outbox_layout.py` | 6 / 7 | 85.7 | 0 / 0 | — | 1 |
| `project_board/__init__.py` | 2 / 2 | 100.0 | 0 / 0 | — | 0 |
| `project_board/client/__init__.py` | 4 / 4 | 100.0 | 0 / 0 | — | 0 |
| `project_board/client/assignment_notice.py` | 29 / 29 | 100.0 | 6 / 6 | 100.0 | 0 |
| `project_board/client/credential_refusal.py` | 24 / 24 | 100.0 | 10 / 10 | 100.0 | 0 |
| `project_board/client/journal_layout.py` | 30 / 30 | 100.0 | 6 / 6 | 100.0 | 0 |
| `project_board/client/knowledge_install.py` | 53 / 53 | 100.0 | 12 / 12 | 100.0 | 0 |
| `project_board/client/release_smoke.py` | 14 / 14 | 100.0 | 4 / 4 | 100.0 | 0 |
| `project_board/client/url_redaction.py` | 12 / 12 | 100.0 | 0 / 0 | — | 0 |
| `project_board/contract/__init__.py` | 0 / 0 | — | 0 / 0 | — | 0 |
| `project_board/contract/agent_terminal.py` | 22 / 22 | 100.0 | 0 / 0 | — | 0 |
| `project_board/contract/heartbeat_team.py` | 16 / 16 | 100.0 | 2 / 2 | 100.0 | 0 |
| `project_board/contract/operation_identity.py` | 11 / 11 | 100.0 | 0 / 0 | — | 0 |
| `project_board/contract/projection_policy.py` | 4 / 4 | 100.0 | 0 / 0 | — | 0 |

## Baseline measured on 5 December 2026

The run measured commit `82c56457a7a8275edf26d9969896679931e6c03e`,
tree `054f2ee0b403eb5bafd78597f4a37d655a6c8f5b`. Coverage.py collected
line and branch data across four pytest workers and Python subprocesses.
The test outcome was 3,860 passed, 5 failed, and 9 skipped. These numbers
describe that revision and test outcome.

| Area | Statements | Missed | Line coverage | Branch directions | Missed | Branch coverage |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Client | 41,814 | 8,432 | 79.8% | 14,542 | 4,441 | 69.5% |
| Shared contract | 2,583 | 946 | 63.4% | 1,050 | 533 | 49.2% |
| Package root | 2 | 0 | 100% | 0 | 0 | — |
| Total | 44,399 | 9,378 | 78.9% | 15,592 | 4,974 | 68.1% |

The largest gaps, ordered by missed statements plus missed branch
directions, were in `client/store.py` (2,236), `client/cli.py` (1,695),
and `client/relay.py` (1,278). Those modules accounted for 36% of the
combined gap.

The [coverage runner](../packages/project-board/scripts/measure-coverage.sh)
produces per-module line and branch counts and records the measured
revision and test outcome. Use the same revision and counts when comparing
results between runs.
