// SPDX-License-Identifier: MIT
// Copyright (c) 2026 Elena Viter

package caller

import (
	"bufio"
	"context"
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
// here: no other service's names leave this function.
func keychainAccounts(dump, service string) []string {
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
	flush()
	return sortedOnce(accounts)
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
