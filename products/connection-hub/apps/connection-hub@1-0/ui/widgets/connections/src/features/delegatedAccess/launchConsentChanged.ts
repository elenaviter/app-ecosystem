import { CONNECTION_HUB_CHANNEL } from './myCardGithub';

// Said once after a person saves or revokes their launch consent, so the page that opened this form goes on by itself:
// the form may stand beside it in the same window, where no tab or focus change tells it anything.
export const LAUNCH_CONSENT_CHANGED = 'connection_hub.launch_consent.changed';

export function launchConsentChanged(projectRef: string, state: 'granted' | 'revoked'): Record<string, string> {
  return { type: LAUNCH_CONSENT_CHANGED, project_ref: projectRef, state };
}

/** Only that it changed, for which project: never what was allowed. */
export function announceLaunchConsent(projectRef: string, state: 'granted' | 'revoked'): void {
  try {
    const channel = new BroadcastChannel(CONNECTION_HUB_CHANNEL);
    channel.postMessage(launchConsentChanged(projectRef, state));
    channel.close();
  } catch {
    // No BroadcastChannel in this browser: the opening page reads again when the person comes back to it.
  }
}
