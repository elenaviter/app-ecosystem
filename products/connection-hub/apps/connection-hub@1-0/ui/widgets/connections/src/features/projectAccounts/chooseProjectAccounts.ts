import { postOp } from '../../api/client';

/** Save the choice. Every failure throws, so nothing is approved with a choice that isn't kept. */
export async function chooseProjectAccounts(clientId: string, on: boolean): Promise<void> {
  const reply = await postOp<{ ok?: boolean; error?: string }>('project_account_switch_choose', { client_id: clientId, on });
  if (reply?.ok !== true) throw new Error(reply?.error || 'project_accounts_unavailable');
}
