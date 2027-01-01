// SPDX-License-Identifier: MIT
// Copyright (c) 2026 Elena Viter

package caller

import (
	"context"
	"crypto/rand"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"runtime"
	"strings"
	"sync"
)

// Lock states of a native store, as app_foundation.secrets.native.secret_service_lock_state.
const (
	LockUnlocked = "unlocked"
	LockLocked   = "locked"
	LockMissing  = "missing"
	LockUnknown  = "unknown"
)

// NativeBackend is one operating-system credential store, addressed by service
// and account exactly as Python's keyring addresses it, so a value either side
// writes the other reads.
type NativeBackend interface {
	// Get returns the value, or ok=false when there is none.
	Get(ctx context.Context, service, account string) (value string, ok bool, err error)
	Set(ctx context.Context, service, account, value string) error
	// Delete removes the value; ok=false when there was none.
	Delete(ctx context.Context, service, account string) (ok bool, err error)
	// LockState reads whether the store is usable without prompting; it never
	// unlocks or creates anything.
	LockState(ctx context.Context) string
	// Name is the backend's display name, for status output.
	Name() string
}

const (
	manifestPrefix         = "app-foundation.native-secret.v1:"
	manifestFormat         = "app_foundation.native_secret.v1"
	maxNativeSecretBytes   = 288 * 1024
	maxNativeSecretChunks  = 512
	nativeKeyMaxCharacters = 512
	// securityToolChunkBytes is the Python store's _SECURITY_TOOL_CHUNK_BYTES: 2048 bytes are 2732 base64
	// characters, which leave room on the security tool's 4096-byte line for the service, the key and quoting.
	securityToolChunkBytes = 2048
)

// oneLineBackend is a store that takes a value raw only when it fits one command line: the macOS security
// tool. A value it can't take raw (too long, or one it would read back changed) is written as the chunked
// manifest both callers read, as the Python store writes it for the same backend.
type oneLineBackend interface {
	fitsOneLine(service, account, value string) bool
}

// This marker is returned only when Secret Service refuses to create the item
// because the session in the write does not exist.
var errSecretServiceNoSession = errors.New("the Secret Service session does not exist")

// nativeSecretError is NativeSecretError: a stable, secret-safe custody failure.
type nativeSecretError struct {
	code, message string
	// causes are the failures under this one (a cleanup's own failure, and what made the cleanup necessary), kept
	// so a report can name them; the message stays secret-safe and never includes them.
	causes []error
}

func (e *nativeSecretError) Error() string { return e.message }

func (e *nativeSecretError) Unwrap() []error { return e.causes }

// storeExitError is a native tool's failure with its exit code (the macOS security tool), so a report can say
// why the store refused: not found, a locked Keychain and a refused access each have their own code.
type storeExitError struct {
	message string
	code    int
	// printed is a fixed label for what the tool printed when it failed (printedKind), never the text: the text
	// may echo the value. Empty when nothing was read.
	printed string
	// lineBytes is the length of the command line the tool was given, when it read one (security -i), else 0.
	lineBytes int
	// part says which item of a chunked write failed ("chunk 2 of 3", "manifest"), else empty.
	part string
}

func (e *storeExitError) Error() string { return fmt.Sprintf("%s (exit %d)", e.message, e.code) }

// errToolTimeout is a native tool call that ended at its time limit (macOS: securityTimeout).
var errToolTimeout = errors.New("the Keychain did not answer in time; it may be showing a dialog")

// printedKind is the fixed label of a native tool's printed failure: the phrases the macOS security tool prints
// for the failures a store meets, matched in the order below, else "other". The caller removes the value from
// the text first, so a value can't choose the label.
func printedKind(text string) string {
	lower := strings.ToLower(toolMessages(text))
	for _, kind := range printedKinds {
		for _, phrase := range kind.phrases {
			if strings.Contains(lower, phrase) {
				return kind.label
			}
		}
	}
	if strings.TrimSpace(text) == "" {
		return ""
	}
	return "other"
}

