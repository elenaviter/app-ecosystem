// SPDX-License-Identifier: MIT
// Copyright (c) 2026 Elena Viter

package caller

import (
	"bufio"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"sort"
	"strconv"
	"strings"
)

// NativeLister is a NativeBackend that can name the accounts it holds under a
// service. It reads names only, never a value, so a caller can count what a
// store keeps and find what nothing reads any more. It is separate from
// NativeBackend so a backend written elsewhere keeps compiling.
type NativeLister interface {
	// List returns the accounts stored under service, sorted, each once.
	List(ctx context.Context, service string) ([]string, error)
}

// ListNativeAccounts is backend's List, or native_list_unsupported when the
// backend can't list.
func ListNativeAccounts(ctx context.Context, backend NativeBackend, service string) ([]string, error) {
	lister, ok := backend.(NativeLister)
	if !ok {
		return nil, &nativeSecretError{code: "native_list_unsupported",
			message: "This credential store can't list what it holds."}
	}
	return lister.List(ctx, service)
}

// List is MemoryBackend's NativeLister.
func (m *MemoryBackend) List(_ context.Context, service string) ([]string, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	var accounts []string
	for key := range m.values {
		if key[0] == service {
			accounts = append(accounts, key[1])
		}
	}
	return sortedOnce(accounts), nil
}

// StoredAccounts is what one service name of a credential store holds, read
// by names only.
type StoredAccounts struct {
	// Service is the name in the native store, the state root's selection
	// applied (a macos-security-tool root adds SecurityToolServiceSuffix).
	Service string
	// Legacy is true for the name a caller used before a transition
	// (WithLegacyCredentialServiceNames).
	Legacy bool
	// Refs are the accounts that hold a value: credential refs.
	Refs []string
	// Chunks counts the chunk accounts of a listed ref's chunked value.
	Chunks int
	// OrphanChunks are chunk accounts whose ref is not listed: what an
	// interrupted chunked write or removal left.
	OrphanChunks []string
	// MultiGenerationRefs are the listed refs whose chunks carry more than one
	// generation: all but one of them, at least, are what a failed or
	// interrupted write left. Which one is live is in the ref's manifest, a
	// value, which this listing does not read; so they are only counted.
	MultiGenerationRefs []string
}

// StoredAccounts lists the static-bearer store by names only: its service
// name, then the old one during a transition. It reads no value.
func (s *CredentialStore) StoredAccounts(ctx context.Context) ([]StoredAccounts, error) {
	if s.failed != nil {
		return nil, s.failed
	}
	return s.values.storedAccounts(ctx)
}

// StoredAccounts lists the OAuth profile store as CredentialStore's does.
func (s *OAuthCredentialStore) StoredAccounts(ctx context.Context) ([]StoredAccounts, error) {
	if s.failed != nil {
		return nil, s.failed
	}
	return s.values.storedAccounts(ctx)
}

func (s *nativeValueStore) storedAccounts(ctx context.Context) ([]StoredAccounts, error) {
	stores := []*nativeValueStore{s}
	if s.legacy != nil {
		stores = append(stores, s.legacy)
	}
	out := make([]StoredAccounts, 0, len(stores))
	for index, store := range stores {
		accounts, err := ListNativeAccounts(ctx, store.backend, store.service)
		if err != nil {
			return nil, err
		}
		out = append(out, classifyAccounts(store.service, index > 0, accounts))
	}
	return out, nil
}

