// SPDX-License-Identifier: MIT
// Copyright (c) 2026 Elena Viter

package caller

// Small, exact equivalents of the Python behaviours the caller's file formats
// and validation depend on: str.strip, len in code points, str() of a JSON
// value, json.dumps with sort_keys and ensure_ascii, and urllib.parse.urlsplit.
// The conformance fixtures (testdata/) are generated from the Python caller and
// pin each of them.

import (
	"bytes"
	"encoding/json"
	"fmt"
	"io"
	"net"
	"regexp"
	"sort"
	"strconv"
	"strings"
	"unicode"
	"unicode/utf8"
)

// pyIsSpace is str.isspace for one character.
func pyIsSpace(r rune) bool {
	if r >= 0x1c && r <= 0x1f {
		return true
	}
	return unicode.IsSpace(r)
}

// pyStrip is str.strip() with no argument.
func pyStrip(value string) string {
	return strings.TrimFunc(value, pyIsSpace)
}

// runeLen is len(str) in Python: code points, not bytes.
func runeLen(value string) int { return utf8.RuneCountInString(value) }

// pyStr is str(value) for a value decoded from JSON (UseNumber).
func pyStr(value any) string {
	switch typed := value.(type) {
	case nil:
		return "None"
	case string:
		return typed
	case bool:
		if typed {
			return "True"
		}
		return "False"
	case json.Number:
		if _, err := strconv.ParseInt(string(typed), 10, 64); err == nil {
			return string(typed)
		}
		if f, err := typed.Float64(); err == nil {
			return strconv.FormatFloat(f, 'g', -1, 64)
		}
		return string(typed)
	default:
		encoded, _ := pyJSONCompact(value)
		return string(encoded)
	}
}

// pyTruthy is Python truthiness for a value decoded from JSON.
func pyTruthy(value any) bool {
	switch typed := value.(type) {
	case nil:
		return false
	case string:
		return typed != ""
	case bool:
		return typed
	case json.Number:
		f, err := typed.Float64()
		return err != nil || f != 0
	case map[string]any:
		return len(typed) > 0
	case []any:
		return len(typed) > 0
	default:
		return true
	}
}

// decodeJSON decodes with numbers kept exact, as Python's json does for ints.
func decodeJSON(data []byte) (any, error) {
	decoder := json.NewDecoder(bytes.NewReader(data))
	decoder.UseNumber()
	var value any
	if err := decoder.Decode(&value); err != nil {
		return nil, err
	}
	// json.loads refuses anything but whitespace after the value ("Extra
	// data"). decoder.More() is false before a stray "}" or "]", so read one
	// more token: only io.EOF means the document ended.
	if _, err := decoder.Token(); err != io.EOF {
		return nil, fmt.Errorf("trailing data")
	}
	return value, nil
}

// pyJSONIndent is json.dumps(value, indent=2, sort_keys=True), ensure_ascii on.
func pyJSONIndent(value any) ([]byte, error) {
	var buf bytes.Buffer
	if err := writePyJSON(&buf, value, "  ", 0, ", ", ": "); err != nil {
		return nil, err
	}
	return buf.Bytes(), nil
}

// pyJSONCompact is json.dumps(value, sort_keys=True, separators=(",", ":")),
// ensure_ascii on.
func pyJSONCompact(value any) ([]byte, error) {
	var buf bytes.Buffer
	if err := writePyJSON(&buf, value, "", 0, ",", ":"); err != nil {
		return nil, err
	}
	return buf.Bytes(), nil
}

func writePyJSON(buf *bytes.Buffer, value any, indent string, level int, itemSep, keySep string) error {
	newline := func(depth int) {
		if indent != "" {
			buf.WriteByte('\n')
			buf.WriteString(strings.Repeat(indent, depth))
		}
	}
	separator := itemSep
	if indent != "" {
		separator = strings.TrimRight(itemSep, " ")
	}
	switch typed := value.(type) {
	case nil:
		buf.WriteString("null")
	case bool:
		if typed {
			buf.WriteString("true")
		} else {
			buf.WriteString("false")
		}
	case string:
		writePyJSONString(buf, typed)
	case json.Number:
		buf.WriteString(string(typed))
	case int:
		buf.WriteString(strconv.Itoa(typed))
	case int64:
		buf.WriteString(strconv.FormatInt(typed, 10))
	case map[string]any:
		if len(typed) == 0 {
			buf.WriteString("{}")
			return nil
		}
		keys := make([]string, 0, len(typed))
		for key := range typed {
			keys = append(keys, key)
		}
		sort.Strings(keys)
		buf.WriteByte('{')
		for index, key := range keys {
			if index > 0 {
				buf.WriteString(separator)
			}
			newline(level + 1)
			writePyJSONString(buf, key)
			buf.WriteString(keySep)
			if err := writePyJSON(buf, typed[key], indent, level+1, itemSep, keySep); err != nil {
				return err
			}
		}
		newline(level)
		buf.WriteByte('}')
	case []any:
		if len(typed) == 0 {
			buf.WriteString("[]")
			return nil
		}
		buf.WriteByte('[')
		for index, item := range typed {
			if index > 0 {
				buf.WriteString(separator)
			}
			newline(level + 1)
			if err := writePyJSON(buf, item, indent, level+1, itemSep, keySep); err != nil {
				return err
			}
		}
		newline(level)
		buf.WriteByte(']')
	default:
		return fmt.Errorf("unsupported JSON value %T", value)
	}
	return nil
}