// toolMessages is the tool's own messages in text: on each line that starts with "security:" (after any
// "security> " prompts), the part after its last ": ". So an echoed piece of a value elsewhere on the line, or on a
// line of its own, can't choose the label. Text with no such line is returned as it is.
func toolMessages(text string) string {
	var messages []string
	for _, line := range strings.Split(text, "\n") {
		line = strings.TrimSpace(line)
		for strings.HasPrefix(line, "security> ") {
			line = strings.TrimSpace(strings.TrimPrefix(line, "security> "))
		}
		if !strings.HasPrefix(line, "security:") {
			continue
		}
		if cut := strings.LastIndex(line, ": "); cut >= 0 {
			line = line[cut+2:]
		}
		messages = append(messages, line)
	}
	if len(messages) == 0 {
		return text
	}
	return strings.Join(messages, "\n")
}

var printedKinds = []struct {
	label   string
	phrases []string
}{
	{"no_such_keychain", []string{"no such keychain", "keychain could not be found"}},
	{"duplicate_item", []string{"already exists"}},
	{"item_not_found", []string{"could not be found"}},
	{"interaction_not_allowed", []string{"interaction is not allowed", "interaction not allowed"}},
	{"auth_failed", []string{"authorization", "not authorized", "auth failed", "authentication"}},
	{"keychain_locked", []string{"locked"}},
	{"bad_command", []string{"unknown command", "parse error", "unmatched", "too many arguments", "usage:"}},
	{"write_permissions", []string{"write permissions", "read-only", "read only"}},
}

// markPart names the item of a chunked write that failed on its tool error, when the error is one.
func markPart(err error, part string) error {
	var exit *storeExitError
	if errors.As(err, &exit) && exit.part == "" {
		exit.part = part
	}
	return err
}

// withCause keeps the backend's own failure (its exit code) under a store failure.
func withCause(failure *nativeSecretError, cause error) *nativeSecretError {
	failure.causes = append(failure.causes, cause)
	return failure
}

// cleanupFailure is native_secret_cleanup_failed with the failures that led to it.
func cleanupFailure(message string, causes ...error) *nativeSecretError {
	failure := nativeFailure("native_secret_cleanup_failed", message)
	for _, cause := range causes {
		if cause != nil {
			failure.causes = append(failure.causes, cause)
		}
	}
	return failure
}

func nativeFailure(code, message string) *nativeSecretError {
	return &nativeSecretError{code: code, message: message}
}

// platformStoreName is the display name the Python store uses per platform.
func platformStoreName(goos string) string {
	switch goos {
	case "darwin":
		return "macOS Keychain"
	case "windows":
		return "Windows Credential Manager"
	case "linux":
		return "Linux Secret Service"
	}
	return "operating-system credential store"
}

// nativeValueStore is NativeSecretValueStore: bounded text values under one
// service. Values are stored raw, except that a value the macOS security tool
// can't take on one line is written as the chunked manifest; a manifest is read
// on every platform, so a Windows value the Python store wrote reads too.
type nativeValueStore struct {
	service  string
	backend  NativeBackend
	goos     string
	maxBytes int
	// legacy is the same values under the service name a caller used before
	// (WithLegacyCredentialServiceNames); nil outside a transition.
	legacy *nativeValueStore
	report func(LegacyCredentialEvent)
	// closing ends the transition (WithRetiredLegacyCredentialServiceNames): writes reach the new name only, and
	// each old item is removed once the new name holds its value.
	closing bool
}

func newNativeValueStore(service string, backend NativeBackend, goos string) (*nativeValueStore, error) {
	key, err := validateNativeKey(service, "service")
	if err != nil {
		return nil, err
	}
	if goos == "" {
		goos = runtime.GOOS
	}
	if backend == nil {
		return nil, nativeFailure("unavailable_native_secret_backend", platformStoreName(goos)+" is unavailable for this operating-system user.")
	}
	return &nativeValueStore{service: key, backend: backend, goos: goos, maxBytes: maxNativeSecretBytes}, nil
}

