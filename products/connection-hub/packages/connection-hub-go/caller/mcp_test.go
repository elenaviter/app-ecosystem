// SPDX-License-Identifier: MIT
// Copyright (c) 2026 Elena Viter

package caller

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"
)

// fakeMCP is a minimal Streamable HTTP MCP server: JSON answers for
// initialize and tools/call, an SSE answer (with a notification first) for
// tools/list, and a session that DELETE ends.
type fakeMCP struct {
	mu        sync.Mutex
	headers   []http.Header
	methods   []string
	deleted   bool
	status    int
	retry     string
	callDelay time.Duration
	metas     []map[string]any // each tools/call's _meta, nil when it sent none
}

func (f *fakeMCP) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	f.mu.Lock()
	f.headers = append(f.headers, r.Header.Clone())
	status, retry, delay := f.status, f.retry, f.callDelay
	f.mu.Unlock()
	if status != 0 {
		if retry != "" {
			w.Header().Set("Retry-After", retry)
		}
		w.WriteHeader(status)
		return
	}
	if r.Method == http.MethodDelete {
		f.mu.Lock()
		f.deleted = r.Header.Get(mcpSessionHeader) == "session-1"
		f.mu.Unlock()
		w.WriteHeader(http.StatusOK)
		return
	}
	var message struct {
		ID     json.RawMessage `json:"id"`
		Method string          `json:"method"`
		Params json.RawMessage `json:"params"`
	}
	body, _ := io.ReadAll(r.Body)
	_ = json.Unmarshal(body, &message)
	f.mu.Lock()
	f.methods = append(f.methods, message.Method)
	f.mu.Unlock()
	reply := func(result any) map[string]any {
		return map[string]any{"jsonrpc": "2.0", "id": message.ID, "result": result}
	}
	switch message.Method {
	case "initialize":
		w.Header().Set(mcpSessionHeader, "session-1")
		writeJSON(w, reply(map[string]any{"protocolVersion": MCPProtocolVersion,
			"capabilities": map[string]any{"tools": map[string]any{"listChanged": true}},
			"serverInfo":   map[string]any{"name": "connection-hub", "version": "9.9"}, "instructions": "be kind"}))
	case "notifications/initialized", "notifications/cancelled":
		w.WriteHeader(http.StatusAccepted)
	case "tools/list":
		w.Header().Set("Content-Type", "text/event-stream")
		flusher := w.(http.Flusher)
		fmt.Fprintf(w, ": keepalive\n\nevent: message\ndata: %s\n\n", `{"jsonrpc":"2.0","method":"notifications/message","params":{"level":"info","data":"hi"}}`)
		fmt.Fprintf(w, "event: message\ndata: %s\n\n", `{"jsonrpc":"2.0","id":"server-1","method":"ping"}`)
		flusher.Flush()
		data, _ := json.Marshal(reply(map[string]any{"tools": []any{
			map[string]any{"name": "echo", "description": "Echo", "inputSchema": map[string]any{"type": "object"}, "annotations": map[string]any{"readOnlyHint": true}},
		}, "nextCursor": "page-2"}))
		fmt.Fprintf(w, "id: 1\nevent: message\ndata: %s\n\n", data)
	case "tools/call":
		if delay > 0 {
			select {
			case <-time.After(delay):
			case <-r.Context().Done():
				return
			}
		}
		var params struct {
			Name      string         `json:"name"`
			Arguments map[string]any `json:"arguments"`
			Meta      map[string]any `json:"_meta"`
		}
		_ = json.Unmarshal(message.Params, &params)
		f.mu.Lock()
		f.metas = append(f.metas, params.Meta)
		f.mu.Unlock()
		if params.Name == "unknown" {
			writeJSON(w, map[string]any{"jsonrpc": "2.0", "id": message.ID, "error": map[string]any{"code": -32602, "message": "Unknown tool"}})
			return
		}
		writeJSON(w, reply(map[string]any{
			"content":           []any{map[string]any{"type": "text", "text": fmt.Sprint(params.Arguments["text"])}, map[string]any{"type": "image", "data": "AA==", "mimeType": "image/png"}},
			"structuredContent": map[string]any{"echo": params.Arguments["text"]},
			"isError":           params.Name == "fails",
		}))
	case "ping":
		writeJSON(w, reply(map[string]any{}))
	default:
		if len(message.ID) == 0 {
			w.WriteHeader(http.StatusAccepted) // a reply to a server request
			return
		}
		writeJSON(w, map[string]any{"jsonrpc": "2.0", "id": message.ID, "error": map[string]any{"code": -32601, "message": "nope"}})
	}
}

