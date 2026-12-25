// SPDX-License-Identifier: MIT
// Copyright (c) 2026 Elena Viter

package caller

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"math"
	"mime"
	"net"
	"net/http"
	"net/mail"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"time"
)

// MCPProtocolVersion is the Streamable HTTP handshake version the Go caller
// negotiates. Connection Hub accepts it alongside the modern version the
// Python SDK prefers.
const MCPProtocolVersion = "2025-11-25"

// ClientName is the MCP client name and User-Agent the Python caller sends.
const ClientName = "connection-hub-cli"

const (
	defaultMCPTimeout     = 120 * time.Second
	mcpConnectTimeout     = 15 * time.Second
	maxMCPRetryAfter      = 7 * 24 * 3600
	maxMCPMessageBytes    = 16 * 1024 * 1024
	mcpSessionHeader      = "Mcp-Session-Id"
	mcpProtocolHeader     = "MCP-Protocol-Version"
	cancelNotifyTimeout   = 2 * time.Second
	closeSessionTimeout   = 5 * time.Second
	jsonRPCVersion        = "2.0"
	methodNotFoundCode    = -32601
	serverRequestPingName = "ping"
)

// Implementation is an MCP peer's name and version.
type Implementation struct {
	Name    string `json:"name"`
	Version string `json:"version"`
	Title   string `json:"title,omitempty"`
}

// Tool is one tool from tools/list. Raw keeps the whole entry.
type Tool struct {
	Name        string          `json:"name"`
	Title       string          `json:"title,omitempty"`
	Description string          `json:"description,omitempty"`
	InputSchema json.RawMessage `json:"inputSchema,omitempty"`
	Raw         json.RawMessage `json:"-"`
}

// ListToolsResult is a tools/list page.
type ListToolsResult struct {
	Tools      []Tool
	NextCursor string
	Raw        json.RawMessage
}

// ContentBlock is one content item of a tool result. Raw keeps the whole block
// (images, resources and annotations included).
type ContentBlock struct {
	Type string          `json:"type"`
	Text string          `json:"text,omitempty"`
	Raw  json.RawMessage `json:"-"`
}

// CallToolResult is a tools/call result, as the server sent it.
type CallToolResult struct {
	Content           []ContentBlock
	StructuredContent json.RawMessage
	IsError           bool
	Raw               json.RawMessage
}

// RPCError is a JSON-RPC error a server answered a request with.
type RPCError struct {
	Code    int             `json:"code"`
	Message string          `json:"message"`
	Data    json.RawMessage `json:"data,omitempty"`
}

func (e *RPCError) Error() string { return fmt.Sprintf("MCP error %d: %s", e.Code, e.Message) }

// MessageHandler receives the server's notifications (progress, log
// messages, list changes) while a request's stream is open.
type MessageHandler func(method string, params json.RawMessage)

// RemoteOption configures ConnectRemoteTools.
type RemoteOption func(*remoteConfig)

type remoteConfig struct {
	timeout        time.Duration
	messageHandler MessageHandler
	httpClient     *http.Client
	clientVersion  string
}

// WithTimeout sets the read timeout (default 120 s, as the Python caller).
func WithTimeout(timeout time.Duration) RemoteOption {
	return func(c *remoteConfig) { c.timeout = timeout }
}

// WithMessageHandler receives the server's notifications.
func WithMessageHandler(handler MessageHandler) RemoteOption {
	return func(c *remoteConfig) { c.messageHandler = handler }
}

// WithHTTPClient replaces the HTTP client (tests). It must not follow redirects.
func WithHTTPClient(client *http.Client) RemoteOption {
	return func(c *remoteConfig) { c.httpClient = client }
}

// RemoteTools is one open Streamable HTTP MCP connection to Connection Hub.
// It is safe for concurrent use. Close ends the server's session.
type RemoteTools struct {
	endpoint        string
	bearer          Bearer
	client          *http.Client
	timeout         time.Duration
	handler         MessageHandler
	clientVersion   string
	nextID          atomic.Int64
	mu              sync.Mutex
	sessionID       string
	protocolVersion string
	serverInfo      Implementation
	capabilities    json.RawMessage
	instructions    string
	closed          bool
}

