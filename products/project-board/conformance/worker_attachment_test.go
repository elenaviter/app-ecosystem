package conformance

import (
	"crypto/sha256"
	"fmt"
	"os"
	"path/filepath"
	"testing"
)

const fixtureAttachmentRef = "pbfile:synthetic-mail/notes.txt"
const fixtureAttachmentBody = "Synthetic attachment.\n"

func seedMailAttachment(t *testing.T, mailbox string) mailObject {
	t.Helper()
	locator := filepath.Join(mailbox, "attachments", "notes.txt")
	if err := os.MkdirAll(filepath.Dir(locator), 0700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(locator, []byte(fixtureAttachmentBody), 0600); err != nil {
		t.Fatal(err)
	}
	return mailObject{
		"filename": "notes.txt", "mime": "text/plain", "size": len(fixtureAttachmentBody),
		"file_ref": fixtureAttachmentRef, "local_path": locator,
		"sha256": fmt.Sprintf("%x", sha256.Sum256([]byte(fixtureAttachmentBody))),
	}
}

func checkLeasedAttachment(t *testing.T, call func(int, string, ...string) mailObject, leaseArgs []string) {
	t.Helper()
	args := append(append([]string(nil), leaseArgs...), "--file-ref", fixtureAttachmentRef)
	read := call(0, "attachment-read", args...)
	file, ok := read["attachment"].(map[string]any)
	if !ok || file["file_ref"] != fixtureAttachmentRef || file["size"] != float64(len(fixtureAttachmentBody)) {
		t.Fatalf("unexpected attachment receipt: %+v", read)
	}
	locator, ok := file["local_path"].(string)
	if !ok || locator == "" {
		t.Fatalf("attachment receipt did not name the local file: %+v", file)
	}
	body, err := os.ReadFile(locator)
	if err != nil || string(body) != fixtureAttachmentBody {
		t.Fatalf("attachment bytes mismatch: %q, %v", body, err)
	}

	// Change the contents without changing their size to exercise hash verification.
	body[0] = 'X'
	if err := os.WriteFile(locator, body, 0600); err != nil {
		t.Fatal(err)
	}
	if refused := call(1, "attachment-read", args...); refused["code"] != "field_mail_attachment_integrity_mismatch" {
		t.Fatalf("unexpected refusal after modifying the attachment: %+v", refused)
	}
}
