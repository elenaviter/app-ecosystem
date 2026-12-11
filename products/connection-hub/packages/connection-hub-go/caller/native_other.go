// SPDX-License-Identifier: MIT
// Copyright (c) 2026 Elena Viter

//go:build !linux && !darwin

package caller

// platformBackend: the Windows Credential Manager layout of Python's keyring
// (and its chunked values) is not ported yet, so no backend is offered here.
func platformBackend() (NativeBackend, error) {
	return nil, nativeFailure("unsupported_native_secret_platform",
		"This operating system has no native credential store the Go caller supports yet.")
}
