// SPDX-License-Identifier: MIT
// Copyright (c) 2026 Elena Viter

package caller

import (
	"errors"
	"fmt"
)

// Kind names the class of a caller failure, as the Python caller's exception
// classes do (connection_hub.caller.errors). A Go client switches on Code
// first; Kind is the coarse family.
type Kind string

const (
	KindClient        Kind = "client"        // ConnectionHubClientError (and AuthorizationError, its alias)
	KindState         Kind = "state"         // StateError
	KindProfile       Kind = "profile"       // ProfileError
	KindCredential    Kind = "credential"    // CredentialError
	KindUpstream      Kind = "upstream"      // UpstreamError
	KindConfiguration Kind = "configuration" // ClientConfigurationError
	KindHostControl   Kind = "host_control"  // HostControlError
)

// Error is a fixed, user-safe failure of the caller side of Connection Hub.
//
// It mirrors ConnectionHubClientError: a stable Code, a Message safe to show,
// and the ExitCode a command line should use. HTTPStatus, RetryAfterSeconds and
// Details carry what the Python error keeps on .status and .details (the HTTP
// status of a refused request, the wait a refusing server named, and the
// request's safe description). No field ever holds a credential.
type Error struct {
	Kind              Kind
	Code              string
	Message           string
	ExitCode          int
	HTTPStatus        int // 0 when no HTTP status applies
	RetryAfterSeconds *int
	Details           map[string]any
	cause             error
}

func (e *Error) Error() string { return e.Message }

// Unwrap returns the underlying failure, which never carries secret material.
func (e *Error) Unwrap() error { return e.cause }

// Is reports whether target is an *Error with the same Code (and Kind when set).
func (e *Error) Is(target error) bool {
	var other *Error
	if !errors.As(target, &other) || other == nil {
		return false
	}
	if other.Code != "" && other.Code != e.Code {
		return false
	}
	return other.Kind == "" || other.Kind == e.Kind
}

func newError(kind Kind, code, message string) *Error {
	if code == "" {
		code = "connection_hub_error"
	}
	if message == "" {
		message = "Connection Hub could not complete the request."
	}
	return &Error{Kind: kind, Code: code, Message: message, ExitCode: 2}
}

func stateError(code, message string) *Error      { return newError(KindState, code, message) }
func profileError(code, message string) *Error    { return newError(KindProfile, code, message) }
func credentialError(code, message string) *Error { return newError(KindCredential, code, message) }
func upstreamError(code, message string) *Error   { return newError(KindUpstream, code, message) }
func configurationError(code, message string) *Error {
	return newError(KindConfiguration, code, message)
}

// authorizationError is the Python AuthorizationError, an alias of the base class.
func authorizationError(code, message string) *Error { return newError(KindClient, code, message) }

func (e *Error) withCause(cause error) *Error {
	e.cause = cause
	return e
}

func (e *Error) withStatus(status int) *Error {
	e.HTTPStatus = status
	return e
}

// AsError returns the *Error inside err, if any.
func AsError(err error) (*Error, bool) {
	var target *Error
	if errors.As(err, &target) {
		return target, true
	}
	return nil, false
}

// CodeOf returns the Code of the *Error inside err, or "".
func CodeOf(err error) string {
	if e, ok := AsError(err); ok {
		return e.Code
	}
	return ""
}

func (e *Error) String() string {
	return fmt.Sprintf("%s: %s", e.Code, e.Message)
}
