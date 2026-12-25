// SPDX-License-Identifier: MIT
// Copyright (c) 2026 Elena Viter

package caller

import (
	"context"
	"os"
	"strings"
	"testing"
)

// TestLivePythonMCPServer runs against the Python MCP SDK server in
// ../conformance/live_mcp_server.py; it is skipped unless that server's URL
// and test bearer are given.
func TestLivePythonMCPServer(t *testing.T) {
	endpoint := os.Getenv("CONNECTION_HUB_GO_LIVE_MCP_URL")
	bearer := os.Getenv("CONNECTION_HUB_GO_LIVE_BEARER")
	if endpoint == "" || bearer == "" {
		t.Skip("set CONNECTION_HUB_GO_LIVE_MCP_URL and CONNECTION_HUB_GO_LIVE_BEARER to run against live_mcp_server.py")
	}
	ctx := context.Background()
	if _, err := ConnectRemoteTools(ctx, endpoint, NewBearer("wrong-"+bearer)); CodeOf(err) != "mcp_authorization_rejected" {
		t.Fatalf("a wrong bearer: %v", err)
	}
	remote, err := ConnectRemoteTools(ctx, endpoint, NewBearer(bearer))
	if err != nil {
		t.Fatalf("connect: %v", err)
	}
	defer remote.Close()
	if remote.ServerInfo().Name != "go-interop" {
		t.Fatalf("server info: %+v (protocol %s)", remote.ServerInfo(), remote.ProtocolVersion())
	}
	page, err := remote.ListTools(ctx, "")
	if err != nil || len(page.Tools) != 2 {
		t.Fatalf("list: %v %+v", err, page)
	}
	result, err := remote.CallTool(ctx, "echo", map[string]any{"text": "héllo"})
	if err != nil || result.IsError || len(result.Content) == 0 || !strings.Contains(result.Content[0].Text, "héllo") {
		t.Fatalf("call: %v %+v", err, result)
	}
	failed, err := remote.CallTool(ctx, "fails", map[string]any{"text": "x"})
	if err != nil || !failed.IsError {
		t.Fatalf("failing tool: %v %+v", err, failed)
	}
	t.Logf("protocol %s, %d tools, echo -> %s", remote.ProtocolVersion(), len(page.Tools), result.Content[0].Text)
}