func (s *nativeValueStore) storeName() string { return platformStoreName(s.goos) }

func validateNativeKey(value, field string) (string, error) {
	candidate := pyStrip(value)
	bad := candidate == "" || runeLen(candidate) > nativeKeyMaxCharacters
	for _, r := range candidate {
		if r < 32 || r == 127 {
			bad = true
		}
	}
	if bad {
		return "", nativeFailure("native_secret_key_invalid", "The native credential-store "+field+" is invalid.")
	}
	return candidate, nil
}

func (s *nativeValueStore) requireUnlocked(ctx context.Context) error {
	if s.goos != "linux" {
		return nil
	}
	switch s.backend.LockState(ctx) {
	case LockLocked:
		return nativeFailure("native_secret_store_locked",
			s.storeName()+" is locked; unlock it (pb status prints the line) and retry.")
	case LockMissing:
		return nativeFailure("native_secret_store_missing",
			s.storeName()+" has no default store yet; create it by unlocking (pb status prints the line).")
	}
	return nil
}

func (s *nativeValueStore) set(ctx context.Context, account, value string) error {
	if err := s.requireUnlocked(ctx); err != nil {
		return err
	}
	if err := s.backend.Set(ctx, s.service, account, value); err != nil {
		return withCause(nativeFailure("native_secret_write_failed", "The value could not be stored in "+s.storeName()+"."), err)
	}
	return nil
}

func (s *nativeValueStore) get(ctx context.Context, account string) (string, bool, error) {
	if err := s.requireUnlocked(ctx); err != nil {
		return "", false, err
	}
	value, ok, err := s.backend.Get(ctx, s.service, account)
	if err != nil {
		return "", false, withCause(nativeFailure("native_secret_read_failed", "The value could not be read from "+s.storeName()+"."), err)
	}
	return value, ok, nil
}

func (s *nativeValueStore) delete(ctx context.Context, account string) (bool, error) {
	if err := s.requireUnlocked(ctx); err != nil {
		return false, err
	}
	ok, err := s.backend.Delete(ctx, s.service, account)
	if err != nil {
		return false, withCause(nativeFailure("native_secret_delete_failed", "The value could not be removed from "+s.storeName()+"."), err)
	}
	return ok, nil
}

// replaceOwn stores value under account, in this store's own service only.
func (s *nativeValueStore) replaceOwn(ctx context.Context, account, value string) error {
	key, err := validateNativeKey(account, "account")
	if err != nil {
		return err
	}
	if len(value) > s.maxBytes {
		return nativeFailure("native_secret_too_large", "The secret value exceeds the supported native-store size.")
	}
	if s.goos == "windows" {
		return nativeFailure("unsupported_native_secret_platform",
			"The Go caller does not write the Windows credential store yet.")
	}
	lines, ok := s.backend.(oneLineBackend)
	if !ok {
		return s.set(ctx, key, value)
	}
	if lines.fitsOneLine(s.service, key, value) {
		return s.replaceWhole(ctx, key, value)
	}
	return s.replaceChunked(ctx, key, value, securityToolChunkBytes)
}

// previousManifest reads what account holds now: its raw value and, when it is a manifest, that manifest.
func (s *nativeValueStore) previousManifest(ctx context.Context, account string) (string, bool, *secretManifest, error) {
	raw, ok, err := s.get(ctx, account)
	if err != nil || !ok {
		return "", false, nil, err
	}
	manifest, err := parseManifest(raw)
	if err != nil {
		return "", false, nil, err
	}
	return raw, true, manifest, nil
}

