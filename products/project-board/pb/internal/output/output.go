// Package output is the output contract every pb command keeps, in Go as in Python: --format brief prints "OK" or
// "ERROR <code>" first, then plain lines with refs never cut; --format json prints one JSON object.
package output

import (
	"encoding/json"
	"fmt"
	"io"
)

// Format is how a command prints.
type Format string

const (
	Brief Format = "brief"
	JSON  Format = "json"
)

// ParseFormat accepts the two formats pb has; anything else is an error code.
func ParseFormat(value string) (Format, bool) {
	switch value {
	case "", string(Brief):
		return Brief, true
	case string(JSON):
		return JSON, true
	}
	return "", false
}

// Failure is a refusal or error with a stable code and a sentence for a person.
type Failure struct {
	Code    string `json:"code"`
	Message string `json:"message"`
}

func (f Failure) Error() string { return f.Code + ": " + f.Message }

// Fail prints a failure in the chosen format and returns the exit status 1.
func Fail(w io.Writer, format Format, failure Failure) int {
	if format == JSON {
		_ = WriteJSON(w, map[string]any{"ok": false, "error": failure})
		return 1
	}
	fmt.Fprintf(w, "ERROR %s\n%s\n", failure.Code, failure.Message)
	return 1
}

// WriteJSON prints one indented JSON object and a newline.
func WriteJSON(w io.Writer, value any) error {
	encoder := json.NewEncoder(w)
	encoder.SetIndent("", "  ")
	encoder.SetEscapeHTML(false)
	return encoder.Encode(value)
}