func newMCPHTTPClient() *http.Client {
	dialer := &net.Dialer{Timeout: mcpConnectTimeout, KeepAlive: 30 * time.Second}
	return &http.Client{
		Transport: &http.Transport{
			Proxy:               nil,
			DialContext:         dialer.DialContext,
			TLSHandshakeTimeout: mcpConnectTimeout,
			ForceAttemptHTTP2:   true,
			MaxIdleConnsPerHost: 8,
			IdleConnTimeout:     90 * time.Second,
		},
		CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse },
	}
}

// ConnectRemoteTools is connect_remote_tools: opens the governed MCP
// connection with bearer and completes the handshake. A failure to connect is
// an *Error of KindUpstream with the Python caller's codes:
// mcp_authorization_rejected, mcp_rate_limited, mcp_busy,
// mcp_connection_timeout, mcp_endpoint_unreachable, mcp_connection_failed;
// HTTPStatus and RetryAfterSeconds are set when the endpoint named them.
func ConnectRemoteTools(ctx context.Context, endpoint string, bearer Bearer, options ...RemoteOption) (*RemoteTools, error) {
	config := remoteConfig{timeout: defaultMCPTimeout, clientVersion: Version}
	for _, option := range options {
		option(&config)
	}
	endpoint = strings.TrimSpace(endpoint)
	if endpoint == "" || bearer.IsZero() || strings.TrimSpace(bearer.value) == "" {
		return nil, upstreamError("mcp_connection_failed", connectionHubMCPMessages["mcp_connection_failed"])
	}
	if config.httpClient == nil {
		config.httpClient = newMCPHTTPClient()
	}
	if config.timeout <= 0 {
		config.timeout = defaultMCPTimeout
	}
	remote := &RemoteTools{
		endpoint: endpoint, bearer: NewBearer(strings.TrimSpace(bearer.value)), client: config.httpClient,
		timeout: config.timeout, handler: config.messageHandler, clientVersion: config.clientVersion,
	}
	if err := remote.initialize(ctx); err != nil {
		remote.Close()
		if ctx.Err() != nil {
			return nil, ctx.Err()
		}
		return nil, connectionHubError(err)
	}
	return remote, nil
}

// ServerInfo is the server's name and version from the handshake.
func (r *RemoteTools) ServerInfo() Implementation { return r.serverInfo }

// ProtocolVersion is the negotiated protocol version.
func (r *RemoteTools) ProtocolVersion() string { return r.protocolVersion }

// ServerCapabilities is the server's capabilities object, as sent.
func (r *RemoteTools) ServerCapabilities() json.RawMessage { return r.capabilities }

// Instructions is the server's instructions text, if any.
func (r *RemoteTools) Instructions() string { return r.instructions }

func (r *RemoteTools) initialize(ctx context.Context) error {
	params := map[string]any{
		"protocolVersion": MCPProtocolVersion,
		"capabilities":    map[string]any{},
		"clientInfo":      map[string]any{"name": ClientName, "version": r.clientVersion},
	}
	raw, err := r.request(ctx, "initialize", params, true)
	if err != nil {
		return err
	}
	var result struct {
		ProtocolVersion string          `json:"protocolVersion"`
		Capabilities    json.RawMessage `json:"capabilities"`
		ServerInfo      Implementation  `json:"serverInfo"`
		Instructions    string          `json:"instructions"`
	}
	if err := json.Unmarshal(raw, &result); err != nil || result.ProtocolVersion == "" {
		return errMalformed
	}
	r.mu.Lock()
	r.protocolVersion = result.ProtocolVersion
	r.mu.Unlock()
	r.serverInfo, r.capabilities, r.instructions = result.ServerInfo, result.Capabilities, result.Instructions
	return r.notify(ctx, "notifications/initialized", nil)
}

var errMalformed = errors.New("the MCP endpoint returned a malformed message")

// ListTools is tools/list; cursor "" asks for the first page.
func (r *RemoteTools) ListTools(ctx context.Context, cursor string) (*ListToolsResult, error) {
	var params any
	if cursor != "" {
		params = map[string]any{"cursor": cursor}
	}
	raw, err := r.request(ctx, "tools/list", params, false)
	if err != nil {
		return nil, err
	}
	var page struct {
		Tools      []json.RawMessage `json:"tools"`
		NextCursor string            `json:"nextCursor"`
	}
	if err := json.Unmarshal(raw, &page); err != nil {
		return nil, errMalformed
	}
	result := &ListToolsResult{NextCursor: page.NextCursor, Raw: raw}
	for _, entry := range page.Tools {
		var tool Tool
		if err := json.Unmarshal(entry, &tool); err != nil {
			return nil, errMalformed
		}
		tool.Raw = entry
		result.Tools = append(result.Tools, tool)
	}
	return result, nil
}