// replaceWhole writes the value raw; a chunked value it replaces is removed after, as the chunked write does.
func (s *nativeValueStore) replaceWhole(ctx context.Context, account, value string) error {
	_, _, previous, err := s.previousManifest(ctx, account)
	if err != nil {
		return err
	}
	if err := s.set(ctx, account, value); err != nil {
		return err
	}
	if previous != nil {
		if err := s.deleteGeneration(ctx, account, previous); err != nil {
			return cleanupFailure(
				"The new native credential-store value is active, but the previous generation could not be fully removed.", err)
		}
	}
	return nil
}

// replaceChunked is the Python store's _replace_chunked: the new generation's chunks first, then the manifest
// that names them, each read back; a failure rolls the manifest back and removes the candidate, and only after
// the new value is live are the previous generation's chunks removed. A reader sees the old value or the new
// one, never a mix.
func (s *nativeValueStore) replaceChunked(ctx context.Context, account, value string, chunkBytes int) error {
	previousRaw, hadPrevious, previous, err := s.previousManifest(ctx, account)
	if err != nil {
		return err
	}
	generation, err := newGeneration()
	if err != nil {
		return nativeFailure("native_secret_write_failed", "The value could not be stored in "+s.storeName()+".")
	}
	encoded := []byte(value)
	var chunks [][]byte
	for offset := 0; offset < len(encoded); offset += chunkBytes {
		chunks = append(chunks, encoded[offset:min(offset+chunkBytes, len(encoded))])
	}
	if len(chunks) == 0 {
		chunks = [][]byte{{}}
	}
	if len(chunks) > maxNativeSecretChunks {
		return nativeFailure("native_secret_too_large", "The secret value exceeds the supported native-store size.")
	}
	digest := sha256.Sum256(encoded)
	manifest := &secretManifest{Generation: generation, UTF8Bytes: len(encoded),
		Chunks: len(chunks), SHA256: hex.EncodeToString(digest[:])}
	written, committed := 0, false
	fail := func(cause error) error {
		if committed {
			var rollback error
			if hadPrevious {
				rollback = s.set(ctx, account, previousRaw)
			} else if ok, deleteErr := s.delete(ctx, account); deleteErr != nil || !ok {
				rollback = nativeFailure("native_secret_rollback_failed", "")
			}
			if rollback != nil {
				return nativeFailure("native_secret_rollback_failed",
					"The native credential-store manifest could not be rolled back.")
			}
		}
		// Every written chunk is tried, as the Python store's _cleanup_candidate does; one failure is reported after.
		var cleanup error
		for index := 0; index < written; index++ {
			if _, err := s.delete(ctx, chunkKey(account, manifest.Generation, index)); err != nil && cleanup == nil {
				cleanup = err
			}
		}
		if cleanup != nil {
			// The cause comes first: it is why the candidate had to be removed (on macOS this code alone hid it).
			return cleanupFailure("An incomplete native credential-store candidate could not be fully removed.", cause, cleanup)
		}
		return cause
	}
	for index, chunk := range chunks {
		if err := s.set(ctx, chunkKey(account, manifest.Generation, index), base64.URLEncoding.EncodeToString(chunk)); err != nil {
			return fail(markPart(err, fmt.Sprintf("chunk %d of %d", index+1, len(chunks))))
		}
		written++
	}
	if back, err := s.readGeneration(ctx, account, manifest); err != nil || back != value {
		return fail(nativeFailure("native_secret_verification_failed",
			"The native credential store did not verify a candidate value."))
	}
	if err := s.set(ctx, account, manifest.render()); err != nil {
		return fail(markPart(err, "manifest"))
	}
	committed = true
	if back, err := s.readGeneration(ctx, account, manifest); err != nil || back != value {
		return fail(nativeFailure("native_secret_verification_failed",
			"The native credential store did not verify the committed value."))
	}
	if previous != nil {
		if err := s.deleteGeneration(ctx, account, previous); err != nil {
			return cleanupFailure(
				"The new native credential-store value is active, but the previous generation could not be fully removed.", err)
		}
	}
	return nil
}

