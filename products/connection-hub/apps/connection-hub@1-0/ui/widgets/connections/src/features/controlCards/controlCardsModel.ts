// The Control cards tab's pure model: the list's rows, the migration's readable preview, and when
// an apply may be sent. No React and no network here, so node --test reads it directly.

export interface ControlCardRow {
  control_id: string;
  label?: string;
  issuer_kind?: string;
  issuer_ref?: string;
  holder?: 'application' | 'you' | 'user';
  revision?: number;
  bound_agent_cards?: number;
  unused?: boolean;
  owner?: string;
}

export interface ControlCardsListResult {
  ok?: boolean;
  error?: string;
  platform_admin?: boolean;
  native?: { shared: ControlCardRow[]; copies: ControlCardRow[] } | null;
  managed?: ControlCardRow[];
}

export interface FieldChange {
  gains?: string[];
  loses?: string[];
  changed?: string[];
}

export interface MigrationCopyRow {
  agent: string;
  owner: string;
  control_id: string;
  administrator_edited?: boolean;
  differs_from_shared?: string[];
  changes?: Record<string, FieldChange>;
  bound_agent_cards?: number;
  expired_agent_cards?: number;
  own_connectors_lost?: string[];
  shared_publication?: string;
  rebind_failed?: { access_id: string; owner: string; error: string }[];
  revoke_failed?: string;
}

export interface MigrationReport {
  ok?: boolean;
  error?: string;
  status?: number;
  applied?: boolean;
  shared_controls?: number;
  per_user_copies?: number;
  shared_to_publish?: string[];
  administrator_edited_copies?: number;
  copies?: MigrationCopyRow[];
  counts?: Record<string, number>;
  report_digest?: string;
  reviewed_digest?: string;
  expected_digest?: string;
}

const FIELD_LABELS: Record<string, string> = {
  resource_grants: 'Resources',
  resource_operations: 'Operations',
  named_service_operations: 'Named-service actions',
  properties: 'Properties',
};

export interface PreviewLine {
  field: string;
  gains: string[];
  loses: string[];
  changed: string[];
}

export interface PreviewRow {
  key: string;
  agent: string;
  owner: string;
  controlId: string;
  boundAgentCards: number;
  expiredAgentCards: number;
  administratorEdited: boolean;
  lines: PreviewLine[];
  connectorsLost: string[];
  /** Why this copy stays, when the apply would skip it. */
  skipped: string;
  /** After an apply: each write that was not made, and why. */
  problems: string[];
}

const WRITE_PROBLEMS: Record<string, string> = {
  card_changed_since_review: 'changed after the dry run; left as it is',
  source_copy_changed_since_review: 'its copy changed after the dry run; left on the copy',
  shared_control_changed_since_review: 'the shared Control changed after the dry run; left on the copy',
  copy_changed_since_review: 'The copy changed after the dry run, so it was not revoked',
  copy_bound_since_review: 'An Agent Card was bound to the copy after the dry run, so it was not revoked',
};

const SKIP_REASONS: Record<string, string> = {
  shared_control_not_published: "the agent's shared Control is not published yet; the apply asks its application first",
};

export function previewRows(report: MigrationReport | null | undefined): PreviewRow[] {
  return (report?.copies ?? []).map((row) => {
    const lines: PreviewLine[] = Object.entries(row.changes ?? {}).map(([field, change]) => ({
      field: FIELD_LABELS[field] ?? field,
      gains: change.gains ?? [],
      loses: change.loses ?? [],
      changed: change.changed ?? [],
    }));
    const reason = (row.differs_from_shared ?? []).find((value) => value in SKIP_REASONS);
    return {
      key: `${row.agent}|${row.owner}|${row.control_id}`,
      agent: row.agent,
      owner: row.owner,
      controlId: row.control_id,
      boundAgentCards: row.bound_agent_cards ?? 0,
      expiredAgentCards: row.expired_agent_cards ?? 0,
      administratorEdited: row.administrator_edited === true,
      lines,
      connectorsLost: row.own_connectors_lost ?? [],
      skipped: reason ? SKIP_REASONS[reason] : '',
      problems: [
        ...(row.rebind_failed ?? []).map((failed) =>
          `Agent Card ${failed.access_id}: ${WRITE_PROBLEMS[failed.error] ?? `not moved (${failed.error})`}`),
        ...(row.revoke_failed ? [WRITE_PROBLEMS[row.revoke_failed] ?? `The copy was not revoked (${row.revoke_failed})`] : []),
      ],
    };
  });
}

/** An apply is sent only for the dry run on screen, and only when that dry run found something to move. */
export function applyDigest(report: MigrationReport | null | undefined): string {
  if (!report || report.ok !== true || report.applied !== false) return '';
  if (!report.per_user_copies) return '';
  return report.report_digest ?? '';
}

export function refusalMessage(report: MigrationReport | null | undefined): string {
  if (!report || report.ok !== false) return '';
  switch (report.error) {
    case 'migration_state_changed':
      return 'Nothing was applied: the Control Cards changed after this dry run. Run the dry run again and review the new preview.';
    case 'migration_digest_required':
      return 'Nothing was applied: an apply needs a reviewed dry run. Run the dry run first.';
    case 'platform_admin_required':
      return 'Only a platform administrator can run the migration.';
    case 'card_writer_process_required':
      return 'Nothing was applied: this request did not reach the process that writes Cards. Try again.';
    case 'card_store_unavailable':
      return 'The Card store is not available right now. Try again later.';
    default:
      return `The migration was refused: ${report.error || 'unknown error'}.`;
  }
}

export function appliedSummary(report: MigrationReport | null | undefined): string {
  if (!report || report.ok !== true || report.applied !== true) return '';
  const counts = report.counts ?? {};
  const rebound = counts.agent_cards_rebound ?? 0;
  const revoked = counts.copies_revoked ?? 0;
  const kept = Object.entries(counts)
    .filter(([key]) => key.startsWith('copies_kept') || key.startsWith('skipped_') || key.startsWith('revoke_skipped_'))
    .reduce((sum, [, value]) => sum + value, 0);
  const parts = [`${rebound} Agent Card${rebound === 1 ? '' : 's'} moved to the shared Control`,
    `${revoked} cop${revoked === 1 ? 'y' : 'ies'} revoked`];
  if (kept) parts.push(`${kept} cop${kept === 1 ? 'y' : 'ies'} kept (see the rows)`);
  return `Applied: ${parts.join(', ')}.`;
}