// CallTool is tools/call. A tool's own failure is a result with IsError set,
// as the server sent it; a request the server refused is an *RPCError.
func (r *RemoteTools) CallTool(ctx context.Context, name string, arguments map[string]any) (*CallToolResult, error) {
	return r.CallToolWithMeta(ctx, name, arguments, nil)
}

// CallToolWithMeta is tools/call with the request's _meta, as the Python
// caller's call_tool(meta=...) sends it: Connection Hub's delegated gateway
// reads "connection_hub/invocation_id" there, so a call retried with the same
// id replays its first outcome. An empty meta sends none.
func (r *RemoteTools) CallToolWithMeta(ctx context.Context, name string, arguments, meta map[string]any) (*CallToolResult, error) {
	params := map[string]any{"name": name}
	if arguments != nil {
		params["arguments"] = arguments
	}
	if len(meta) > 0 {
		params["_meta"] = meta
	}
	raw, err := r.request(ctx, "tools/call", params, false)
	if err != nil {
		return nil, err
	}
	var decoded struct {
		Content           []json.RawMessage `json:"content"`
		StructuredContent json.RawMessage   `json:"structuredContent"`
		IsError           bool              `json:"isError"`
	}
	if err := json.Unmarshal(raw, &decoded); err != nil {
		return nil, errMalformed
	}
	result := &CallToolResult{StructuredContent: decoded.StructuredContent, IsError: decoded.IsError, Raw: raw}
	for _, entry := range decoded.Content {
		var block ContentBlock
		if err := json.Unmarshal(entry, &block); err != nil {
			return nil, errMalformed
		}
		block.Raw = entry
		result.Content = append(result.Content, block)
	}
	return result, nil
}

// Close ends the server's session (HTTP DELETE) and releases connections.
func (r *RemoteTools) Close() error {
	r.mu.Lock()
	if r.closed {
		r.mu.Unlock()
		return nil
	}
	r.closed = true
	sessionID, version := r.sessionID, r.protocolVersion
	r.mu.Unlock()
	if sessionID != "" {
		ctx, cancel := context.WithTimeout(context.Background(), closeSessionTimeout)
		defer cancel()
		if request, err := http.NewRequestWithContext(ctx, http.MethodDelete, r.endpoint, nil); err == nil {
			r.headers(request, sessionID, version)
			if response, err := r.client.Do(request); err == nil {
				_, _ = io.Copy(io.Discard, io.LimitReader(response.Body, 64*1024))
				response.Body.Close()
			}
		}
	}
	r.client.CloseIdleConnections()
	return nil
}

func (r *RemoteTools) headers(request *http.Request, sessionID, version string) {
	r.bearer.Authorize(request)
	request.Header.Set("User-Agent", ClientName)
	request.Header.Set("Accept", "application/json, text/event-stream")
	if sessionID != "" {
		request.Header.Set(mcpSessionHeader, sessionID)
	}
	if version != "" {
		request.Header.Set(mcpProtocolHeader, version)
	}
}

// httpStatusError is a non-2xx answer: its status and Retry-After only.
type httpStatusError struct {
	status     int
	retryAfter string
}

func (e *httpStatusError) Error() string {
	return "the MCP endpoint answered HTTP " + strconv.Itoa(e.status)
}

type idleTimeout struct{}

func (idleTimeout) Error() string   { return "the MCP endpoint did not respond before the read timeout" }
func (idleTimeout) Timeout() bool   { return true }
func (idleTimeout) Temporary() bool { return true }

func (r *RemoteTools) notify(ctx context.Context, method string, params any) error {
	message := map[string]any{"jsonrpc": jsonRPCVersion, "method": method}
	if params != nil {
		message["params"] = params
	}
	_, err := r.post(ctx, message, nil)
	return err
}

