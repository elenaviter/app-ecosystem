// SPDX-License-Identifier: MIT
// Copyright (c) 2026 Elena Viter

package caller

import (
	"context"
	"errors"
	"os"
	"path/filepath"
	"sort"
	"time"
)

const stateLockTimeout = 10 * time.Second

// atomicJSONState is AtomicJsonState: one JSON document with a schema and one
// collection, read and replaced under "<file>.lock", written atomically with
// mode 0600 in a 0700 directory. The document is kept as decoded JSON, so a
// record or key this module does not know survives a write unchanged.
type atomicJSONState struct {
	path       string
	schema     string
	collection string
}

func newAtomicJSONState(path, schema, collection string) *atomicJSONState {
	return &atomicJSONState{path: path, schema: schema, collection: collection}
}

func (s *atomicJSONState) lockPath() string { return s.path + ".lock" }

func (s *atomicJSONState) empty() map[string]any {
	return map[string]any{"schema": s.schema, s.collection: map[string]any{}}
}

func (s *atomicJSONState) prepareParent() error {
	parent := filepath.Dir(s.path)
	if err := os.MkdirAll(parent, 0o700); err != nil {
		return stateError("state_directory_permissions",
			"Cannot secure the Connection Hub state directory: "+parent+".").withCause(err)
	}
	if err := os.Chmod(parent, 0o700); err != nil {
		return stateError("state_directory_permissions",
			"Cannot secure the Connection Hub state directory: "+parent+".").withCause(err)
	}
	return nil
}

func rejectSymlink(path string) error {
	if info, err := os.Lstat(path); err == nil && info.Mode()&os.ModeSymlink != 0 {
		return stateError("state_symlink_rejected",
			"Connection Hub refuses to use a symbolic link as a state file: "+path+".")
	}
	return nil
}

func (s *atomicJSONState) loadUnlocked() (map[string]any, error) {
	if err := rejectSymlink(s.path); err != nil {
		return nil, err
	}
	data, err := os.ReadFile(s.path)
	if errors.Is(err, os.ErrNotExist) {
		return s.empty(), nil
	}
	if err != nil {
		return nil, stateError("invalid_state_file", "Connection Hub cannot read its state file: "+s.path+".").withCause(err)
	}
	decoded, err := decodeJSON(data)
	if err != nil {
		return nil, stateError("invalid_state_file", "Connection Hub cannot read its state file: "+s.path+".").withCause(err)
	}
	document, ok := decoded.(map[string]any)
	if !ok || document["schema"] != s.schema {
		return nil, stateError("invalid_state_schema", "Connection Hub state has an unsupported schema: "+s.path+".")
	}
	if _, ok := document[s.collection].(map[string]any); !ok {
		return nil, stateError("invalid_state_schema", "Connection Hub state has an unsupported schema: "+s.path+".")
	}
	return document, nil
}

func (s *atomicJSONState) writeUnlocked(document map[string]any) error {
	encoded, err := pyJSONIndent(document)
	if err != nil {
		return stateError("state_write_failed", "Connection Hub cannot update its state file: "+s.path+".").withCause(err)
	}
	encoded = append(encoded, '\n')
	failed := func(cause error) error {
		return stateError("state_write_failed", "Connection Hub cannot update its state file: "+s.path+".").withCause(cause)
	}
	temporary, err := os.CreateTemp(filepath.Dir(s.path), "."+filepath.Base(s.path)+".*.tmp")
	if err != nil {
		return failed(err)
	}
	name := temporary.Name()
	defer os.Remove(name)
	if err := temporary.Chmod(0o600); err != nil {
		temporary.Close()
		return failed(err)
	}
	if _, err := temporary.Write(encoded); err != nil {
		temporary.Close()
		return failed(err)
	}
	if err := temporary.Sync(); err != nil {
		temporary.Close()
		return failed(err)
	}
	if err := temporary.Close(); err != nil {
		return failed(err)
	}
	if err := os.Rename(name, s.path); err != nil {
		return failed(err)
	}
	if directory, err := os.Open(filepath.Dir(s.path)); err == nil {
		_ = directory.Sync()
		_ = directory.Close()
	}
	return nil
}

