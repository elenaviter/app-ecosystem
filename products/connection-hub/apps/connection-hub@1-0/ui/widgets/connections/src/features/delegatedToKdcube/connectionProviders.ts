import type { DelegatedToKdcubeAccount, DelegatedToKdcubeProvider } from '../../api/types';

export function connectionProviders(
  providers: Record<string, DelegatedToKdcubeProvider>,
  accounts: DelegatedToKdcubeAccount[],
) {
  const listed = Object.values(providers);
  const connectable = listed.filter((provider) => provider.enabled !== false && !provider.dedicated_connection);
  const withAccounts = new Set(accounts.map((account) => account.provider_id));
  const visible = listed.filter((provider) => provider.dedicated_connection
    ? withAccounts.has(provider.provider_id) : provider.enabled !== false);
  return { connectable, visible };
}