// classifyAccounts splits a service's accounts into refs and chunks
// (chunkKey: native-v1.<sha256 of the ref>.<generation>.<index>), each chunk
// owned by the listed ref whose digest it names.
func classifyAccounts(service string, legacy bool, accounts []string) StoredAccounts {
	out := StoredAccounts{Service: service, Legacy: legacy}
	owners := map[string]bool{}
	var chunks []string
	for _, account := range accounts {
		if _, ok := chunkOwner(account); ok {
			chunks = append(chunks, account)
			continue
		}
		out.Refs = append(out.Refs, account)
		digest := sha256.Sum256([]byte(account))
		owners[hex.EncodeToString(digest[:])] = true
	}
	generations := map[string]map[string]bool{}
	for _, chunk := range chunks {
		if owner, _ := chunkOwner(chunk); owners[owner] {
			out.Chunks++
			if generations[owner] == nil {
				generations[owner] = map[string]bool{}
			}
			generations[owner][strings.Split(chunk, ".")[2]] = true
		} else {
			out.OrphanChunks = append(out.OrphanChunks, chunk)
		}
	}
	for _, ref := range out.Refs {
		digest := sha256.Sum256([]byte(ref))
		if len(generations[hex.EncodeToString(digest[:])]) > 1 {
			out.MultiGenerationRefs = append(out.MultiGenerationRefs, ref)
		}
	}
	return out
}

// chunkOwner is the ref digest a chunk account names, when account has
// chunkKey's exact shape.
func chunkOwner(account string) (string, bool) {
	parts := strings.Split(account, ".")
	if len(parts) != 4 || parts[0] != "native-v1" || len(parts[1]) != 64 || len(parts[2]) != 32 || len(parts[3]) != 4 {
		return "", false
	}
	for _, part := range parts[1:] {
		if _, err := hex.DecodeString(part); err != nil {
			return "", false
		}
	}
	return parts[1], true
}

func sortedOnce(accounts []string) []string {
	sort.Strings(accounts)
	out := accounts[:0]
	for i, account := range accounts {
		if i == 0 || account != accounts[i-1] {
			out = append(out, account)
		}
	}
	return out
}

// keychainAccounts reads "security dump-keychain" output (attributes only:
// never run with -d) and returns the accounts of the generic passwords whose
// service is service. Every other item's attributes are read and dropped
// here: no other service's names leave this function. A dump it can't read to
// its end is an error, never a short list.
func keychainAccounts(dump, service string) ([]string, error) {
	var accounts []string
	var class, svce, acct string
	var haveSvce, haveAcct bool
	flush := func() {
		if class == "genp" && haveSvce && haveAcct && svce == service {
			accounts = append(accounts, acct)
		}
		class, svce, acct, haveSvce, haveAcct = "", "", "", false, false
	}
	scanner := bufio.NewScanner(strings.NewReader(dump))
	scanner.Buffer(make([]byte, 64*1024), 4*1024*1024)
	for scanner.Scan() {
		line := scanner.Text()
		switch {
		case strings.HasPrefix(line, "keychain: "):
			flush()
		case strings.HasPrefix(line, "class: "):
			class = strings.Trim(strings.TrimPrefix(line, "class: "), `"`)
		default:
			trimmed := strings.TrimSpace(line)
			if value, ok := keychainAttribute(trimmed, `"svce"<blob>=`); ok {
				svce, haveSvce = value, true
			} else if value, ok := keychainAttribute(trimmed, `"acct"<blob>=`); ok {
				acct, haveAcct = value, true
			}
		}
	}
	if err := scanner.Err(); err != nil {
		return nil, err
	}
	flush()
	return sortedOnce(accounts), nil
}

// keychainAttribute decodes one blob attribute line: a quoted string with
// security's octal escapes, or 0x<hex> followed by its quoted rendering.
// <NULL> is not a value.
func keychainAttribute(line, prefix string) (string, bool) {
	if !strings.HasPrefix(line, prefix) {
		return "", false
	}
	raw := strings.TrimPrefix(line, prefix)
	switch {
	case strings.HasPrefix(raw, "0x"):
		digits := strings.TrimPrefix(raw, "0x")
		if end := strings.IndexByte(digits, ' '); end >= 0 {
			digits = digits[:end]
		}
		decoded, err := hex.DecodeString(digits)
		if err != nil {
			return "", false
		}
		return string(decoded), true
	case strings.HasPrefix(raw, `"`) && strings.HasSuffix(raw, `"`) && len(raw) >= 2:
		return unescapeOctal(raw[1 : len(raw)-1]), true
	}
	return "", false
}

