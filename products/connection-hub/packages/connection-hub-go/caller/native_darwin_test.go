// SPDX-License-Identifier: MIT
// Copyright (c) 2026 Elena Viter

//go:build darwin

package caller

import "testing"

// The security -i line is built without running security: nothing here
// touches a Keychain.
func TestSecurityAddLineRefusesWhatCannotBeReadBack(t *testing.T) {
	backend := keychainBackend{}
	if line, err := backend.addLine("svc", "acct", `printable 'quoted' \ ~`); err != nil ||
		line != `add-generic-password -U -s 'svc' -a 'acct' -w 'printable \'quoted\' \\ ~'`+"\n" {
		t.Fatalf("printable ASCII: %q, %v", line, err)
	}
	for _, value := range []string{"café", " ", "emoji \U0001F600", "\xff"} {
		if _, err := backend.addLine("svc", "acct", value); err == nil ||
			err.Error() != "the Keychain command line tool stores only printable ASCII values" {
			t.Errorf("%q: got %v", value, err)
		}
	}
	for _, value := range []string{"a\nb", "a\tb", "a\x7fb"} {
		if _, err := backend.addLine("svc", "acct", value); err == nil {
			t.Errorf("%q: a control character was accepted", value)
		}
	}
}
