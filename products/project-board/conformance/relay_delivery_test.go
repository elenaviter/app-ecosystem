package conformance

import (
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"os"
	"testing"
)

const deliveredFileRef = "pbfile:conformance-delivery/brief.txt"

// deliveredControl is a request the board delivers with one file behind a
// signed link, declaring the file's size and the checksum recorded at receipt.
func deliveredControl(t *testing.T, command, recipient, link string, size int, digest string) map[string]any {
	t.Helper()
	payload := map[string]any{
		"body": "see the file",
		"attachments": []any{map[string]any{
			"file_ref": deliveredFileRef, "filename": "brief.txt", "mime": "text/plain",
			"size": size, "sha256": digest, "download_url": link,
		}},
	}
	return map[string]any{
		"ref": command, "kind": "request", "project_ref": mailProject, "recipient": recipient,
		"subject": "conformance delivery", "payload": payload,
		"payload_hash": controlHash(t, payload), "created_at": "2026-12-11T00:00:00Z",
	}
}

func sha256Hex(data []byte) string {
	sum := sha256.Sum256(data)
	return hex.EncodeToString(sum[:])
}

// A file the board delivers with a mail lands in the worker's mailbox before
// the mail does: the relay fetches it from its signed link, the leased mail
// names it (file_ref, size, checksum, the command that reads it) and never the
// link, and attachment-read returns its verified bytes; a same-size edit to the
// landed file is refused as an integrity mismatch.
func TestRelayFetchesADeliveredFileIntoTheMailbox(t *testing.T) {
	fixture, worker, answers := mailReadyRelay(t)
	content := []byte("conformance delivered file\n")
	link := fixture.board.offer("brief.txt", content)
	const command = "work:control:20261211T000000000000Z:command_delivery:conformance-delivery"
	answers["control.pull"] = map[string]any{
		"lease_id": "conformance-delivery-lease",
		"items":    []any{deliveredControl(t, command, worker.name, link, len(content), sha256Hex(content))},
	}
	answers["control.acknowledge"] = map[string]any{"state": "acknowledged"}
	fixture.board.bus.answer(answers)
	if out, err := fixture.relayOnce(t); err != nil {
		t.Fatalf("relay: %v\n%s", err, out)
	}
	// The fixture answers every pull of the cycle with the same control, so the
	// count is at least one; the mail is still delivered once (below).
	if fetched := fixture.board.fetches("brief.txt"); fetched < 1 {
		t.Fatalf("the relay should fetch the delivered file from its link, fetched %d", fetched)
	}

	out, err := fixture.run(t, fixture.bin, workerArgs(fixture, "worker", "receive")...)
	if err != nil {
		t.Fatalf("receive: %v\n%s", err, out)
	}
	reply := readEnvelope(t, out)
	items, _ := reply.Result["items"].([]any)
	if !reply.OK || len(items) != 1 {
		t.Fatalf("receive should lease the delivered mail, got %s", lastJSON(out))
	}
	message, _ := items[0].(map[string]any)["message"].(map[string]any)
	files, _ := message["attachments"].([]any)
	if len(files) != 1 {
		t.Fatalf("the leased mail should name its one file, got %v", message["attachments"])
	}
	file, _ := files[0].(map[string]any)
	if file["file_ref"] != deliveredFileRef || file["filename"] != "brief.txt" ||
		file["size"] != float64(len(content)) || file["sha256"] != sha256Hex(content) {
		t.Errorf("the leased mail names the file as the board declared it, got %v", file)
	}
	if _, ok := file["read_command"]; !ok {
		t.Errorf("the leased mail names the command that reads the file, got %v", file)
	}
	if containsText(lastJSON(out), link) {
		t.Errorf("the leased mail must not carry the file's signed link")
	}
	lease, _ := message["lease"].(map[string]any)
	messageRef, _ := message["message_ref"].(string)
	leaseID, _ := lease["lease_id"].(string)

	read := append(workerArgs(fixture, "worker", "attachment-read"), "--project-ref", mailProject,
		"--message-ref", messageRef, "--lease-id", leaseID, "--file-ref", deliveredFileRef)
	out, err = fixture.run(t, fixture.bin, read...)
	if err != nil {
		t.Fatalf("attachment-read: %v\n%s", err, out)
	}
	attachment, _ := readEnvelope(t, out).Result["attachment"].(map[string]any)
	landed, _ := attachment["local_path"].(string)
	body, readErr := os.ReadFile(landed)
	if attachment["file_ref"] != deliveredFileRef || landed == "" || readErr != nil || string(body) != string(content) {
		t.Fatalf("attachment-read should name the landed file with the delivered bytes, got %s (%v)", lastJSON(out), readErr)
	}

	body[0] = 'X'
	if err := os.WriteFile(landed, body, 0o600); err != nil {
		t.Fatal(err)
	}
	if code := refusal(t)(fixture.run(t, fixture.bin, read...)).Error.Code; code != "field_mail_attachment_integrity_mismatch" {
		t.Errorf("a same-size edit to the landed file is refused as field_mail_attachment_integrity_mismatch, got %q", code)
	}
}

// A delivered file whose bytes don't match the checksum the board recorded at
// receipt never lands, and its mail is not delivered to the worker.
func TestRelayRefusesADeliveredFileThatFailsItsChecksum(t *testing.T) {
	fixture, worker, answers := mailReadyRelay(t)
	content := []byte("conformance delivered file\n")
	link := fixture.board.offer("brief.txt", content)
	wrong := sha256Hex([]byte("other content of the same size\n"))
	const command = "work:control:20261211T000000000000Z:command_delivery:conformance-tampered"
	answers["control.pull"] = map[string]any{
		"lease_id": "conformance-delivery-lease",
		"items":    []any{deliveredControl(t, command, worker.name, link, len(content), wrong)},
	}
	answers["control.acknowledge"] = map[string]any{"state": "acknowledged"}
	answers["control.refuse"] = map[string]any{"state": "refused"}
	fixture.board.bus.answer(answers)
	skip := publishCount(fixture)
	_, _ = fixture.relayOnce(t)

	if fixture.board.fetches("brief.txt") < 1 {
		t.Fatalf("the relay should fetch the delivered file to check it")
	}
	if rejected := publishedSince(fixture, skip, "control.refuse"); len(rejected) == 0 {
		t.Errorf("a delivered file that fails its checksum is refused to the board (control.refuse)")
	}
	out, err := fixture.run(t, fixture.bin, workerArgs(fixture, "worker", "receive")...)
	if err != nil {
		t.Fatalf("receive: %v\n%s", err, out)
	}
	if items, _ := readEnvelope(t, out).Result["items"].([]any); len(items) != 0 {
		t.Fatalf("a mail whose file fails its checksum is not delivered, got %s", lastJSON(out))
	}
}

func containsText(haystack []byte, needle string) bool {
	return len(needle) > 0 && bytes.Contains(haystack, []byte(needle))
}