// newGeneration names a chunked write's generation: 16 random bytes in hex, as Python's secrets.token_hex(16).
// The cross-caller conformance test fixes it to compare the items each caller writes.
var newGeneration = func() (string, error) {
	var random [16]byte
	if _, err := rand.Read(random[:]); err != nil {
		return "", err
	}
	return hex.EncodeToString(random[:]), nil
}

// deleteGeneration removes every chunk of one generation, trying each; the first failure when one could not be removed.
func (s *nativeValueStore) deleteGeneration(ctx context.Context, account string, manifest *secretManifest) error {
	var first error
	for index := 0; index < manifest.Chunks; index++ {
		if _, err := s.delete(ctx, chunkKey(account, manifest.Generation, index)); err != nil && first == nil {
			first = err
		}
	}
	return first
}

// getOwn returns the value under account in this store's own service, or ok=false.
func (s *nativeValueStore) getOwn(ctx context.Context, account string) (string, bool, error) {
	key, err := validateNativeKey(account, "account")
	if err != nil {
		return "", false, err
	}
	raw, ok, err := s.get(ctx, key)
	if err != nil || !ok {
		return "", false, err
	}
	manifest, err := parseManifest(raw)
	if err != nil {
		return "", false, err
	}
	if manifest == nil {
		if len(raw) > s.maxBytes {
			return "", false, nativeFailure("native_secret_corrupt", "The native credential-store value exceeds its supported bound.")
		}
		return raw, true, nil
	}
	value, err := s.readGeneration(ctx, key, manifest)
	if err != nil {
		return "", false, err
	}
	return value, true, nil
}

// removeOwn deletes the value under account in this store's own service; false when there was none.
func (s *nativeValueStore) removeOwn(ctx context.Context, account string) (bool, error) {
	key, err := validateNativeKey(account, "account")
	if err != nil {
		return false, err
	}
	if s.goos == "windows" {
		return false, nativeFailure("unsupported_native_secret_platform",
			"The Go caller does not write the Windows credential store yet.")
	}
	if _, ok := s.backend.(oneLineBackend); !ok {
		return s.delete(ctx, key)
	}
	_, found, manifest, err := s.previousManifest(ctx, key)
	if err != nil || !found {
		return false, err
	}
	const partial = "The native credential-store value was only partially removed."
	if manifest != nil {
		if err := s.deleteGeneration(ctx, key, manifest); err != nil {
			return false, cleanupFailure(partial, err)
		}
	}
	if ok, err := s.delete(ctx, key); err != nil || !ok {
		return false, cleanupFailure(partial, err)
	}
	return true, nil
}

type secretManifest struct {
	Generation string `json:"generation"`
	UTF8Bytes  int    `json:"utf8_bytes"`
	Chunks     int    `json:"chunks"`
	SHA256     string `json:"sha256"`
}

func isLowerHex(value string, length int) bool {
	if len(value) != length {
		return false
	}
	for _, c := range value {
		if !strings.ContainsRune("0123456789abcdef", c) {
			return false
		}
	}
	return true
}

// render is the Python _Manifest.render: the prefix and its JSON with sorted keys and no spaces, byte for byte.
func (m *secretManifest) render() string {
	return fmt.Sprintf(`%s{"chunks":%d,"format":%q,"generation":%q,"sha256":%q,"utf8_bytes":%d}`,
		manifestPrefix, m.Chunks, manifestFormat, m.Generation, m.SHA256, m.UTF8Bytes)
}

