// SPDX-License-Identifier: MIT
// Copyright (c) 2026 Elena Viter

package caller

import (
	"crypto/subtle"
	"fmt"
	"net/http"
)

const redacted = "[redacted]"

// Bearer is a Card credential held opaquely. Printing, formatting, logging or
// JSON-encoding it yields "[redacted]"; the value leaves only at the
// authenticated request boundary, through Authorize or Reveal.
type Bearer struct {
	value string
}

// NewBearer wraps a credential value. It is used by the stores in this package
// and by tests; callers normally receive a Bearer from ResolveProfileBearer.
func NewBearer(value string) Bearer { return Bearer{value: value} }

// IsZero reports whether no credential is held.
func (b Bearer) IsZero() bool { return b.value == "" }

// Authorize sets the request's Authorization header to this bearer.
func (b Bearer) Authorize(req *http.Request) {
	req.Header.Set("Authorization", "Bearer "+b.value)
}

// Reveal returns the raw credential for a transport that needs it as text (a
// WebSocket header, a Data Bus admission). Pass it straight to that boundary;
// never print, log, store or export it.
func (b Bearer) Reveal() string { return b.value }

// Equal compares two bearers in constant time.
func (b Bearer) Equal(other Bearer) bool {
	return subtle.ConstantTimeCompare([]byte(b.value), []byte(other.value)) == 1
}

func (b Bearer) String() string               { return redacted }
func (b Bearer) GoString() string             { return redacted }
func (b Bearer) Format(f fmt.State, _ rune)   { _, _ = f.Write([]byte(redacted)) }
func (b Bearer) MarshalJSON() ([]byte, error) { return []byte(`"` + redacted + `"`), nil }
func (b Bearer) MarshalText() ([]byte, error) { return []byte(redacted), nil }
func (b *Bearer) UnmarshalJSON(_ []byte) error {
	return fmt.Errorf("a Bearer is never decoded from JSON")
}
