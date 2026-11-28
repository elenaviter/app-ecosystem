// What an agent's application answered when Connection Hub asked it to publish
// the agent's descriptor before an administrator opened or saved its shared
// descriptor Control, and what the editor tells the administrator about it.

import type { DelegatedDescriptorPublication } from '../../api/types';

export const DESCRIPTOR_CONTROL_CHANGED = 'descriptor_control_changed';

export interface DescriptorPublicationNotice {
  tone: 'info' | 'warn';
  title: string;
  body: string;
}

function shown(publication: DelegatedDescriptorPublication): string {
  const revision = publication.published_revision;
  const at = publication.published_at ? new Date(publication.published_at) : null;
  const when = at && !Number.isNaN(at.getTime()) ? ` (saved ${at.toLocaleString()})` : '';
  return revision !== undefined && revision !== null
    ? `This is the published Control, revision ${revision}${when}.`
    : `This is the published Control${when}.`;
}

/** The notice for one read, or null when the Control shown is the descriptor's current one and unchanged. */
export function descriptorPublicationNotice(
  publication: DelegatedDescriptorPublication | null | undefined,
): DescriptorPublicationNotice | null {
  if (!publication || !publication.state) return null;
  const state = String(publication.state);
  if (publication.control_changed) {
    return {
      tone: 'info',
      title: "The agent's descriptor changed; review the new Control",
      body: `The application published its current descriptor as you opened this Control. ${shown(publication)}`,
    };
  }
  if (publication.current) return null;
  if (state === 'refused:agent_not_declared') {
    return {
      tone: 'warn',
      title: 'The application no longer declares this agent',
      body: `${shown(publication)} It is not updated from a descriptor any more.`,
    };
  }
  const reason = state === 'busy'
    ? 'the application is being deployed right now'
    : state === 'unavailable'
      ? 'the application is not ready'
      : state === 'not_bound'
        ? 'this platform cannot publish it on request'
        : state.startsWith('refused:')
          ? `the publication was refused (${state.slice('refused:'.length)})`
          : 'the publication did not answer';
  return {
    tone: 'warn',
    title: "The agent's current descriptor could not be checked",
    body: `${shown(publication)} It was not republished because ${reason}; it may be older than the descriptor.`,
  };
}
