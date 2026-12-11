package conformance

import (
	"encoding/json"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestContextReadsProjectFilesFromNamedHost(t *testing.T) {
	w := newLocalWorker(t, true)
	configPath := filepath.Join(w.home, "relay.json")
	raw, err := os.ReadFile(configPath)
	if err != nil {
		t.Fatal(err)
	}
	var config mailObject
	if err := json.Unmarshal(raw, &config); err != nil {
		t.Fatal(err)
	}
	config["host"].(map[string]any)["id"] = "fixture-host"
	config["allowed_roots"] = []string{w.home}
	config["workers"].([]any)[0].(map[string]any)["alias"] = "agent"
	seedMailJSON(t, w.home, "relay.json", config)

	folder := filepath.Join(w.home, "content")
	instructions := filepath.Join(folder, "data", "wiki", "project", "instructions.md")
	if err := os.MkdirAll(filepath.Dir(instructions), 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(instructions, []byte("# Example project instructions\n"), 0600); err != nil {
		t.Fatal(err)
	}
	project := filepath.Join(w.field, ".problem-board", "projects", "mail-example")
	seedMailJSON(t, project, "files.json", mailObject{"files_revision": 1})
	for _, host := range []string{"another-host", "fixture-host"} {
		seedMailJSON(t, project, "knowledge.json", mailObject{
			"location": "host:" + host + ":" + folder, "knowledge_revision": 1,
		})
		context := w.call(0, "context", "--project-ref", mailProject)
		workspace, _ := context["workspace"].(string)
		block, err := os.ReadFile(filepath.Join(workspace, "AGENTS.md"))
		if err != nil {
			t.Fatalf("read workspace instructions: %v, context: %+v", err, context)
		}
		hasInstructions := strings.Contains(string(block), "data/wiki/project/instructions.md")
		waiting := strings.Contains(string(block), "Project context is read only on another-host. If another-host is offline, it must be switched on or connected to the board.")
		if hasInstructions != (host == "fixture-host") || waiting != (host != "fixture-host") {
			t.Fatalf("unexpected context for %s: %s", host, block)
		}
		if host == "another-host" {
			if _, err := os.Stat(filepath.Join(workspace, ".pb", "context", "mail-example")); !os.IsNotExist(err) {
				t.Fatalf("another host must not cache project context: %v", err)
			}
		}
	}
}
