// SPDX-License-Identifier: MIT
// Copyright (c) 2026 Elena Viter

package caller

import (
	"crypto/rand"
	"crypto/sha256"
	"encoding/base64"
	"encoding/hex"
	"fmt"
)

// PKCEParameters is one browser authorization's PKCE verifier, its S256
// challenge and the state value (authorization.pkce.PKCEParameters). The
// verifier never leaves this process except in the code exchange.
type PKCEParameters struct {
	codeVerifier  string
	CodeChallenge string
	State         string
}

// String never shows the verifier.
func (p PKCEParameters) String() string {
	return fmt.Sprintf("PKCEParameters(code_challenge=%q)", p.CodeChallenge)
}

// GoString never shows the verifier.
func (p PKCEParameters) GoString() string { return p.String() }

// CodeChallenge is code_challenge: base64url(SHA-256(verifier)) without padding.
func CodeChallenge(codeVerifier string) string {
	digest := sha256.Sum256([]byte(codeVerifier))
	return base64.RawURLEncoding.EncodeToString(digest[:])
}

// GeneratePKCE is generate_pkce: a verifier of secrets.token_urlsafe(64) and a
// state of secrets.token_urlsafe(32).
func GeneratePKCE() (PKCEParameters, error) {
	verifier, err := tokenURLSafe(64)
	if err != nil {
		return PKCEParameters{}, err
	}
	state, err := tokenURLSafe(32)
	if err != nil {
		return PKCEParameters{}, err
	}
	return PKCEParameters{codeVerifier: verifier, CodeChallenge: CodeChallenge(verifier), State: state}, nil
}

// tokenURLSafe is secrets.token_urlsafe(size).
func tokenURLSafe(size int) (string, error) {
	buffer := make([]byte, size)
	if _, err := rand.Read(buffer); err != nil {
		return "", err
	}
	return base64.RawURLEncoding.EncodeToString(buffer), nil
}

// tokenHex is secrets.token_hex(size).
func tokenHex(size int) (string, error) {
	buffer := make([]byte, size)
	if _, err := rand.Read(buffer); err != nil {
		return "", err
	}
	return hex.EncodeToString(buffer), nil
}

// uuid4Hex is uuid.uuid4().hex: 32 lowercase hex digits with the version 4
// and RFC 4122 variant bits set.
func uuid4Hex() (string, error) {
	buffer := make([]byte, 16)
	if _, err := rand.Read(buffer); err != nil {
		return "", err
	}
	buffer[6] = buffer[6]&0x0f | 0x40
	buffer[8] = buffer[8]&0x3f | 0x80
	return hex.EncodeToString(buffer), nil
}
