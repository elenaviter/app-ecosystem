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
	"time"
)

const securityTool = "/usr/bin/security"

// securityTimeout bounds every security call (Python's
// MacOSSecurityToolBackend uses the same 20 s). A call still running then is
// most likely waiting on a Keychain dialog: it is stopped and reported,
// never retried.
var securityTimeout = 20 * time.Second

// errSecurityTimeout is errToolTimeout, so a report on any platform can name it.
var errSecurityTimeout = errToolTimeout

// securityCommand is one bounded security invocation; done reports a
// timeout in place of the command's own failure.
func securityCommand(ctx context.Context, args ...string) (*exec.Cmd, func(error) error) {
	bounded, cancel := context.WithTimeout(ctx, securityTimeout)
	cmd := exec.CommandContext(bounded, securityTool, args...)
	return cmd, func(err error) error {
		defer cancel()
		if err != nil && ctx.Err() == nil && errors.Is(bounded.Err(), context.DeadlineExceeded) {
			return errSecurityTimeout
		}
		return err
	}
}

// keychainBackend uses the login Keychain's generic passwords, addressed by
// service and account as Python's keyring macOS backend addresses them. The
// value is written raw (no prefix or encoding) through "security -i" on
// standard input, so it never appears in a process's arguments.
//
// keychain, when set, names one keychain file every command is limited to,
// instead of the user's default and search list. Only the throwaway-keychain
// test sets it, so it never reaches the login keychain.
type keychainBackend struct{ keychain string }

// target is the trailing keychain argument of a command, or none.
func (b keychainBackend) target() []string {
	if b.keychain == "" {
		return nil
	}
	return []string{b.keychain}
}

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

func (b keychainBackend) Get(ctx context.Context, service, account string) (string, bool, error) {
	var stdout bytes.Buffer
	args := append([]string{"find-generic-password", "-s", service, "-a", account, "-w"}, b.target()...)
	cmd, done := securityCommand(ctx, args...)
	cmd.Stdout = &stdout
	if err := done(cmd.Run()); err != nil {
		if errors.Is(err, errSecurityTimeout) {
			return "", false, err
		}
		if exitCode(err) == securityNotFound {
			return "", false, nil
		}
		return "", false, &storeExitError{message: "the Keychain did not return the item", code: exitCode(err)}
	}
	return strings.TrimSuffix(stdout.String(), "\n"), true, nil
}

// quoteForSecurity quotes one argument for "security -i". Its line reader
// is not a shell: inside single quotes a backslash escapes the next
// character, and the shell's '"'"' idiom ends the line with a parse error
// (exit 2), so a backslash and a single quote are each escaped with one
// (measured with security on macOS 14).
func quoteForSecurity(value string) string {
	return "'" + securityQuoteEscaper.Replace(value) + "'"
}

var securityQuoteEscaper = strings.NewReplacer(`\`, `\\`, `'`, `\'`)

// maxSecurityCommandBytes is the longest line "security -i" reads.
const maxSecurityCommandBytes = 4096

func (b keychainBackend) Set(ctx context.Context, service, account, value string) error {
	line, err := b.addLine(service, account, value)
	if err != nil {
		return err
	}
	cmd, done := securityCommand(ctx, "-i")
	cmd.Stdin = strings.NewReader(line)
	var output bytes.Buffer
	cmd.Stdout = &output
	cmd.Stderr = &output
	err = done(cmd.Run())
	if errors.Is(err, errSecurityTimeout) {
		return err
	}
	if err != nil || strings.Contains(output.String(), "error") {
		// The output is never kept: its line may echo the value. -1 is an error the tool printed with exit 0. Only
		// a fixed label of it is, read with the value and its quoted form taken out, and the line's length.
		printed := strings.ReplaceAll(output.String(), quoteForSecurity(value), "")
		printed = strings.ReplaceAll(printed, value, "")
		return &storeExitError{message: "the Keychain did not store the item", code: exitCode(err),
			printed: printedKind(printed), lineBytes: len(line)}
	}
	return nil
}

// addLine is the one "security -i" line that stores value. security -i reads
// a line at a time, and quoting does not protect a line break: whatever
// follows it would run as a further security command. So a control
// character in any argument is refused before the line is built.
func (b keychainBackend) addLine(service, account, value string) (string, error) {
	for _, field := range []string{service, account, value, b.keychain} {
		if strings.IndexFunc(field, isControl) >= 0 {
			return "", errors.New("the Keychain did not store the item: a control character is not allowed")
		}
	}
	// find-generic-password -w prints a value that is not printable ASCII
	// back as hex, so such a value would be read back changed: refuse it on
	// write rather than guess at the hex on read (Python's
	// MacOSSecurityToolBackend.add_line refuses the same values).
	for index := 0; index < len(value); index++ {
		if value[index] >= 0x80 {
			return "", errors.New("the Keychain command line tool stores only printable ASCII values")
		}
	}
	line := "add-generic-password -U -s " + quoteForSecurity(service) + " -a " + quoteForSecurity(account) +
		" -w " + quoteForSecurity(value)
	if b.keychain != "" {
		line += " " + quoteForSecurity(b.keychain)
	}
	line += "\n"
	if len(line) > maxSecurityCommandBytes {
		return "", errors.New("the value is too long for the Keychain command line tool")
	}
	return line, nil
}

func isControl(r rune) bool { return r < 0x20 || r == 0x7f }

// fitsOneLine says whether the value goes raw, on one line the tool reads back unchanged: printable ASCII
// only (find-generic-password -w prints any other value as hex) and a line within the tool's limit. Any other
// value is stored as chunks, whose base64 always fits.
func (b keychainBackend) fitsOneLine(service, account, value string) bool {
	for _, r := range value {
		if r < 0x20 || r > 0x7e {
			return false
		}
	}
	_, err := b.addLine(service, account, value)
	return err == nil
}

func (b keychainBackend) Delete(ctx context.Context, service, account string) (bool, error) {
	args := append([]string{"delete-generic-password", "-s", service, "-a", account}, b.target()...)
	cmd, done := securityCommand(ctx, args...)
	var output bytes.Buffer // delete-generic-password prints the item's attributes, never its value
	cmd.Stdout = &output
	cmd.Stderr = &output
	if err := done(cmd.Run()); err != nil {
		if errors.Is(err, errSecurityTimeout) {
			return false, err
		}
		if exitCode(err) == securityNotFound {
			return false, nil
		}
		return false, &storeExitError{message: "the Keychain did not remove the item", code: exitCode(err),
			printed: printedKind(output.String())}
	}
	return true, nil
}

// List is keychainBackend's NativeLister: "security dump-keychain" without -d
// reads every item's attributes and never a value, and keychainAccounts keeps
// only this service's accounts. A Keychain that asks for a person ends the
// call at the timeout, as every other command does.
func (b keychainBackend) List(ctx context.Context, service string) ([]string, error) {
	var stdout bytes.Buffer
	cmd, done := securityCommand(ctx, append([]string{"dump-keychain"}, b.target()...)...)
	cmd.Stdout = &stdout
	if err := done(cmd.Run()); err != nil {
		return nil, &storeExitError{message: "The Keychain could not be listed.", code: exitCode(err)}
	}
	accounts, err := keychainAccounts(stdout.String(), service)
	if err != nil {
		return nil, &storeExitError{message: "The Keychain listing could not be read to its end.", code: -1}
	}
	return accounts, nil
}