// writePyJSONString escapes like json.dumps with ensure_ascii=True. Python sorts
// keys by code point; sort.Strings sorts UTF-8 bytes, which orders identically.
func writePyJSONString(buf *bytes.Buffer, value string) {
	buf.WriteByte('"')
	for _, r := range value {
		switch r {
		case '"':
			buf.WriteString(`\"`)
		case '\\':
			buf.WriteString(`\\`)
		case '\n':
			buf.WriteString(`\n`)
		case '\r':
			buf.WriteString(`\r`)
		case '\t':
			buf.WriteString(`\t`)
		case '\b':
			buf.WriteString(`\b`)
		case '\f':
			buf.WriteString(`\f`)
		default:
			switch {
			case r < 0x20:
				fmt.Fprintf(buf, `\u%04x`, r)
			case r < 0x7f || r == 0x7f:
				buf.WriteRune(r)
			case r <= 0xffff:
				fmt.Fprintf(buf, `\u%04x`, r)
			default:
				shifted := r - 0x10000
				fmt.Fprintf(buf, `\u%04x\u%04x`, 0xd800+(shifted>>10), 0xdc00+(shifted&0x3ff))
			}
		}
	}
	buf.WriteByte('"')
}

// splitURL is the result of urllib.parse.urlsplit.
type splitURL struct {
	Scheme, Netloc, Path, Query, Fragment string
}

var ipvFuture = regexp.MustCompile(`\Av[a-fA-F0-9]+\..+\z`)

const schemeChars = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789+-."

// urlsplit ports CPython 3.12's urllib.parse.urlsplit (allow_fragments=True).
// It returns an error where urlsplit raises ValueError.
func urlsplit(raw string) (splitURL, error) {
	url := strings.TrimLeftFunc(raw, func(r rune) bool { return r <= ' ' })
	url = strings.NewReplacer("\t", "", "\r", "", "\n", "").Replace(url)
	var result splitURL
	if index := strings.IndexByte(url, ':'); index > 0 && isASCIILetter(url[0]) {
		valid := true
		for i := 0; i < index; i++ {
			if !strings.ContainsRune(schemeChars, rune(url[i])) {
				valid = false
				break
			}
		}
		if valid {
			result.Scheme = strings.ToLower(url[:index])
			url = url[index+1:]
		}
	}
	if strings.HasPrefix(url, "//") {
		end := len(url)
		for _, c := range "/?#" {
			if position := strings.IndexRune(url[2:], c); position >= 0 && position+2 < end {
				end = position + 2
			}
		}
		result.Netloc = url[2:end]
		url = url[end:]
		open := strings.Contains(result.Netloc, "[")
		closed := strings.Contains(result.Netloc, "]")
		if open != closed {
			return splitURL{}, fmt.Errorf("Invalid IPv6 URL")
		}
		if open && closed {
			bracketed := result.Netloc[strings.Index(result.Netloc, "[")+1:]
			if position := strings.Index(bracketed, "]"); position >= 0 {
				bracketed = bracketed[:position]
			}
			if err := checkBracketedHost(bracketed); err != nil {
				return splitURL{}, err
			}
		}
	}
	if position := strings.IndexByte(url, '#'); position >= 0 {
		result.Fragment = url[position+1:]
		url = url[:position]
	}
	if position := strings.IndexByte(url, '?'); position >= 0 {
		result.Query = url[position+1:]
		url = url[:position]
	}
	result.Path = url
	return result, nil
}

