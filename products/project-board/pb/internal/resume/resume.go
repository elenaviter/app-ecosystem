// Package resume builds an agent's resume line exactly as the Python client's
// resume_command.build_session_resume_command does: the captured start line with the resume switch, else the
// documented one marked reconstructed; a Claude line names its account folder and program through env (W763), and a
// named KDCube profile adds PB_PROFILE (W913). The line is shown to the person, never run here. The shared fixture
// testdata/resume-cases.json pins the two implementations to the same answers.
package resume

import (
	"os"
	"path/filepath"
	"regexp"
	"strings"
)

// Reconstructed is the first line of a command built without a captured start line.
const Reconstructed = "# reconstructed: the start line of this session was not captured"

// RunPrompt is machine_agents.RUN_PROMPT: Run's first prompt, never sent again on resume.
const RunPrompt = "Join the Project Board project you were started for: run `pb connect - < .pb-join`, then delete " +
	".pb-join, then follow the problem-board-worker skill."

var kdcubeProfileRE = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$`)

var documentedFlags = map[string][]string{
	"claude-code": {"--add-dir", "~/.kdcube", "--dangerously-skip-permissions", "--disallowedTools", "AskUserQuestion"},
	"codex":       {"--sandbox", "danger-full-access", "--ask-for-approval", "never", "--search"},
}

// Input is what the line is built from.
type Input struct {
	RuntimeKind      string
	SessionID        string
	WorkingDirectory string
	LaunchArgv       []string
	LaunchCwd        string
	TmuxSession      string
	ProfileConfigDir string
	ProfileExe       string
	KdcubeProfile    string
}

// Line is the built command, or the refusal code when none can be built.
type Line struct {
	Command     string   `json:"command"`
	Argv        []string `json:"argv"`
	Source      string   `json:"source"`
	TmuxSession string   `json:"tmux_session"`
	Code        string   `json:"code,omitempty"`
}

func refused(code string) Line { return Line{Code: code} }

func hasControl(text string) bool { return strings.ContainsAny(text, "\x00\n\r") }

// resolvePath is resume_command._path for the agent's own working folder: absolute, links followed.
func resolvePath(value string, resolve func(string) string) (string, string) {
	text := strings.TrimSpace(value)
	if text == "" {
		return "", ""
	}
	if hasControl(text) {
		return "", "work_session_resume_path_invalid"
	}
	if text == "~" || strings.HasPrefix(text, "~/") {
		home, err := os.UserHomeDir()
		if err != nil {
			return "", "work_session_resume_path_invalid"
		}
		text = filepath.Join(home, strings.TrimPrefix(text, "~"))
	}
	if !filepath.IsAbs(text) {
		return "", "work_session_resume_path_invalid"
	}
	return resolve(text), ""
}

// Build is build_session_resume_command. resolve follows links for the agent's own working folder only.
func Build(in Input, resolve func(string) string) Line {
	runtime := strings.ToLower(strings.TrimSpace(in.RuntimeKind))
	sessionID := strings.TrimSpace(in.SessionID)
	if sessionID == "" {
		return refused("work_session_resume_id_required")
	}
	if hasControl(sessionID) {
		return refused("work_session_resume_id_invalid")
	}
	if _, ok := documentedFlags[runtime]; !ok {
		return refused("work_session_resume_runtime_unsupported")
	}
	var captured []string
	for _, arg := range in.LaunchArgv {
		if arg != "" {
			captured = append(captured, arg)
		}
	}
	source := "reconstructed"
	var flags []string
	cwd := ""
	if len(captured) > 0 {
		source = "captured"
		if runtime == "codex" && len(captured) > 1 && captured[1] == "resume" {
			flags = append(flags, captured[2:]...)
		} else {
			flags = append(flags, captured[1:]...)
		}
		flags = withoutFirstPrompt(runtime, flags)
		cwd = strings.TrimSpace(in.LaunchCwd)
		if cwd != "" && (!strings.HasPrefix(cwd, "/") || hasControl(cwd)) {
			cwd = ""
		}
	} else {
		flags = append(flags, documentedFlags[runtime]...)
		var code string
		cwd, code = resolvePath(in.WorkingDirectory, resolve)
		if code != "" {
			return refused(code)
		}
		if runtime == "codex" && cwd != "" {
			flags = append([]string{"-C", cwd}, flags...)
		}
	}
	configDir, exe := "", ""
	if runtime == "claude-code" {
		configDir = strings.TrimSpace(in.ProfileConfigDir)
		if configDir != "" && (!strings.HasPrefix(configDir, "/") || hasControl(configDir)) {
			return refused("work_session_resume_path_invalid")
		}
		exe = strings.TrimSpace(in.ProfileExe)
		if exe != "" && (!strings.HasPrefix(exe, "/") || hasControl(exe) || filepath.Base(exe) != "claude") {
			return refused("work_session_resume_executable_invalid")
		}
	}
	board := strings.TrimSpace(in.KdcubeProfile)
	if board != "" && !kdcubeProfileRE.MatchString(board) {
		return refused("work_session_resume_kdcube_profile_invalid")
	}
	var boardWords []string
	if board != "" {
		boardWords = []string{"PB_PROFILE=" + board}
	}
	var argv []string
	cd := cwd
	if runtime == "codex" {
		if len(boardWords) > 0 {
			argv = append(append([]string{"env"}, boardWords...), "codex")
		} else {
			argv = []string{"codex"}
		}
		argv = append(append(argv, "resume", sessionID), flags...)
		if contains(flags, "-C") || contains(flags, "--cd") {
			cd = ""
		}
	} else {
		if configDir == "" {
			return refused("work_session_resume_profile_required")
		}
		program := exe
		if program == "" {
			program = "claude"
		}
		argv = append(append([]string{"env"}, boardWords...), "CLAUDE_CONFIG_DIR="+configDir, program, "--resume", sessionID)
		argv = append(argv, flags...)
	}
	line := joinLine(argv)
	if cd != "" {
		line = "cd " + Quote(cd) + " && " + line
	}
	tmux := strings.TrimSpace(in.TmuxSession)
	command := line
	if tmux != "" && !hasControl(tmux) {
		command = "tmux new-session -d -s " + Quote(tmux) + " " + Quote(line) + "\ntmux attach -t " + Quote(tmux)
	} else {
		tmux = ""
	}
	if source == "reconstructed" {
		command = Reconstructed + "\n" + command
	}
	return Line{Command: command, Argv: argv, Source: source, TmuxSession: tmux}
}

func withoutFirstPrompt(runtime string, flags []string) []string {
	if runtime == "claude-code" {
		for index, flag := range flags {
			if flag == "--" {
				flags = flags[:index]
				break
			}
		}
	}
	if len(flags) > 0 && flags[len(flags)-1] == RunPrompt {
		flags = flags[:len(flags)-1]
	}
	return flags
}

func contains(values []string, want string) bool {
	for _, value := range values {
		if value == want {
			return true
		}
	}
	return false
}

func joinLine(argv []string) string {
	words := make([]string, len(argv))
	for index, token := range argv {
		if token == "~" {
			words[index] = "~"
		} else if strings.HasPrefix(token, "~/") {
			words[index] = "~" + Quote(token[1:]) // "~/" stays unquoted so the shell expands it
		} else {
			words[index] = Quote(token)
		}
	}
	return strings.Join(words, " ")
}

var unsafe = regexp.MustCompile(`[^A-Za-z0-9_@%+=:,./-]`)

// Quote is Python's shlex.quote.
func Quote(text string) string {
	if text == "" {
		return "''"
	}
	if !unsafe.MatchString(text) {
		return text
	}
	return "'" + strings.ReplaceAll(text, "'", `'"'"'`) + "'"
}
