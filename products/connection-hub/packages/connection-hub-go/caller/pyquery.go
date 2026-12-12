// SPDX-License-Identifier: MIT
// Copyright (c) 2026 Elena Viter

package caller

// Exact equivalents of the urllib.parse and html behaviours the sign-in flows
// depend on: parse_qsl, unquote (UTF-8, errors="replace"), urlencode and
// html.escape. The conformance fixtures (testdata/signin_*.json) pin them.

import (
	"crypto/subtle"
	"errors"
	"net/url"
	"strings"
	"unicode/utf8"
)

var errQuery = errors.New("invalid query")

// pyParseQSL is urllib.parse.parse_qsl(qs, keep_blank_values, strict_parsing,
// max_num_fields=maxFields) with the default UTF-8 and errors="replace". A
// maxFields of 0 or less means no limit. It returns errQuery where Python
// raises ValueError.
func pyParseQSL(qs string, keepBlank, strict bool, maxFields int) ([][2]string, error) {
	if maxFields > 0 {
		fields := 0
		if qs != "" {
			fields = 1 + strings.Count(qs, "&")
		}
		if maxFields < fields {
			return nil, errQuery
		}
	}
	result := [][2]string{}
	if qs == "" {
		return result, nil
	}
	for _, nameValue := range strings.Split(qs, "&") {
		if nameValue == "" && !strict {
			continue
		}
		name, value, found := strings.Cut(nameValue, "=")
		if !found {
			if strict {
				return nil, errQuery
			}
			if !keepBlank {
				continue
			}
		}
		if value != "" || keepBlank {
			result = append(result, [2]string{
				pyUnquote(strings.ReplaceAll(name, "+", " ")),
				pyUnquote(strings.ReplaceAll(value, "+", " ")),
			})
		}
	}
	return result, nil
}

// pyParseQS is urllib.parse.parse_qs: the values of each name, in order.
func pyParseQS(qs string, keepBlank, strict bool, maxFields int) (map[string][]string, error) {
	pairs, err := pyParseQSL(qs, keepBlank, strict, maxFields)
	if err != nil {
		return nil, err
	}
	values := map[string][]string{}
	for _, pair := range pairs {
		values[pair[0]] = append(values[pair[0]], pair[1])
	}
	return values, nil
}

func hexValue(c byte) (byte, bool) {
	switch {
	case c >= '0' && c <= '9':
		return c - '0', true
	case c >= 'a' && c <= 'f':
		return c - 'a' + 10, true
	case c >= 'A' && c <= 'F':
		return c - 'A' + 10, true
	}
	return 0, false
}

// pyUnquote is urllib.parse.unquote(value): %XX escapes in runs of ASCII are
// decoded as UTF-8 with errors="replace"; other characters are kept.
func pyUnquote(value string) string {
	if !strings.Contains(value, "%") {
		return value
	}
	var out strings.Builder
	start := 0
	flush := func(end int) {
		if start < end {
			out.WriteString(pyDecodeUTF8Replace(pyUnquoteToBytes(value[start:end])))
		}
	}
	for index := 0; index < len(value); {
		if value[index] < utf8.RuneSelf {
			index++
			continue
		}
		flush(index)
		_, size := utf8.DecodeRuneInString(value[index:])
		out.WriteString(value[index : index+size])
		index += size
		start = index
	}
	flush(len(value))
	return out.String()
}

// pyUnquoteToBytes is unquote_to_bytes for an ASCII run.
func pyUnquoteToBytes(value string) []byte {
	out := make([]byte, 0, len(value))
	for index := 0; index < len(value); index++ {
		if value[index] == '%' && index+2 < len(value) {
			high, okHigh := hexValue(value[index+1])
			low, okLow := hexValue(value[index+2])
			if okHigh && okLow {
				out = append(out, high<<4|low)
				index += 2
				continue
			}
		}
		out = append(out, value[index])
	}
	return out
}

// pyDecodeUTF8Replace is bytes.decode("utf-8", "replace"): each maximal
// invalid subpart becomes one U+FFFD, as CPython's decoder does.
func pyDecodeUTF8Replace(data []byte) string {
	var out strings.Builder
	for index := 0; index < len(data); {
		lead := data[index]
		if lead < 0x80 {
			out.WriteByte(lead)
			index++
			continue
		}
		var need int
		low, high := byte(0x80), byte(0xBF)
		switch {
		case lead >= 0xC2 && lead <= 0xDF:
			need = 1
		case lead == 0xE0:
			need, low = 2, 0xA0
		case lead >= 0xE1 && lead <= 0xEC, lead == 0xEE, lead == 0xEF:
			need = 2
		case lead == 0xED:
			need, high = 2, 0x9F
		case lead == 0xF0:
			need, low = 3, 0x90
		case lead >= 0xF1 && lead <= 0xF3:
			need = 3
		case lead == 0xF4:
			need, high = 3, 0x8F
		default:
			out.WriteRune(utf8.RuneError)
			index++
			continue
		}
		consumed := 1
		valid := true
		for consumed <= need {
			if index+consumed >= len(data) {
				valid = false
				break
			}
			c := data[index+consumed]
			lo, hi := byte(0x80), byte(0xBF)
			if consumed == 1 {
				lo, hi = low, high
			}
			if c < lo || c > hi {
				valid = false
				break
			}
			consumed++
		}
		if !valid {
			out.WriteRune(utf8.RuneError)
			index += consumed
			continue
		}
		out.Write(data[index : index+consumed])
		index += consumed
	}
	return out.String()
}

// pyURLEncode is urllib.parse.urlencode(pairs): quote_plus on each name and
// value, which escapes exactly what url.QueryEscape escapes.
func pyURLEncode(pairs [][2]string) string {
	parts := make([]string, 0, len(pairs))
	for _, pair := range pairs {
		parts = append(parts, url.QueryEscape(pair[0])+"="+url.QueryEscape(pair[1]))
	}
	return strings.Join(parts, "&")
}

// pyHTMLEscape is html.escape(value) with quote=True.
var pyHTMLEscaper = strings.NewReplacer("&", "&amp;", "<", "&lt;", ">", "&gt;", `"`, "&quot;", "'", "&#x27;")

func pyHTMLEscape(value string) string { return pyHTMLEscaper.Replace(value) }

// errNonASCIICompare is the TypeError secrets.compare_digest raises for a str
// holding a character outside ASCII.
var errNonASCIICompare = errors.New("comparing strings with non-ASCII characters is not supported")

// compareDigest is secrets.compare_digest for two str values.
func compareDigest(left, right string) (bool, error) {
	for _, value := range []string{left, right} {
		for index := 0; index < len(value); index++ {
			if value[index] >= utf8.RuneSelf {
				return false, errNonASCIICompare
			}
		}
	}
	return subtle.ConstantTimeCompare([]byte(left), []byte(right)) == 1, nil
}
