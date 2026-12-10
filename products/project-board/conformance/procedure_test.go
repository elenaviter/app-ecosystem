package conformance

import (
	"context"
	"encoding/json"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func runIsolatedClient(t *testing.T, bin, home string, args ...string) ([]byte, error) {
	t.Helper()
	return runIsolatedClientWithTimeout(t, bin, home, 20*time.Second, args...)
}

func runIsolatedClientWithTimeout(t *testing.T, bin, home string, timeout time.Duration, args ...string) ([]byte, error) {
	t.Helper()
	ctx, cancel := context.WithTimeout(context.Background(), timeout)
	defer cancel()
	cmd := exec.CommandContext(ctx, bin, args...)
	cmd.Dir = home
	cmd.Env = []string{
		"PATH=" + os.Getenv("PATH"), "HOME=" + home,
		"XDG_CONFIG_HOME=" + filepath.Join(home, "config"),
		"XDG_STATE_HOME=" + filepath.Join(home, "state"),
	}
	out, err := cmd.Output()
	if failure, ok := err.(*exec.ExitError); ok && len(out) == 0 {
		out = failure.Stderr
	}
	if ctx.Err() != nil {
		t.Fatal(ctx.Err())
	}
	return out, err
}

func TestProcedureInstallAndVerify(t *testing.T) {
	bin := client(t)
	home, err := filepath.EvalSymlinks(t.TempDir())
	if err != nil {
		t.Fatal(err)
	}
	profile := filepath.Join(home, "codex-profile")
	flags := []string{"--target", "codex", "--home", home, "--codex-home", profile}
	type procedure struct {
		State           string `json:"state"`
		Path            string `json:"path"`
		InstalledDigest string `json:"installed_digest"`
		SourceDigest    string `json:"source_digest"`
	}
	var reply struct {
		OK     bool `json:"ok"`
		Result struct {
			Installed []procedure `json:"installed"`
			Verified  []procedure `json:"verified"`
		} `json:"result"`
		Error struct {
			Code string `json:"code"`
		} `json:"error"`
	}
	run := func(subcommand string, wantOK bool) {
		t.Helper()
		out, err := runIsolatedClient(t, bin, home, append([]string{"procedure", subcommand}, flags...)...)
		reply.OK = false
		reply.Result.Installed, reply.Result.Verified = nil, nil
		if decodeErr := json.Unmarshal(out, &reply); decodeErr != nil {
			t.Fatalf("procedure %s: %v (command: %v)", subcommand, decodeErr, err)
		}
		if (err == nil) != wantOK || reply.OK != wantOK {
			t.Fatalf("procedure %s: ok=%v exit=%v code=%s", subcommand, reply.OK, err, reply.Error.Code)
		}
	}
	run("install", true)
	if len(reply.Result.Installed) != 1 {
		t.Fatalf("installed entries: %d", len(reply.Result.Installed))
	}
	installed := reply.Result.Installed[0]
	entry := filepath.Join(profile, "skills", "problem-board-worker", "SKILL.md")
	if installed.Path != entry || len(installed.InstalledDigest) != 64 || installed.InstalledDigest != installed.SourceDigest {
		t.Fatalf("unexpected install receipt: %+v", installed)
	}
	run("verify", true)
	if len(reply.Result.Verified) != 1 || reply.Result.Verified[0].State != "current" ||
		reply.Result.Verified[0].InstalledDigest != installed.InstalledDigest {
		t.Fatalf("unexpected verification receipt: %+v", reply.Result.Verified)
	}
	if err := os.WriteFile(entry, []byte(strings.Repeat("changed\n", 4)), 0600); err != nil {
		t.Fatal(err)
	}
	run("verify", false)
	if reply.Error.Code != "work_agent_procedure_verification_failed" {
		t.Fatalf("got %q after changing the installed entrypoint", reply.Error.Code)
	}
}