// request sends one JSON-RPC request and waits for its response.
func (r *RemoteTools) request(ctx context.Context, method string, params any, handshake bool) (json.RawMessage, error) {
	r.mu.Lock()
	closed := r.closed
	r.mu.Unlock()
	if closed && !handshake {
		return nil, upstreamError("mcp_connection_closed", "The Connection Hub MCP connection is closed.")
	}
	id := r.nextID.Add(1) - 1
	message := map[string]any{"jsonrpc": jsonRPCVersion, "id": id, "method": method}
	if params != nil {
		message["params"] = params
	}
	raw, err := r.post(ctx, message, &id)
	if err != nil && ctx.Err() != nil && !handshake {
		r.sendCancelled(id)
		return nil, ctx.Err()
	}
	if err != nil && !handshake {
		return nil, mcpRequestFailure(err)
	}
	return raw, err
}

func (r *RemoteTools) sendCancelled(id int64) {
	ctx, cancel := context.WithTimeout(context.Background(), cancelNotifyTimeout)
	defer cancel()
	_ = r.notify(ctx, "notifications/cancelled", map[string]any{"requestId": id, "reason": "cancelled by the caller"})
}

// mcpRequestFailure classifies a failed request after the handshake.
func mcpRequestFailure(err error) error {
	var rpc *RPCError
	if errors.As(err, &rpc) {
		return err
	}
	if _, ok := AsError(err); ok {
		return err
	}
	mapped := safeConnectionError(err)
	result := upstreamError(mapped.Code, mapped.Message)
	result.HTTPStatus, result.RetryAfterSeconds, result.Details = mapped.HTTPStatus, mapped.RetryAfterSeconds, mapped.Details
	return result.withCause(err)
}

type rpcEnvelope struct {
	JSONRPC string          `json:"jsonrpc"`
	ID      json.RawMessage `json:"id"`
	Method  string          `json:"method"`
	Params  json.RawMessage `json:"params"`
	Result  json.RawMessage `json:"result"`
	Error   *RPCError       `json:"error"`
}

// post sends one message; when id is set it reads the response to that id,
// from a JSON body or an SSE stream.
func (r *RemoteTools) post(ctx context.Context, message map[string]any, id *int64) (json.RawMessage, error) {
	body, err := json.Marshal(message)
	if err != nil {
		return nil, err
	}
	requestCtx, cancel := context.WithCancelCause(ctx)
	defer cancel(nil)
	request, err := http.NewRequestWithContext(requestCtx, http.MethodPost, r.endpoint, bytes.NewReader(body))
	if err != nil {
		return nil, err
	}
	r.mu.Lock()
	sessionID, version := r.sessionID, r.protocolVersion
	r.mu.Unlock()
	r.headers(request, sessionID, version)
	request.Header.Set("Content-Type", "application/json")
	timer := time.AfterFunc(r.timeout, func() { cancel(idleTimeout{}) })
	defer timer.Stop()
	response, err := r.client.Do(request)
	if err != nil {
		if cause := context.Cause(requestCtx); errors.As(cause, new(idleTimeout)) {
			return nil, idleTimeout{}
		}
		return nil, err
	}
	defer response.Body.Close()
	if id != nil && message["method"] == "initialize" {
		if value := response.Header.Get(mcpSessionHeader); value != "" {
			r.mu.Lock()
			r.sessionID = value
			r.mu.Unlock()
		}
	}
	if response.StatusCode < 200 || response.StatusCode > 299 {
		_, _ = io.Copy(io.Discard, io.LimitReader(response.Body, 64*1024))
		return nil, &httpStatusError{status: response.StatusCode, retryAfter: response.Header.Get("Retry-After")}
	}
	if id == nil {
		return nil, nil
	}
	reader := &idleReader{reader: response.Body, timer: timer, timeout: r.timeout}
	mediaType, _, _ := mime.ParseMediaType(response.Header.Get("Content-Type"))
	var raw json.RawMessage
	switch mediaType {
	case "text/event-stream":
		raw, err = r.readStream(ctx, reader, *id)
	case "application/json":
		raw, err = r.readJSON(reader, *id)
	default:
		return nil, errMalformed
	}
	if err != nil {
		if cause := context.Cause(requestCtx); errors.As(cause, new(idleTimeout)) {
			return nil, idleTimeout{}
		}
	}
	return raw, err
}

type idleReader struct {
	reader  io.Reader
	timer   *time.Timer
	timeout time.Duration
}

func (r *idleReader) Read(buffer []byte) (int, error) {
	count, err := r.reader.Read(buffer)
	if count > 0 {
		r.timer.Reset(r.timeout)
	}
	return count, err
}