func parseManifest(value string) (*secretManifest, error) {
	if !strings.HasPrefix(value, manifestPrefix) {
		return nil, nil
	}
	corrupt := nativeFailure("native_secret_corrupt", "The native credential-store record is invalid.")
	decoded, err := decodeJSON([]byte(value[len(manifestPrefix):]))
	if err != nil {
		return nil, corrupt
	}
	payload, ok := decoded.(map[string]any)
	if !ok || len(payload) != 5 {
		return nil, corrupt
	}
	format, _ := payload["format"].(string)
	generation, _ := payload["generation"].(string)
	digest, _ := payload["sha256"].(string)
	byteCount, okBytes := jsonInt(payload["utf8_bytes"])
	chunkCount, okChunks := jsonInt(payload["chunks"])
	if format != manifestFormat || !isLowerHex(generation, 32) || !isLowerHex(digest, 64) ||
		!okBytes || byteCount < 0 || byteCount > maxNativeSecretBytes ||
		!okChunks || chunkCount < 1 || chunkCount > maxNativeSecretChunks {
		return nil, corrupt
	}
	return &secretManifest{Generation: generation, UTF8Bytes: byteCount, Chunks: chunkCount, SHA256: digest}, nil
}

func jsonInt(value any) (int, bool) {
	number, ok := value.(json.Number)
	if !ok {
		return 0, false
	}
	parsed, err := number.Int64()
	if err != nil || strings.ContainsAny(string(number), ".eE") {
		return 0, false
	}
	return int(parsed), true
}

func chunkKey(account, generation string, index int) string {
	digest := sha256.Sum256([]byte(account))
	return fmt.Sprintf("native-v1.%s.%s.%04x", hex.EncodeToString(digest[:]), generation, index)
}

func (s *nativeValueStore) readGeneration(ctx context.Context, account string, manifest *secretManifest) (string, error) {
	var assembled []byte
	for index := 0; index < manifest.Chunks; index++ {
		chunk, ok, err := s.get(ctx, chunkKey(account, manifest.Generation, index))
		if err != nil {
			return "", err
		}
		if !ok {
			return "", nativeFailure("native_secret_corrupt", "The native credential-store value is incomplete.")
		}
		decoded, err := base64.URLEncoding.DecodeString(chunk)
		if err != nil {
			return "", nativeFailure("native_secret_corrupt", "The native credential-store value is invalid.")
		}
		assembled = append(assembled, decoded...)
		if len(assembled) > s.maxBytes {
			return "", nativeFailure("native_secret_corrupt", "The native credential-store value exceeds its declared bound.")
		}
	}
	digest := sha256.Sum256(assembled)
	if len(assembled) != manifest.UTF8Bytes || hex.EncodeToString(digest[:]) != manifest.SHA256 {
		return "", nativeFailure("native_secret_corrupt", "The native credential-store value failed integrity verification.")
	}
	return string(assembled), nil
}

// MemoryBackend is an in-memory NativeBackend for tests. It records values as
// (service, account) pairs, the way every native store addresses them.
type MemoryBackend struct {
	mu     sync.Mutex
	values map[[2]string]string
	State  string // what LockState returns; "" means unlocked
}

// NewMemoryBackend returns an empty in-memory backend.
func NewMemoryBackend() *MemoryBackend {
	return &MemoryBackend{values: map[[2]string]string{}}
}

func (m *MemoryBackend) Get(_ context.Context, service, account string) (string, bool, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	value, ok := m.values[[2]string{service, account}]
	return value, ok, nil
}

func (m *MemoryBackend) Set(_ context.Context, service, account, value string) error {
	m.mu.Lock()
	defer m.mu.Unlock()
	m.values[[2]string{service, account}] = value
	return nil
}

func (m *MemoryBackend) Delete(_ context.Context, service, account string) (bool, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	key := [2]string{service, account}
	_, ok := m.values[key]
	delete(m.values, key)
	return ok, nil
}

func (m *MemoryBackend) LockState(context.Context) string {
	if m.State == "" {
		return LockUnlocked
	}
	return m.State
}

func (m *MemoryBackend) Name() string { return "memory" }

// Entries returns a copy of every stored (service, account) -> value, for tests.
func (m *MemoryBackend) Entries() map[[2]string]string {
	m.mu.Lock()
	defer m.mu.Unlock()
	copied := make(map[[2]string]string, len(m.values))
	for key, value := range m.values {
		copied[key] = value
	}
	return copied
}