// unescapeOctal turns security's \ooo and \\ escapes back into bytes.
func unescapeOctal(text string) string {
	if !strings.Contains(text, `\`) {
		return text
	}
	var out strings.Builder
	for i := 0; i < len(text); i++ {
		if text[i] != '\\' {
			out.WriteByte(text[i])
			continue
		}
		if i+3 < len(text) {
			if value, err := strconv.ParseUint(text[i+1:i+4], 8, 8); err == nil {
				out.WriteByte(byte(value))
				i += 3
				continue
			}
		}
		if i+1 < len(text) && text[i+1] == '\\' {
			i++
		}
		out.WriteByte('\\')
	}
	return out.String()
}

// NativeNamespace is one service name of the native store, for a program
// that keeps the store clean: it lists and removes by name and never returns
// a value. The name is used as given; a state root's selection is the
// caller's to apply (NativeStoreSelection.Service).
type NativeNamespace struct{ values *nativeValueStore }

// OpenNativeNamespace opens service on this platform's native store, or on
// the backend WithNativeBackend names.
func OpenNativeNamespace(service string, options ...ServicesOption) (*NativeNamespace, error) {
	config := servicesConfig{}
	for _, option := range options {
		option(&config)
	}
	backend := config.backend
	if backend == nil {
		selected, err := platformBackend()
		if err != nil {
			return nil, err
		}
		backend = selected
	}
	values, err := newNativeValueStore(service, backend, config.goos)
	if err != nil {
		return nil, err
	}
	return &NativeNamespace{values: values}, nil
}

// Service is the namespace's name in the native store.
func (n *NativeNamespace) Service() string { return n.values.service }

// StoredAccounts lists the namespace by names only.
func (n *NativeNamespace) StoredAccounts(ctx context.Context) (StoredAccounts, error) {
	if err := n.values.requireUnlocked(ctx); err != nil {
		return StoredAccounts{}, err
	}
	accounts, err := ListNativeAccounts(ctx, n.values.backend, n.values.service)
	if err != nil {
		return StoredAccounts{}, err
	}
	return classifyAccounts(n.values.service, false, accounts), nil
}

// Remove deletes ref's value by name only, never reading it: first every
// chunk the listing attributes to ref (any generation), then ref itself;
// false when nothing was there. A value is never read, so no store asks the
// person to allow a read of an item another program created.
func (n *NativeNamespace) Remove(ctx context.Context, ref string) (bool, error) {
	key, err := validateNativeKey(ref, "account")
	if err != nil {
		return false, err
	}
	if _, isChunk := chunkOwner(key); isChunk {
		return false, nativeFailure("native_secret_key_invalid", "A chunk is removed with RemoveOrphanChunk.")
	}
	if err := n.values.requireUnlocked(ctx); err != nil {
		return false, err
	}
	accounts, err := ListNativeAccounts(ctx, n.values.backend, n.values.service)
	if err != nil {
		return false, err
	}
	digest := sha256.Sum256([]byte(key))
	owner := hex.EncodeToString(digest[:])
	removed := false
	for _, account := range accounts {
		if chunkFor, isChunk := chunkOwner(account); isChunk && chunkFor == owner {
			ok, err := n.values.delete(ctx, account)
			if err != nil {
				return removed, cleanupFailure("The native credential-store value was only partially removed.", err)
			}
			removed = removed || ok
		}
	}
	ok, err := n.values.delete(ctx, key)
	if err != nil {
		return removed, cleanupFailure("The native credential-store value was only partially removed.", err)
	}
	return removed || ok, nil
}

// RemoveOrphanChunk deletes one chunk account, by its exact chunk name only;
// the caller has found that its ref is gone (StoredAccounts.OrphanChunks).
func (n *NativeNamespace) RemoveOrphanChunk(ctx context.Context, account string) (bool, error) {
	if _, isChunk := chunkOwner(account); !isChunk {
		return false, nativeFailure("native_secret_key_invalid", "Only a chunk account is removed this way.")
	}
	return n.values.delete(ctx, account)
}
