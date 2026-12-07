package resume

import (
	"encoding/json"
	"os"
	"path/filepath"
	"testing"
)

type resumeCase struct {
	Name             string `json:"name"`
	RuntimeKind      string `json:"runtime_kind"`
	SessionID        string `json:"session_id"`
	WorkingDirectory string `json:"working_directory"`
	Launch           *struct {
		Argv        []string `json:"argv"`
		Cwd         string   `json:"cwd"`
		TmuxSession string   `json:"tmux_session"`
	} `json:"launch"`
	Profile *struct {
		ConfigDir  string `json:"config_dir"`
		Executable string `json:"executable"`
	} `json:"profile"`
	KdcubeProfile   string `json:"kdcube_profile"`
	ExpectedCommand string `json:"expected_command"`
	ExpectedCode    string `json:"expected_code"`
}

func TestSharedResumeCasesAgreeWithThePythonClient(t *testing.T) {
	raw, err := os.ReadFile(filepath.Join("..", "..", "testdata", "resume-cases.json"))
	if err != nil {
		t.Fatal(err)
	}
	var file struct {
		Cases []resumeCase `json:"cases"`
	}
	if err := json.Unmarshal(raw, &file); err != nil {
		t.Fatal(err)
	}
	if len(file.Cases) < 12 {
		t.Fatalf("only %d cases", len(file.Cases))
	}
	for _, c := range file.Cases {
		t.Run(c.Name, func(t *testing.T) {
			in := Input{RuntimeKind: c.RuntimeKind, SessionID: c.SessionID, WorkingDirectory: c.WorkingDirectory, KdcubeProfile: c.KdcubeProfile}
			if c.Launch != nil {
				in.LaunchArgv, in.LaunchCwd, in.TmuxSession = c.Launch.Argv, c.Launch.Cwd, c.Launch.TmuxSession
			}
			if c.Profile != nil {
				in.ProfileConfigDir, in.ProfileExe = c.Profile.ConfigDir, c.Profile.Executable
			}
			// The fixture's folders never exist, so resolving leaves them as written, as Path.resolve() does.
			got := Build(in, func(path string) string { return path })
			if c.ExpectedCode != "" {
				if got.Code != c.ExpectedCode {
					t.Fatalf("code %q, want %q (command %q)", got.Code, c.ExpectedCode, got.Command)
				}
				return
			}
			if got.Code != "" || got.Command != c.ExpectedCommand {
				t.Fatalf("got  %q (code %q)\nwant %q", got.Command, got.Code, c.ExpectedCommand)
			}
		})
	}
}

func TestQuoteIsShlexQuote(t *testing.T) {
	for in, want := range map[string]string{
		"":                 "''",
		"plain-word_1":     "plain-word_1",
		"a@b%c+d=e:f,g./h": "a@b%c+d=e:f,g./h",
		"two words":        "'two words'",
		"it's":             `'it'"'"'s'`,
		"=claude@host":     "=claude@host",
		"$HOME":            "'$HOME'",
	} {
		if got := Quote(in); got != want {
			t.Errorf("Quote(%q) = %q, want %q", in, got, want)
		}
	}
}
