// SPDX-License-Identifier: MIT
// Copyright (c) 2026 Elena Viter

package caller

// A value the macOS security tool can't take on one line is stored as the
// chunked manifest both callers read. ../testdata/native_chunked.json is what
// the Python store writes for the same values with a fixed generation: the Go
// store must write the same items, and read the Python store's items back.

import (
	"context"
	"reflect"
	"strings"
	"testing"
)

// lineBackend is the memory backend with the security tool's one-line rule:
// printable ASCII only, and the add-generic-password line within 4096 bytes.
// It refuses what the tool would refuse, so a write that ignored the rule fails.
type lineBackend struct {
	*MemoryBackend
	longest int
}

func newLineBackend() *lineBackend { return &lineBackend{MemoryBackend: NewMemoryBackend()} }

func (b *lineBackend) lineBytes(service, account, value string) int {
	quote := func(text string) string {
		return "'" + strings.NewReplacer(`\`, `\\`, `'`, `\'`).Replace(text) + "'"
	}
	return len("add-generic-password -U -s " + quote(service) + " -a " + quote(account) + " -w " + quote(value) + "\n")
}

func (b *lineBackend) fitsOneLine(service, account, value string) bool {
	for _, r := range value {
		if r < 0x20 || r > 0x7e {
			return false
		}
	}
	return b.lineBytes(service, account, value) <= 4096
}

func (b *lineBackend) Set(ctx context.Context, service, account, value string) error {
	if !b.fitsOneLine(service, account, value) {
		return nativeFailure("refused", "the security tool would refuse this line")
	}
	b.longest = max(b.longest, b.lineBytes(service, account, value))
	return b.MemoryBackend.Set(ctx, service, account, value)
}

type chunkedFixture struct {
	Service    string `json:"service"`
	Account    string `json:"account"`
	Generation string `json:"generation"`
	Cases      []struct {
		Name    string `json:"name"`
		Value   string `json:"value"`
		Items   int    `json:"items"`
		Records []struct {
			Service string `json:"service"`
			Account string `json:"account"`
			Value   string `json:"value"`
		} `json:"records"`
	} `json:"cases"`
}

func fixedGeneration(t *testing.T, generation string) {
	t.Helper()
	original := newGeneration
	newGeneration = func() (string, error) { return generation, nil }
	t.Cleanup(func() { newGeneration = original })
}

func lineStore(t *testing.T, service string, backend *lineBackend) *nativeValueStore {
	t.Helper()
	store, err := newNativeValueStore(service, backend, "darwin")
	if err != nil {
		t.Fatal(err)
	}
	return store
}

func TestTheGoStoreWritesTheItemsThePythonStoreWrites(t *testing.T) {
	var fixture chunkedFixture
	loadFixture(t, "native_chunked.json", &fixture)
	fixedGeneration(t, fixture.Generation)
	for _, c := range fixture.Cases {
		backend := newLineBackend()
		if err := lineStore(t, fixture.Service, backend).Replace(context.Background(), fixture.Account, c.Value); err != nil {
			t.Fatalf("%s: %v", c.Name, err)
		}
		want := map[[2]string]string{}
		for _, record := range c.Records {
			want[[2]string{record.Service, record.Account}] = record.Value
		}
		if got := backend.Entries(); !reflect.DeepEqual(got, want) {
			t.Errorf("%s: the Go store wrote %d items unlike the Python store's %d", c.Name, len(got), len(want))
		}
		if len(want) != c.Items {
			t.Errorf("%s: the fixture says %d items but holds %d", c.Name, c.Items, len(want))
		}
	}
}

func TestTheGoStoreReadsWhatThePythonStoreWrote(t *testing.T) {
	var fixture chunkedFixture
	loadFixture(t, "native_chunked.json", &fixture)
	for _, c := range fixture.Cases {
		backend := newLineBackend()
		for _, record := range c.Records {
			_ = backend.MemoryBackend.Set(context.Background(), record.Service, record.Account, record.Value)
		}
		value, ok, err := lineStore(t, fixture.Service, backend).Get(context.Background(), fixture.Account)
		if err != nil || !ok || value != c.Value {
			t.Errorf("%s: read back ok=%v err=%v, %d bytes, want %d", c.Name, ok, err, len(value), len(c.Value))
		}
	}
}

func tokenSet(size int) string {
	head, tail := `{"access_token":"`, `","token_type":"Bearer"}`
	return head + strings.Repeat("a", size-len(head)-len(tail)) + tail
}

func TestALongValueGoesAsChunksAndEveryLineFits(t *testing.T) {
	backend := newLineBackend()
	store := lineStore(t, "svc", backend)
	value := tokenSet(5379) // an OAuth profile's size on a Mac, December 2026
	if err := store.Replace(context.Background(), "acct", value); err != nil {
		t.Fatal(err)
	}
	if len(backend.Entries()) != 4 || backend.longest > 4096 {
		t.Errorf("%d items, longest line %d bytes; want 4 items within 4096", len(backend.Entries()), backend.longest)
	}
	got, ok, err := store.Get(context.Background(), "acct")
	if err != nil || !ok || got != value {
		t.Errorf("read back ok=%v err=%v", ok, err)
	}
}

func TestReplacingLeavesNoItemOfTheValueBefore(t *testing.T) {
	for _, sizes := range [][2]int{{5379, 9000}, {5379, 300}, {300, 5379}} {
		backend := newLineBackend()
		store := lineStore(t, "svc", backend)
		for _, size := range sizes {
			if err := store.Replace(context.Background(), "acct", tokenSet(size)); err != nil {
				t.Fatal(err)
			}
		}
		want := 1
		if sizes[1] > 4000 {
			want = (sizes[1]+securityToolChunkBytes-1)/securityToolChunkBytes + 1
		}
		if len(backend.Entries()) != want {
			t.Errorf("%v: %d items left, want %d", sizes, len(backend.Entries()), want)
		}
		got, _, _ := store.Get(context.Background(), "acct")
		if got != tokenSet(sizes[1]) {
			t.Errorf("%v: read back a different value", sizes)
		}
	}
}

func TestRemovingAChunkedValueRemovesItsChunks(t *testing.T) {
	backend := newLineBackend()
	store := lineStore(t, "svc", backend)
	if err := store.Replace(context.Background(), "acct", tokenSet(5379)); err != nil {
		t.Fatal(err)
	}
	if removed, err := store.Remove(context.Background(), "acct"); err != nil || !removed {
		t.Fatalf("remove: %v %v", removed, err)
	}
	if len(backend.Entries()) != 0 {
		t.Errorf("%d items left after the remove", len(backend.Entries()))
	}
	if removed, err := store.Remove(context.Background(), "acct"); err != nil || removed {
		t.Errorf("a second remove reported %v %v", removed, err)
	}
}

func TestAMissingChunkReadsAsIncomplete(t *testing.T) {
	backend := newLineBackend()
	store := lineStore(t, "svc", backend)
	if err := store.Replace(context.Background(), "acct", tokenSet(5379)); err != nil {
		t.Fatal(err)
	}
	for key := range backend.Entries() {
		if key[1] != "acct" {
			_, _ = backend.Delete(context.Background(), key[0], key[1])
			break
		}
	}
	_, _, err := store.Get(context.Background(), "acct")
	if err == nil || !strings.Contains(err.Error(), "incomplete") {
		t.Errorf("a missing chunk read as %v", err)
	}
}

func TestAStoreWithoutALineLimitStillWritesRaw(t *testing.T) {
	backend := NewMemoryBackend()
	store, err := newNativeValueStore("svc", backend, "linux")
	if err != nil {
		t.Fatal(err)
	}
	if err := store.Replace(context.Background(), "acct", tokenSet(9000)); err != nil {
		t.Fatal(err)
	}
	if entries := backend.Entries(); len(entries) != 1 || entries[[2]string{"svc", "acct"}] != tokenSet(9000) {
		t.Errorf("a store without a line limit wrote %d items", len(entries))
	}
}

// failingBackend refuses one write and one delete, by account prefix, so a candidate's cleanup meets a failure.
type failingBackend struct {
	*lineBackend
	failSet, failDelete string
}

func (b *failingBackend) Set(ctx context.Context, service, account, value string) error {
	if b.failSet != "" && strings.HasPrefix(account, b.failSet) {
		return nativeFailure("refused", "a write the test refuses")
	}
	return b.lineBackend.Set(ctx, service, account, value)
}

func (b *failingBackend) Delete(ctx context.Context, service, account string) (bool, error) {
	if b.failDelete != "" && strings.HasSuffix(account, b.failDelete) {
		return false, nativeFailure("refused", "a delete the test refuses")
	}
	return b.lineBackend.Delete(ctx, service, account)
}

func TestACandidatesCleanupTriesEveryChunkAfterOneFails(t *testing.T) {
	fixedGeneration(t, strings.Repeat("a", 32))
	backend := &failingBackend{lineBackend: newLineBackend(), failSet: "acct", failDelete: ".0000"}
	store, err := newNativeValueStore("svc", backend, "darwin")
	if err != nil {
		t.Fatal(err)
	}
	// The three chunks land, the manifest under "acct" is refused, chunk 0 can't be removed.
	err = store.Replace(context.Background(), "acct", tokenSet(5379))
	if err == nil || !strings.Contains(err.Error(), "could not be fully removed") {
		t.Fatalf("a failed cleanup reported %v", err)
	}
	if left := len(backend.Entries()); left != 1 {
		t.Errorf("%d chunks left; want only the one whose delete failed", left)
	}
}