func (s *atomicJSONState) withLock(ctx context.Context, write bool, operation func(map[string]any) error) error {
	if err := s.prepareParent(); err != nil {
		return err
	}
	if err := rejectSymlink(s.lockPath()); err != nil {
		return err
	}
	lock, err := acquireFileLock(ctx, s.lockPath(), stateLockTimeout)
	if errors.Is(err, errLockTimeout) {
		return stateError("state_lock_timeout", "Timed out waiting for the Connection Hub state lock: "+s.lockPath()+".")
	}
	if err != nil {
		if ctxErr := ctx.Err(); ctxErr != nil {
			return ctxErr
		}
		return stateError("state_lock_permissions", "Cannot secure the Connection Hub state lock: "+s.lockPath()+".").withCause(err)
	}
	defer lock.release()
	if err := os.Chmod(s.lockPath(), 0o600); err != nil {
		return stateError("state_lock_permissions", "Cannot secure the Connection Hub state lock: "+s.lockPath()+".").withCause(err)
	}
	document, err := s.loadUnlocked()
	if err != nil {
		return err
	}
	if err := operation(document); err != nil {
		return err
	}
	if write {
		return s.writeUnlocked(document)
	}
	return nil
}

// read is AtomicJsonState.read: no lock when the file does not exist.
func (s *atomicJSONState) read(ctx context.Context) (map[string]any, error) {
	if err := rejectSymlink(s.path); err != nil {
		return nil, err
	}
	if _, err := os.Stat(s.path); errors.Is(err, os.ErrNotExist) {
		return s.empty(), nil
	}
	var result map[string]any
	err := s.withLock(ctx, false, func(document map[string]any) error {
		result = document
		return nil
	})
	return result, err
}

func (s *atomicJSONState) mutate(ctx context.Context, operation func(map[string]any) error) error {
	return s.withLock(ctx, true, operation)
}

// ProfileSchema is the profiles.json schema the Python caller writes.
const ProfileSchema = "connection_hub_cli.profiles.v1"

// ProfileStore is connection_hub.caller.state.ProfileStore over profiles.json.
type ProfileStore struct {
	document *atomicJSONState
}

// NewProfileStore opens the profile store at path (StatePaths.Profiles()).
func NewProfileStore(path string) *ProfileStore {
	return &ProfileStore{document: newAtomicJSONState(path, ProfileSchema, "profiles")}
}

// Path is the profiles.json path.
func (s *ProfileStore) Path() string { return s.document.path }

func recordAsProfile(raw any) (CallerProfile, error) {
	value, ok := raw.(map[string]any)
	if !ok {
		return CallerProfile{}, profileError("invalid_profile_record", "A stored caller profile is invalid.")
	}
	return profileFromDict(value)
}

// List returns every profile, sorted by name.
func (s *ProfileStore) List(ctx context.Context) ([]CallerProfile, error) {
	document, err := s.document.read(ctx)
	if err != nil {
		return nil, err
	}
	raw := document["profiles"].(map[string]any)
	names := make([]string, 0, len(raw))
	for name := range raw {
		names = append(names, name)
	}
	sort.Strings(names)
	profiles := make([]CallerProfile, 0, len(names))
	for _, name := range names {
		profile, err := recordAsProfile(raw[name])
		if err != nil {
			return nil, err
		}
		profiles = append(profiles, profile)
	}
	return profiles, nil
}

// Get returns the named profile, or (nil, nil) when it does not exist.
func (s *ProfileStore) Get(ctx context.Context, name string) (*CallerProfile, error) {
	name, err := ValidateName(name)
	if err != nil {
		return nil, err
	}
	document, err := s.document.read(ctx)
	if err != nil {
		return nil, err
	}
	raw, ok := document["profiles"].(map[string]any)[name].(map[string]any)
	if !ok {
		return nil, nil
	}
	profile, err := profileFromDict(raw)
	if err != nil {
		return nil, err
	}
	return &profile, nil
}

