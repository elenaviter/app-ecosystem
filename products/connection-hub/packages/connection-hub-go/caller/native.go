// SPDX-License-Identifier: MIT
// Copyright (c) 2026 Elena Viter

package caller

import (
	"context"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"encoding/json"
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
)

// nativeSecretError is NativeSecretError: a stable, secret-safe custody failure.
type nativeSecretError struct {
	code, message string
}

func (e *nativeSecretError) Error() string { return e.message }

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
// service. Values are stored raw on Linux and macOS; a chunked manifest (which
// only the Python store's Windows path writes) is read but never written here.
type nativeValueStore struct {
	service  string
	backend  NativeBackend
	goos     string
	maxBytes int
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
		return nativeFailure("native_secret_write_failed", "The value could not be stored in "+s.storeName()+".")
	}
	return nil
}

func (s *nativeValueStore) get(ctx context.Context, account string) (string, bool, error) {
	if err := s.requireUnlocked(ctx); err != nil {
		return "", false, err
	}
	value, ok, err := s.backend.Get(ctx, s.service, account)
	if err != nil {
		return "", false, nativeFailure("native_secret_read_failed", "The value could not be read from "+s.storeName()+".")
	}
	return value, ok, nil
}

func (s *nativeValueStore) delete(ctx context.Context, account string) (bool, error) {
	if err := s.requireUnlocked(ctx); err != nil {
		return false, err
	}
	ok, err := s.backend.Delete(ctx, s.service, account)
	if err != nil {
		return false, nativeFailure("native_secret_delete_failed", "The value could not be removed from "+s.storeName()+".")
	}
	return ok, nil
}

// Replace stores value under account.
func (s *nativeValueStore) Replace(ctx context.Context, account, value string) error {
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
	return s.set(ctx, key, value)
}

// Get returns the value under account, or ok=false.
func (s *nativeValueStore) Get(ctx context.Context, account string) (string, bool, error) {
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

// Remove deletes the value under account; false when there was none.
func (s *nativeValueStore) Remove(ctx context.Context, account string) (bool, error) {
	key, err := validateNativeKey(account, "account")
	if err != nil {
		return false, err
	}
	if s.goos == "windows" {
		return false, nativeFailure("unsupported_native_secret_platform",
			"The Go caller does not write the Windows credential store yet.")
	}
	return s.delete(ctx, key)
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