func matchesID(raw json.RawMessage, id int64) bool {
	var number json.Number
	if json.Unmarshal(raw, &number) == nil {
		parsed, err := number.Int64()
		return err == nil && parsed == id
	}
	return false
}

func (r *RemoteTools) readJSON(reader io.Reader, id int64) (json.RawMessage, error) {
	data, err := io.ReadAll(io.LimitReader(reader, maxMCPMessageBytes+1))
	if err != nil {
		return nil, err
	}
	if len(data) > maxMCPMessageBytes {
		return nil, errMalformed
	}
	trimmed := bytes.TrimSpace(data)
	var messages []rpcEnvelope
	if len(trimmed) > 0 && trimmed[0] == '[' {
		if err := json.Unmarshal(trimmed, &messages); err != nil {
			return nil, errMalformed
		}
	} else {
		var single rpcEnvelope
		if err := json.Unmarshal(trimmed, &single); err != nil {
			return nil, errMalformed
		}
		messages = []rpcEnvelope{single}
	}
	for _, envelope := range messages {
		if done, raw, err := r.dispatch(context.Background(), envelope, id); done {
			return raw, err
		}
	}
	return nil, errMalformed
}

func (r *RemoteTools) readStream(ctx context.Context, reader io.Reader, id int64) (json.RawMessage, error) {
	scanner := bufio.NewScanner(reader)
	scanner.Buffer(make([]byte, 64*1024), maxMCPMessageBytes)
	var data strings.Builder
	event := ""
	flush := func() (bool, json.RawMessage, error) {
		defer func() { data.Reset(); event = "" }()
		if data.Len() == 0 || (event != "" && event != "message") {
			return false, nil, nil
		}
		var envelope rpcEnvelope
		if err := json.Unmarshal([]byte(data.String()), &envelope); err != nil {
			return false, nil, nil
		}
		return r.dispatch(ctx, envelope, id)
	}
	for scanner.Scan() {
		line := strings.TrimSuffix(scanner.Text(), "\r")
		if line == "" {
			if done, raw, err := flush(); done {
				return raw, err
			}
			continue
		}
		if strings.HasPrefix(line, ":") {
			continue
		}
		field, value, _ := strings.Cut(line, ":")
		value = strings.TrimPrefix(value, " ")
		switch field {
		case "data":
			if data.Len() > 0 {
				data.WriteByte('\n')
			}
			data.WriteString(value)
		case "event":
			event = value
		}
	}
	if done, raw, err := flush(); done {
		return raw, err
	}
	if err := scanner.Err(); err != nil {
		return nil, err
	}
	return nil, io.ErrUnexpectedEOF
}

// dispatch handles one incoming message: the response to id ends the read;
// notifications go to the handler; a server request is answered.
func (r *RemoteTools) dispatch(ctx context.Context, envelope rpcEnvelope, id int64) (bool, json.RawMessage, error) {
	if envelope.Method == "" {
		if !matchesID(envelope.ID, id) {
			return false, nil, nil
		}
		if envelope.Error != nil {
			return true, nil, envelope.Error
		}
		if envelope.Result == nil {
			return true, nil, errMalformed
		}
		return true, envelope.Result, nil
	}
	if len(envelope.ID) == 0 || string(envelope.ID) == "null" {
		if r.handler != nil {
			r.handler(envelope.Method, envelope.Params)
		}
		return false, nil, nil
	}
	reply := map[string]any{"jsonrpc": jsonRPCVersion, "id": envelope.ID}
	if envelope.Method == serverRequestPingName {
		reply["result"] = map[string]any{}
	} else {
		reply["error"] = map[string]any{"code": methodNotFoundCode, "message": "Method not found"}
	}
	go func() {
		replyCtx, cancel := context.WithTimeout(context.WithoutCancel(ctx), cancelNotifyTimeout)
		defer cancel()
		_, _ = r.post(replyCtx, reply, nil)
	}()
	return false, nil, nil
}

