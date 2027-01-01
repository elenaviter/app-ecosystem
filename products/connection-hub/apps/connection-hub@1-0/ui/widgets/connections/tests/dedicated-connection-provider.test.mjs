import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';
import { connectionProviders } from '../src/features/delegatedToKdcube/connectionProviders.ts';

test('a provider with its own sign-in appears only for existing accounts and offers Disconnect', () => {
  const ordinary = { provider_id: 'google' };
  const dedicated = { provider_id: 'other', dedicated_connection: true };
  const providers = { ordinary, dedicated };

  assert.deepEqual(connectionProviders(providers, []), { connectable: [ordinary], visible: [ordinary] });
  assert.deepEqual(connectionProviders(providers, [{ account_id: 'existing', provider_id: 'other' }]),
    { connectable: [ordinary], visible: [ordinary, dedicated] });
  const disabled = { ...dedicated, enabled: false };
  assert.deepEqual(connectionProviders({ ordinary, dedicated: disabled }, [{ account_id: 'existing', provider_id: 'other' }]),
    { connectable: [ordinary], visible: [ordinary, disabled] });

  const page = readFileSync(new URL('../src/features/delegatedToKdcube/DelegatedToKdcubePanel.tsx', import.meta.url), 'utf8');
  assert.match(page, /requestedProvider\?\.dedicated_connection \? undefined/);
  assert.match(page, /actions=\{!provider\.dedicated_connection &&/);
  assert.match(page, /onDisconnect=\{\(\) => disconnect\(account\.account_id\)\}/);
});
