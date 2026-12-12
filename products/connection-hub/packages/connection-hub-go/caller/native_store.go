// SPDX-License-Identifier: MIT
// Copyright (c) 2026 Elena Viter

package caller

import (
	"errors"
	"os"
	"path/filepath"
	"runtime"
	"unicode/utf8"
)

// Which native credential store one caller state root uses
// (connection_hub.caller.native_store). A state root may carry
// native-store.json beside profiles.json:
//
//		{"format": "connection_hub.native_store.v1", "backend": "macos-security-tool"}
//
//	  - No file, or "backend": "default": the platform's default store.
//	  - "backend": "macos-security-tool": on macOS only, every service name
//	    moves into its own namespace by appending SecurityToolServiceSuffix. A
//	    Keychain lookup is not scoped by state root; the namespace keeps a root
//	    with this selection off every item the default store wrote, and the
//	    other way round. The Go caller always reaches the Keychain through
//	    /usr/bin/security, so here the selection changes only the names.
//	  - Anything else (unreadable, not exactly this shape, an unknown backend,
//	    a backend this platform lacks) is refused, and nothing falls back to
//	    the default.
const (
	NativeStoreFile           = "native-store.json"
	NativeStoreFormat         = "connection_hub.native_store.v1"
	NativeStoreDefault        = "default"
	NativeStoreSecurityTool   = "macos-security-tool"
	SecurityToolServiceSuffix = ".macos-security-tool"
	nativeStoreMaxFileBytes   = 4096
)

// NativeStoreSelection is a state root's native store choice.
type NativeStoreSelection struct {
	Backend string // NativeStoreDefault or NativeStoreSecurityTool
}

// IsDefault reports whether the selection keeps the platform default.
func (s NativeStoreSelection) IsDefault() bool {
	return s.Backend == "" || s.Backend == NativeStoreDefault
}

// Service is the service name a store uses under this selection.
func (s NativeStoreSelection) Service(base string) string {
	if s.IsDefault() {
		return base
	}
	return base + SecurityToolServiceSuffix
}

func invalidNativeStore(path, reason string) *Error {
	return credentialError("native_store_selection_invalid",
		"The native store selection "+path+" is invalid ("+reason+"). Fix or remove the file; nothing falls back to "+
			"the default store while it is there.")
}

// ReadNativeStoreSelection is read_native_store_selection: the selection of
// the state root at root; absent means the default. goos "" means the
// running platform. An unusable file is a CredentialError.
func ReadNativeStoreSelection(root, goos string) (NativeStoreSelection, error) {
	if goos == "" {
		goos = runtime.GOOS
	}
	path := filepath.Join(root, NativeStoreFile)
	raw, err := os.ReadFile(path)
	if errors.Is(err, os.ErrNotExist) {
		return NativeStoreSelection{Backend: NativeStoreDefault}, nil
	}
	if err != nil {
		return NativeStoreSelection{}, invalidNativeStore(path, "it cannot be read")
	}
	if len(raw) > nativeStoreMaxFileBytes {
		return NativeStoreSelection{}, invalidNativeStore(path, "it is too large")
	}
	var decoded any
	if utf8.Valid(raw) && !hasUTF8BOM(raw) {
		decoded, err = decodeJSON(raw)
	} else {
		err = errors.New("not UTF-8 JSON")
	}
	if err != nil {
		return NativeStoreSelection{}, invalidNativeStore(path, "it is not JSON")
	}
	document, ok := decoded.(map[string]any)
	_, hasFormat := document["format"]
	_, hasBackend := document["backend"]
	if !ok || len(document) != 2 || !hasFormat || !hasBackend {
		return NativeStoreSelection{}, invalidNativeStore(path, `it must hold exactly "format" and "backend"`)
	}
	if format, _ := document["format"].(string); format != NativeStoreFormat {
		return NativeStoreSelection{}, invalidNativeStore(path, `"format" must be "`+NativeStoreFormat+`"`)
	}
	backend, _ := document["backend"].(string)
	if backend == NativeStoreDefault {
		return NativeStoreSelection{Backend: NativeStoreDefault}, nil
	}
	if backend != NativeStoreSecurityTool {
		return NativeStoreSelection{}, invalidNativeStore(path,
			`"backend" must be "`+NativeStoreDefault+`" or "`+NativeStoreSecurityTool+`"`)
	}
	if goos != "darwin" {
		return NativeStoreSelection{}, credentialError("native_store_selection_unsupported",
			"The native store selection "+path+` names "`+NativeStoreSecurityTool+`", which exists only on macOS. `+
				"Remove the file on this machine.")
	}
	return NativeStoreSelection{Backend: NativeStoreSecurityTool}, nil
}

// hasUTF8BOM: Python's json.loads refuses a leading byte order mark.
func hasUTF8BOM(raw []byte) bool {
	return len(raw) >= 3 && raw[0] == 0xef && raw[1] == 0xbb && raw[2] == 0xbf
}