// mcpRetryAfterSeconds is app_foundation.mcp._retry_after_seconds: up to nine
// ASCII digits, or an HTTP date rounded up, at most a week; otherwise nil.
func mcpRetryAfterSeconds(value string, now time.Time) *int {
	text := pyStrip(value)
	if text == "" {
		return nil
	}
	var seconds int
	if len(text) <= 9 && isASCIIDigits(text) {
		seconds, _ = strconv.Atoi(text)
	} else {
		when, err := mail.ParseDate(text)
		if err != nil {
			return nil
		}
		delta := float64(when.UnixNano())/1e9 - float64(now.UnixNano())/1e9 + 0.999
		if math.IsInf(delta, 0) || math.IsNaN(delta) {
			return nil
		}
		seconds = int(delta)
		if seconds < 0 {
			seconds = 0
		}
	}
	if seconds > maxMCPRetryAfter {
		return nil
	}
	return &seconds
}

func isASCIIDigits(value string) bool {
	if value == "" {
		return false
	}
	for index := 0; index < len(value); index++ {
		if value[index] < '0' || value[index] > '9' {
			return false
		}
	}
	return true
}

// safeConnectionError is app_foundation.mcp._safe_connection_error.
func safeConnectionError(err error) *Error {
	var status *httpStatusError
	if errors.As(err, &status) {
		switch {
		case status.status == 401 || status.status == 403:
			return upstreamError("mcp_authorization_rejected",
				"The remote MCP endpoint rejected the supplied authorization.").withStatus(status.status)
		case status.status == 429:
			wait := mcpRetryAfterSeconds(status.retryAfter, time.Now())
			details := map[string]any{"status": 429}
			message := "The remote MCP endpoint is rate-limiting this caller."
			if wait != nil {
				details["retry_after_seconds"] = *wait
				message = fmt.Sprintf("The remote MCP endpoint is rate-limiting this caller; it asked to wait %d s.", *wait)
			}
			result := upstreamError("mcp_rate_limited", message).withStatus(429)
			result.Details, result.RetryAfterSeconds = details, wait
			return result
		case status.status == 503:
			if wait := mcpRetryAfterSeconds(status.retryAfter, time.Now()); wait != nil {
				result := upstreamError("mcp_busy", fmt.Sprintf("The remote MCP endpoint is busy; it asked to wait %d s.", *wait)).withStatus(503)
				result.Details = map[string]any{"status": 503, "retry_after_seconds": *wait}
				result.RetryAfterSeconds = wait
				return result
			}
		}
		return upstreamError("mcp_connection_failed",
			"The remote MCP endpoint rejected or could not complete the MCP connection.").withStatus(status.status)
	}
	var timeout interface{ Timeout() bool }
	if errors.As(err, &timeout) && timeout.Timeout() || errors.Is(err, context.DeadlineExceeded) {
		return upstreamError("mcp_connection_timeout", "The remote MCP endpoint did not respond before the connection timeout.")
	}
	var opErr *net.OpError
	if errors.As(err, &opErr) && opErr.Op == "dial" {
		return upstreamError("mcp_endpoint_unreachable", "The remote MCP endpoint could not be reached.")
	}
	return upstreamError("mcp_connection_failed", "The remote MCP endpoint rejected or could not complete the MCP connection.")
}

var connectionHubMCPMessages = map[string]string{
	"mcp_connection_timeout":     "The Connection Hub MCP endpoint did not respond before the connection timeout.",
	"mcp_endpoint_unreachable":   "The Connection Hub MCP endpoint could not be reached.",
	"mcp_connection_failed":      "The Connection Hub MCP endpoint rejected or could not complete the MCP connection.",
	"mcp_authorization_rejected": "The Connection Hub MCP endpoint rejected the selected caller profile.",
}

// connectionHubError is remote_mcp._connection_hub_error over a handshake failure.
func connectionHubError(err error) *Error {
	var rpc *RPCError
	var mapped *Error
	if errors.As(err, &rpc) || errors.Is(err, errMalformed) {
		mapped = upstreamError("mcp_connection_failed", "")
	} else {
		mapped = safeConnectionError(err)
	}
	message, ok := connectionHubMCPMessages[mapped.Code]
	if !ok {
		message = "The Connection Hub MCP connection failed."
		if mapped.Code == "mcp_rate_limited" || mapped.Code == "mcp_busy" {
			message = mapped.Message
		}
	}
	result := upstreamError(mapped.Code, message)
	result.HTTPStatus, result.RetryAfterSeconds = mapped.HTTPStatus, mapped.RetryAfterSeconds
	if len(mapped.Details) > 0 {
		result.Details = mapped.Details
	}
	return result.withCause(err)
}