func TestRemoteToolsHandshakeListCallClose(t *testing.T) {
	fake := &fakeMCP{}
	server := httptest.NewServer(fake)
	defer server.Close()
	var notifications []string
	var mu sync.Mutex
	ctx := context.Background()
	remote, err := ConnectRemoteTools(ctx, server.URL+"/mcp", NewBearer("tok-123"), WithMessageHandler(func(method string, _ json.RawMessage) {
		mu.Lock()
		notifications = append(notifications, method)
		mu.Unlock()
	}))
	if err != nil {
		t.Fatalf("connect: %v", err)
	}
	if remote.ServerInfo().Name != "connection-hub" || remote.ProtocolVersion() != MCPProtocolVersion || remote.Instructions() != "be kind" {
		t.Fatalf("handshake: %+v %s", remote.ServerInfo(), remote.ProtocolVersion())
	}
	page, err := remote.ListTools(ctx, "")
	if err != nil || len(page.Tools) != 1 || page.Tools[0].Name != "echo" || page.NextCursor != "page-2" {
		t.Fatalf("list: %v %+v", err, page)
	}
	if !strings.Contains(string(page.Tools[0].Raw), "readOnlyHint") {
		t.Fatalf("a tool's raw entry lost a field")
	}
	result, err := remote.CallTool(ctx, "echo", map[string]any{"text": "hello"})
	if err != nil || result.IsError || len(result.Content) != 2 || result.Content[0].Text != "hello" ||
		!strings.Contains(string(result.Content[1].Raw), "image/png") || string(result.StructuredContent) != `{"echo":"hello"}` {
		t.Fatalf("call: %v %+v", err, result)
	}
	withMeta, err := remote.CallToolWithMeta(ctx, "echo", map[string]any{"text": "again"},
		map[string]any{"connection_hub/invocation_id": "inv-1"})
	if err != nil || withMeta.Content[0].Text != "again" {
		t.Fatalf("call with meta: %v %+v", err, withMeta)
	}
	fake.mu.Lock()
	if len(fake.metas) != 2 || fake.metas[0] != nil || fake.metas[1]["connection_hub/invocation_id"] != "inv-1" {
		t.Fatalf("_meta sent only when given: %v", fake.metas)
	}
	fake.mu.Unlock()
	failed, err := remote.CallTool(ctx, "fails", map[string]any{"text": "x"})
	if err != nil || !failed.IsError {
		t.Fatalf("a tool's own failure must be a result: %v", err)
	}
	_, err = remote.CallTool(ctx, "unknown", nil)
	var rpc *RPCError
	if !errors.As(err, &rpc) || rpc.Code != -32602 {
		t.Fatalf("a refused request must be an RPCError: %v", err)
	}
	if err := remote.Close(); err != nil {
		t.Fatal(err)
	}
	if _, err := remote.ListTools(ctx, ""); CodeOf(err) != "mcp_connection_closed" {
		t.Fatalf("after close: %v", err)
	}
	time.Sleep(50 * time.Millisecond) // the ping reply is sent in the background
	fake.mu.Lock()
	defer fake.mu.Unlock()
	if !fake.deleted {
		t.Fatalf("Close did not end the session")
	}
	for index, header := range fake.headers {
		if header.Get("Authorization") != "Bearer tok-123" || header.Get("User-Agent") != ClientName {
			t.Fatalf("request %d headers: %v", index, header)
		}
		if index > 0 && (header.Get(mcpSessionHeader) != "session-1" || header.Get(mcpProtocolHeader) != MCPProtocolVersion) {
			t.Fatalf("request %d lacks the session headers", index)
		}
	}
	if fake.methods[1] != "notifications/initialized" {
		t.Fatalf("methods: %v", fake.methods)
	}
	pinged := false
	for _, method := range fake.methods {
		pinged = pinged || method == ""
	}
	if !pinged {
		t.Fatalf("the server's ping was not answered: %v", fake.methods)
	}
	mu.Lock()
	defer mu.Unlock()
	if len(notifications) != 1 || notifications[0] != "notifications/message" {
		t.Fatalf("notifications: %v", notifications)
	}
}

