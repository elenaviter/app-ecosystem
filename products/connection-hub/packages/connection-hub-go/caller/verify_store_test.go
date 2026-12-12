// SPDX-License-Identifier: MIT
// Copyright (c) 2026 Elena Viter

package caller

import (
	"context"
	"path/filepath"
	"testing"
)

// cancelOnGet is a memory backend whose Get cancels the caller's context and
// fails with it, the way a cancellation that lands during the read-back would.
type cancelOnGet struct {
	*MemoryBackend
	cancel  context.CancelFunc
	deletes []error
}

func (b *cancelOnGet) Get(ctx context.Context, service, account string) (string, bool, error) {
	b.cancel()
	return "", false, ctx.Err()
}

func (b *cancelOnGet) Delete(ctx context.Context, service, account string) (bool, error) {
	b.deletes = append(b.deletes, ctx.Err())
	return b.MemoryBackend.Delete(ctx, service, account)
}

func TestVerifyCredentialStoreRemovesItsValueWhenCancelledAfterPut(t *testing.T) {
	root := t.TempDir()
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	backend := &cancelOnGet{MemoryBackend: NewMemoryBackend(), cancel: cancel}
	services := BuildCallerServices(NewStatePaths(root), WithNativeBackend(backend),
		WithCredentialLockDir(filepath.Join(root, "locks")), withPlatform("linux"))

	if err := services.OAuthProfileSessions.VerifyCredentialStore(ctx); err == nil {
		t.Fatal("VerifyCredentialStore returned no error after its read-back was cancelled")
	}
	if ctx.Err() == nil {
		t.Fatal("the test backend did not cancel the caller's context")
	}
	if len(backend.deletes) != 1 {
		t.Fatalf("the disposable value was removed %d times, want once", len(backend.deletes))
	}
	if backend.deletes[0] != nil {
		t.Fatalf("the removal ran on a cancelled context: %v", backend.deletes[0])
	}
	if entries := backend.Entries(); len(entries) != 0 {
		t.Fatalf("the disposable value was left in the store: %d entries", len(entries))
	}
}
