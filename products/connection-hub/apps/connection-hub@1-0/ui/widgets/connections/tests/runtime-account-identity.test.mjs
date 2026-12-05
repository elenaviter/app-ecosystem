import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';

const source = (relativePath) =>
  readFileSync(new URL(`../${relativePath}`, import.meta.url), 'utf8');

test('Card identity shows owner and host-reported provider account separately', () => {
  const identity = source('src/features/delegatedAccess/CardRuntimeIdentity.tsx');
  assert.match(identity, /function runtimeAccountIdentity/);
  assert.match(identity, /export function RuntimeIdentityFields/);
  assert.match(identity, /layout === 'facts'/);
  assert.match(identity, />Owner</);
  assert.match(identity, />Provider account</);
  assert.match(identity, /kdcube_agent_account/);
  assert.match(identity, /kdcube_agent_provider/);
  assert.match(identity, /Not reported/);
  assert.match(identity, /No provider account was reported by this machine/);
  // W1150 part 2: the raw identifiers and where they came from wait in Details.
  assert.match(identity, /<details className="card-id-details provider-account-details">/);
  assert.match(identity, /Reported by the machine\./);

  const panel = source('src/features/delegatedAccess/DelegatedAccessPanel.tsx');
  assert.match(
    panel,
    /<RuntimeIdentityFields\s+clientMetadata=\{draft\.client\.client_metadata\}\s+owner=\{draft\.grantor\.label \|\| draft\.grantor\.subject\}\s+ownerTitle=\{draft\.grantor\.subject\}\s+layout="facts"\s*\/>/,
  );
  assert.equal((panel.match(/<CardRuntimeIdentityFields item=\{item\}/g) || []).length, 2);
  // W304 finding 22: the owner reads as a person (You / Another person), the id labelled on hover.
  assert.equal((panel.match(/\{\.\.\.cardOwnerView\(item\.grantor_subject, platformUserId\)\}/g) || []).length, 2);
});