func TestRemoteToolsConnectErrors(t *testing.T) {
	cases := []struct {
		status int
		retry  string
		code   string
		wait   int
	}{
		{401, "", "mcp_authorization_rejected", -1},
		{403, "", "mcp_authorization_rejected", -1},
		{429, "17", "mcp_rate_limited", 17},
		{503, "4", "mcp_busy", 4},
		{503, "", "mcp_connection_failed", -1},
		{500, "", "mcp_connection_failed", -1},
	}
	for _, c := range cases {
		server := httptest.NewServer(&fakeMCP{status: c.status, retry: c.retry})
		_, err := ConnectRemoteTools(context.Background(), server.URL, NewBearer("tok-secret-value"))
		server.Close()
		e, ok := AsError(err)
		if !ok || e.Code != c.code || e.Kind != KindUpstream || e.HTTPStatus != c.status {
			t.Fatalf("HTTP %d: %#v", c.status, err)
		}
		if c.wait >= 0 && (e.RetryAfterSeconds == nil || *e.RetryAfterSeconds != c.wait) {
			t.Fatalf("HTTP %d: retry after %v", c.status, e.RetryAfterSeconds)
		}
		if strings.Contains(e.Error(), "tok-secret-value") || strings.Contains(fmt.Sprintf("%+v", e), "tok-secret-value") {
			t.Fatalf("the error carries the bearer")
		}
	}
	listener, _ := net.Listen("tcp", "127.0.0.1:0")
	address := listener.Addr().String()
	listener.Close()
	_, err := ConnectRemoteTools(context.Background(), "http://"+address+"/mcp", NewBearer("t"))
	if CodeOf(err) != "mcp_endpoint_unreachable" {
		t.Fatalf("unreachable: %v", err)
	}
	slow := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		select {
		case <-time.After(2 * time.Second):
		case <-r.Context().Done():
		}
	}))
	defer slow.Close()
	_, err = ConnectRemoteTools(context.Background(), slow.URL, NewBearer("t"), WithTimeout(200*time.Millisecond))
	if CodeOf(err) != "mcp_connection_timeout" {
		t.Fatalf("timeout: %v", err)
	}
}

func TestRemoteToolsCancellation(t *testing.T) {
	fake := &fakeMCP{callDelay: 2 * time.Second}
	server := httptest.NewServer(fake)
	defer server.Close()
	remote, err := ConnectRemoteTools(context.Background(), server.URL, NewBearer("t"))
	if err != nil {
		t.Fatal(err)
	}
	defer remote.Close()
	ctx, cancel := context.WithTimeout(context.Background(), 100*time.Millisecond)
	defer cancel()
	started := time.Now()
	_, err = remote.CallTool(ctx, "echo", map[string]any{"text": "x"})
	if !errors.Is(err, context.DeadlineExceeded) || time.Since(started) > time.Second {
		t.Fatalf("cancellation: %v after %s", err, time.Since(started))
	}
	fake.mu.Lock()
	defer fake.mu.Unlock()
	if fake.methods[len(fake.methods)-1] != "notifications/cancelled" {
		t.Fatalf("no cancellation notice: %v", fake.methods)
	}
}

func TestConnectProfileTools(t *testing.T) {
	server := httptest.NewServer(&fakeMCP{})
	defer server.Close()
	backend := NewMemoryBackend()
	services := BuildCallerServices(NewStatePaths(t.TempDir()), WithNativeBackend(backend), withPlatform("linux"))
	ctx := context.Background()
	profile := CallerProfile{Name: "static", Endpoint: server.URL + "/mcp", CredentialRef: "00000000000000000000000000000002",
		AuthType: AuthTypeStaticBearer, CreatedAt: "2026-12-11T10:00:00+00:00", UpdatedAt: "2026-12-11T10:00:00+00:00"}
	if err := services.Profiles.Add(ctx, profile); err != nil {
		t.Fatal(err)
	}
	if err := services.Credentials.Put(ctx, profile.CredentialRef, NewBearer("tok")); err != nil {
		t.Fatal(err)
	}
	remote, err := services.ConnectProfileTools(ctx, "static")
	if err != nil {
		t.Fatal(err)
	}
	defer remote.Close()
	if page, err := remote.ListTools(ctx, ""); err != nil || len(page.Tools) != 1 {
		t.Fatalf("list: %v", err)
	}
}
