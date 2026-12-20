// SPDX-License-Identifier: MIT
// Copyright (c) 2026 Elena Viter

package caller

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"strings"
)

// A value too long for one native-store item is written as chunks, then read
// back, then named by the ref's manifest (replaceChunked). A process that ends
// in between leaves the chunks it wrote, which no manifest names and nothing
// reads. UnfinishedWrites finds them by name, and RemoveUnfinishedWrite
// removes one profile's, with no person and no command.

// UnfinishedWrites is what one listing of the OAuth profile store found: the
// credential refs whose chunks carry more than one generation, each with its
// chunks. It holds names only.
type UnfinishedWrites struct {
	service string
	chunks  map[string][]string
}

// Has is true when credentialRef has chunks of more than one generation.
func (u *UnfinishedWrites) Has(credentialRef string) bool {
	return u != nil && len(u.chunks[credentialRef]) > 0
}

// Len counts the credential refs found.
func (u *UnfinishedWrites) Len() int {
	if u == nil {
		return 0
	}
	return len(u.chunks)
}

// UnfinishedWrites lists the OAuth profile store once, by names only, and
// reads no value. A listing also shows a write that is under way now: which
// chunks may go is decided by RemoveUnfinishedWrite, never here.
func (s *OAuthProfileSessions) UnfinishedWrites(ctx context.Context) (*UnfinishedWrites, error) {
	if s.credentials.failed != nil {
		return nil, s.credentials.failed
	}
	values := s.credentials.values
	accounts, err := ListNativeAccounts(ctx, values.backend, values.service)
	if err != nil {
		return nil, mapOAuthStoreError(err, s.credentials.prefix)
	}
	byOwner := map[string][]string{}
	for _, account := range accounts {
		if owner, ok := chunkOwner(account); ok {
			byOwner[owner] = append(byOwner[owner], account)
		}
	}
	found := &UnfinishedWrites{service: values.service, chunks: map[string][]string{}}
	for _, ref := range classifyAccounts(values.service, false, accounts).MultiGenerationRefs {
		digest := sha256.Sum256([]byte(ref))
		found.chunks[ref] = byOwner[hex.EncodeToString(digest[:])]
	}
	return found, nil
}

// RemoveUnfinishedWrite removes, from the chunks found listed for this
// profile's credential, those its current value does not use, and returns how
// many it removed. It removes nothing unless the current value is complete and
// is a readable sign-in.
//
// It holds the credential's lock, which every process that writes or removes
// an OAuth credential holds for the whole write. So no write is under way, and
// a chunk listed before the lock is either part of the value read now or a
// leftover: a write that finished in between is the value read now, and one
// that starts later writes a new generation, which found does not name.
func (s *OAuthProfileSessions) RemoveUnfinishedWrite(ctx context.Context, profileName string, found *UnfinishedWrites) (int, error) {
	removed := 0
	err := s.custodySection(ctx, profileName, func(current CallerProfile) error {
		values := s.credentials.values
		if !found.Has(current.CredentialRef) || found.service != values.service {
			return nil
		}
		live, readable, err := s.liveGeneration(ctx, current.CredentialRef)
		if err != nil || !readable {
			return err
		}
		for _, chunk := range found.chunks[current.CredentialRef] {
			if strings.Split(chunk, ".")[2] == live {
				continue
			}
			ok, err := values.delete(ctx, chunk)
			if err != nil {
				return mapOAuthStoreError(err, s.credentials.prefix)
			}
			if ok {
				removed++
			}
		}
		return nil
	})
	return removed, err
}

// liveGeneration is the generation the ref's current value is stored under,
// "" when it is one whole item. readable is false when there is no value. A
// value that is incomplete, or is no sign-in, is an error.
func (s *OAuthProfileSessions) liveGeneration(ctx context.Context, credentialRef string) (generation string, readable bool, err error) {
	values := s.credentials.values
	raw, ok, err := values.get(ctx, credentialRef)
	if err != nil || !ok {
		return "", false, mapOAuthStoreError(err, s.credentials.prefix)
	}
	manifest, err := parseManifest(raw)
	if err != nil {
		return "", false, mapOAuthStoreError(err, s.credentials.prefix)
	}
	if manifest != nil {
		generation = manifest.Generation
		if raw, err = values.readGeneration(ctx, credentialRef, manifest); err != nil {
			return "", false, mapOAuthStoreError(err, s.credentials.prefix)
		}
	}
	if _, err := OAuthTokenSetFromSecretJSON(raw); err != nil {
		return "", false, authorizationError(s.credentials.prefix+"_credential_invalid", "The stored OAuth credential is invalid.")
	}
	return generation, true, nil
}
