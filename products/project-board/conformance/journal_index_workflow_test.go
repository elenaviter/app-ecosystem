package conformance

import (
	"path/filepath"
	"testing"
)

func TestJournalIndexWorkflowRefusals(t *testing.T) {
	w := newLocalWorker(t, true)
	ledger := filepath.Join(w.field, ".problem-board", "operations", "journal-index", "-", "pending")
	const operation = "op_fixture"
	seedMailJSON(t, ledger, operation+".json", mailObject{
		"schema": "problem-board.local-operation.v1", "operation_id": operation,
		"kind": "journal-index", "state": "active",
		"request": mailObject{"project_id": "another-project"},
	})
	for _, tc := range []struct {
		command string
		args    []string
		code    string
	}{
		{"journal-index-status", []string{"--project-ref", mailProject, "--operation-id", operation}, "field_operation_project_mismatch"},
		{"journal-index-status", []string{"--project-ref", mailProject, "--outbox-id", "fixture"}, "journal_operation_source_required"},
		{"journal-index-resume", []string{"--operation-id", "missing"}, "field_record_not_found"},
		{"journal-index", []string{"--project-ref", mailProject}, "journal_repository_ref_required"},
	} {
		t.Run(tc.code, func(t *testing.T) {
			got := w.call(1, tc.command, tc.args...)
			if got["code"] != tc.code {
				t.Fatalf("%s: got %+v, want %s", tc.command, got, tc.code)
			}
		})
	}
}
