/**
 * W1150 part 2: what a card shows on its face, in plain words (UX lead's spec on W1150, 5 Dec 2026).
 *
 * - A card's title is its name, never a reference: a project's access card reads "<project> — project access"
 *   (the name the board passed; "Project access" when it passed none), and an agent's card "<alias> · <runtime>".
 * - One kind word, the board's own names: "Project access", "Agent", "App", "Script".
 * - What left the face (the project reference, the runtime session, the card's reach) goes into its Details.
 */
import type { DelegatedAccessRecord } from '../../api/types';
import { credentialReach, recordKind } from './grantFilter.ts';
import { isProjectRef, projectNameFor } from './projectNames.ts';
import { vendorLabel } from './runtimeWords.ts';

export interface CardDetailFact {
  label: string;
  value: string;
}

function metadataText(record: DelegatedAccessRecord, key: string): string {
  const value = (record.client_metadata || {})[key];
  return typeof value === 'string' ? value.trim() : '';
}

/** A project's access card: a credentialless Control card labelled with the project's reference. */
function projectAccessRef(record: DelegatedAccessRecord): string {
  return record.source === 'control' && isProjectRef(record.label) ? String(record.label) : '';
}

function runtimeSession(record: DelegatedAccessRecord): { provider: string; alias: string; session: string } | null {
  const provider = metadataText(record, 'kdcube_agent_provider');
  const alias = metadataText(record, 'kdcube_worker_alias');
  if (!provider || !alias) return null;
  return { provider, alias, session: metadataText(record, 'kdcube_agent_session_id') };
}

/** The card's face title when one of the plain-word rules applies, or '' (the panel's own title rules then hold). */
export function cardFaceTitle(record: DelegatedAccessRecord): string {
  const projectRef = projectAccessRef(record);
  if (projectRef) {
    const name = projectNameFor(projectRef);
    return name ? `${name} — project access` : 'Project access';
  }
  const runtime = runtimeSession(record);
  if (runtime) return `${runtime.alias} · ${vendorLabel(runtime.provider)}`;
  return '';
}

/** The one kind word on the face. */
export function cardKindWord(record: DelegatedAccessRecord): string {
  if (record.source === 'control') return 'Project access';
  const kind = recordKind(record);
  if (kind === 'agent' || kind === 'client') return 'Agent';
  if (kind === 'oauth') return 'App';
  return 'Script';
}

/** What the face no longer shows, for the card's Details. */
export function cardDetailFacts(record: DelegatedAccessRecord): CardDetailFact[] {
  const facts: CardDetailFact[] = [];
  const projectRef = projectAccessRef(record);
  if (projectRef) facts.push({ label: 'project', value: projectRef });
  const runtime = runtimeSession(record);
  if (runtime) {
    facts.push({ label: 'runtime session', value: [runtime.provider, runtime.alias, runtime.session].filter(Boolean).join(':') });
  }
  facts.push(record.source === 'control'
    ? { label: 'credential', value: 'credentialless' }
    : { label: 'reach', value: credentialReach(record) === 'multi_resource' ? 'multi-resource' : 'single-resource' });
  return facts;
}