func checkBracketedHost(host string) error {
	if strings.HasPrefix(host, "v") {
		if !ipvFuture.MatchString(host) {
			return fmt.Errorf("IPvFuture address is invalid")
		}
		return nil
	}
	address := host
	if position := strings.IndexByte(address, '%'); position >= 0 {
		address = address[:position]
	}
	parsed := net.ParseIP(address)
	if parsed == nil || parsed.To4() != nil && !strings.Contains(address, ":") {
		return fmt.Errorf("%q does not appear to be an IPv6 address", host)
	}
	return nil
}

func isASCIILetter(c byte) bool { return (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') }

func (u splitURL) userinfo() (string, bool) {
	if position := strings.LastIndexByte(u.Netloc, '@'); position >= 0 {
		return u.Netloc[:position], true
	}
	return "", false
}

func (u splitURL) hostinfo() (host string, port string, hasPort bool) {
	netloc := u.Netloc
	if position := strings.LastIndexByte(netloc, '@'); position >= 0 {
		netloc = netloc[position+1:]
	}
	if strings.Contains(netloc, "[") {
		rest := netloc[strings.Index(netloc, "[")+1:]
		position := strings.Index(rest, "]")
		if position < 0 {
			return rest, "", false
		}
		host = rest[:position]
		after := rest[position+1:]
		if colon := strings.IndexByte(after, ':'); colon >= 0 {
			return host, after[colon+1:], true
		}
		return host, "", false
	}
	if position := strings.IndexByte(netloc, ':'); position >= 0 {
		return netloc[:position], netloc[position+1:], true
	}
	return netloc, "", false
}

// Hostname is SplitResult.hostname: lowercased, "" for None.
func (u splitURL) Hostname() string {
	host, _, _ := u.hostinfo()
	return strings.ToLower(host)
}

// HasUserinfo reports whether username (and so password) is not None.
func (u splitURL) HasUserinfo() bool {
	_, ok := u.userinfo()
	return ok
}

// HasPassword reports whether password is not None.
func (u splitURL) HasPassword() bool {
	info, ok := u.userinfo()
	return ok && strings.Contains(info, ":")
}

// CheckPort is reading SplitResult.port, which raises ValueError when invalid.
func (u splitURL) CheckPort() error {
	_, port, _ := u.hostinfo()
	if port == "" {
		return nil
	}
	for _, r := range port {
		if r < '0' || r > '9' {
			return fmt.Errorf("Port could not be cast to integer value")
		}
	}
	value, err := strconv.Atoi(port)
	if err != nil || value < 0 || value > 65535 {
		return fmt.Errorf("Port out of range 0-65535")
	}
	return nil
}

// urlunsplit ports urllib.parse.urlunsplit for the shapes the caller builds.
func urlunsplit(parts splitURL) string {
	url := parts.Path
	if parts.Netloc != "" || (parts.Scheme != "" && usesNetloc(parts.Scheme) && !strings.HasPrefix(url, "//")) {
		if url != "" && !strings.HasPrefix(url, "/") {
			url = "/" + url
		}
		url = "//" + parts.Netloc + url
	}
	if parts.Scheme != "" {
		url = parts.Scheme + ":" + url
	}
	if parts.Query != "" {
		url += "?" + parts.Query
	}
	if parts.Fragment != "" {
		url += "#" + parts.Fragment
	}
	return url
}

func usesNetloc(scheme string) bool {
	switch scheme {
	case "", "ftp", "http", "gopher", "nntp", "telnet", "imap", "wais", "file", "mms", "https", "shttp",
		"snews", "prospero", "rtsp", "rtsps", "rtspu", "rsync", "svn", "svn+ssh", "sftp", "nfs", "git", "git+ssh",
		"ws", "wss", "itms-services":
		return true
	}
	return false
}

// isLoopbackHost is _is_loopback / _is_loopback_host.
func isLoopbackHost(hostname string) bool {
	lowered := strings.ToLower(strings.TrimRight(hostname, "."))
	if lowered == "localhost" || strings.HasSuffix(lowered, ".localhost") {
		return true
	}
	if ip := parsePyIP(lowered); ip != nil {
		// An IPv4-mapped 127.x address is loopback, as in current CPython
		// patch releases (3.11.18, 3.12.4 and later); 3.12.3 said it was not.
		return ip.IsLoopback()
	}
	return false
}

// parsePyIP is ipaddress.ip_address for a host string, nil when it is not one.
// Python refuses IPv4 octets with leading zeros, and Go does too.
func parsePyIP(value string) net.IP {
	address := value
	if position := strings.IndexByte(address, '%'); position >= 0 && strings.Contains(address, ":") {
		address = address[:position]
	}
	return net.ParseIP(address)
}