// Require returns the named profile, or profile_not_found.
func (s *ProfileStore) Require(ctx context.Context, name string) (CallerProfile, error) {
	name, err := ValidateName(name)
	if err != nil {
		return CallerProfile{}, err
	}
	profile, err := s.Get(ctx, name)
	if err != nil {
		return CallerProfile{}, err
	}
	if profile == nil {
		return CallerProfile{}, profileError("profile_not_found", "Caller profile '"+name+"' does not exist.")
	}
	return *profile, nil
}

// Add stores a new profile, or profile_exists.
func (s *ProfileStore) Add(ctx context.Context, profile CallerProfile) error {
	if err := requireCanonicalName(profile.Name); err != nil {
		return err
	}
	record, err := profile.toDict()
	if err != nil {
		return err
	}
	return s.document.mutate(ctx, func(document map[string]any) error {
		profiles := document["profiles"].(map[string]any)
		if _, exists := profiles[profile.Name]; exists {
			return profileError("profile_exists", "Caller profile '"+profile.Name+"' already exists.")
		}
		profiles[profile.Name] = record
		return nil
	})
}

// Update replaces an existing profile's record, or profile_not_found.
func (s *ProfileStore) Update(ctx context.Context, profile CallerProfile) error {
	if err := requireCanonicalName(profile.Name); err != nil {
		return err
	}
	record, err := profile.toDict()
	if err != nil {
		return err
	}
	return s.document.mutate(ctx, func(document map[string]any) error {
		profiles := document["profiles"].(map[string]any)
		if _, exists := profiles[profile.Name]; !exists {
			return profileError("profile_not_found", "Caller profile '"+profile.Name+"' does not exist.")
		}
		profiles[profile.Name] = record
		return nil
	})
}

// Remove deletes the named profile and returns it, or profile_not_found.
func (s *ProfileStore) Remove(ctx context.Context, name string) (CallerProfile, error) {
	name, err := ValidateName(name)
	if err != nil {
		return CallerProfile{}, err
	}
	var removed CallerProfile
	err = s.document.mutate(ctx, func(document map[string]any) error {
		profiles := document["profiles"].(map[string]any)
		raw, ok := profiles[name].(map[string]any)
		delete(profiles, name)
		if !ok {
			return profileError("profile_not_found", "Caller profile '"+name+"' does not exist.")
		}
		profile, err := profileFromDict(raw)
		if err != nil {
			return err
		}
		removed = profile
		return nil
	})
	return removed, err
}

// RemoveMatching is ProfileStore.remove_matching(expected.name, expected):
// it removes the record only while it is still exactly expected, in one
// state-lock section, so a caller that checked a record under another lock
// never removes a replacement written meanwhile (profile_changed). The
// stored record is compared as parsed, so an older valid record that parses
// to the same profile is still the one read.
func (s *ProfileStore) RemoveMatching(ctx context.Context, expected CallerProfile) (CallerProfile, error) {
	name := expected.Name
	if err := requireCanonicalName(name); err != nil {
		return CallerProfile{}, err
	}
	var removed CallerProfile
	err := s.document.mutate(ctx, func(document map[string]any) error {
		profiles := document["profiles"].(map[string]any)
		raw, ok := profiles[name].(map[string]any)
		if !ok {
			return profileError("profile_not_found", "Caller profile '"+name+"' does not exist.")
		}
		current, err := profileFromDict(raw)
		if err != nil {
			return err
		}
		if !current.equal(expected) {
			return profileError("profile_changed",
				"Caller profile '"+name+"' changed while it was being removed; nothing was removed.")
		}
		delete(profiles, name)
		removed = current
		return nil
	})
	return removed, err
}
