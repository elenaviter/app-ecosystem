// SPDX-License-Identifier: MIT
// Copyright (c) 2026 Elena Viter

//go:build darwin

package caller

import (
	"bytes"
	"context"
	"errors"
	"os/exec"
	"strings"
)

const securityTool = "/usr/bin/security"

// keychainBackend uses the login Keychain's generic passwords, addressed by
// service and account as Python's keyring macOS backend addresses them. The
// value is written raw (no prefix or encoding) through "security -i" on
// standard input, so it never appears in a process's arguments.
type keychainBackend struct{}

func platformBackend() (NativeBackend, error) { return keychainBackend{}, nil }

func (keychainBackend) Name() string { return "macOS Keychain (security)" }

func (keychainBackend) LockState(context.Context) string { return LockUnknown }

// securityNotFound is the exit status security uses for a missing item.
const securityNotFound = 44

func exitCode(err error) int {
	var exitErr *exec.ExitError
	if errors.As(err, &exitErr) {
		return exitErr.ExitCode()
	}
	return -1
}

func (keychainBackend) Get(ctx context.Context, service, account string) (string, bool, error) {
	var stdout bytes.Buffer
	cmd := exec.CommandContext(ctx, securityTool, "find-generic-password", "-s", service, "-a", account, "-w")
	cmd.Stdout = &stdout
	if err := cmd.Run(); err != nil {
		if exitCode(err) == securityNotFound {
			return "", false, nil
		}
		return "", false, errors.New("the Keychain did not return the item")
	}
	return strings.TrimSuffix(stdout.String(), "\n"), true, nil
}

// quoteForSecurity quotes one argument for "security -i", which splits its
// input lines like a shell.
func quoteForSecurity(value string) string {
	return "'" + strings.ReplaceAll(value, "'", `'"'"'`) + "'"
}

// maxSecurityCommandBytes is the longest line "security -i" reads.
const maxSecurityCommandBytes = 4096

func (keychainBackend) Set(ctx context.Context, service, account, value string) error {
	line := "add-generic-password -U -s " + quoteForSecurity(service) + " -a " + quoteForSecurity(account) +
		" -w " + quoteForSecurity(value) + "\n"
	if len(line) > maxSecurityCommandBytes {
		return errors.New("the value is too long for the Keychain command line tool")
	}
	cmd := exec.CommandContext(ctx, securityTool, "-i")
	cmd.Stdin = strings.NewReader(line)
	var output bytes.Buffer
	cmd.Stdout = &output
	cmd.Stderr = &output
	if err := cmd.Run(); err != nil || strings.Contains(output.String(), "error") {
		return errors.New("the Keychain did not store the item")
	}
	return nil
}

func (keychainBackend) Delete(ctx context.Context, service, account string) (bool, error) {
	cmd := exec.CommandContext(ctx, securityTool, "delete-generic-password", "-s", service, "-a", account)
	if err := cmd.Run(); err != nil {
		if exitCode(err) == securityNotFound {
			return false, nil
		}
		return false, errors.New("the Keychain did not remove the item")
	}
	return true, nil
}
