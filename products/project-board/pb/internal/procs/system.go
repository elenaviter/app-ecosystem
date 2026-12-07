package procs

import (
	"bytes"
	"context"
	"errors"
	"fmt"
	"os"
	"os/exec"
	"sort"
	"strconv"
	"strings"
	"time"
)

// Runner runs a program and returns its output and exit status; err is set only when it could not run.
type Runner func(name string, args ...string) (stdout string, status int, err error)

// Exec runs a program with a 10 s limit, as the relay does.
func Exec(name string, args ...string) (string, int, error) {
	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	var out bytes.Buffer
	command := exec.CommandContext(ctx, name, args...)
	command.Stdout = &out
	err := command.Run()
	var exit *exec.ExitError
	if errors.As(err, &exit) {
		return out.String(), exit.ExitCode(), nil
	}
	if err != nil {
		return "", -1, err
	}
	return out.String(), 0, nil
}

// SystemTable reads this machine's process table once (ps) and working folders from /proc on Linux, else one lsof.
type SystemTable struct {
	Run  Runner
	rows []Row
	err  error
	read bool
	cwds map[int]string
}

// NewSystemTable is a table read through run (Exec when nil); each table is read once.
func NewSystemTable(run Runner) *SystemTable {
	if run == nil {
		run = Exec
	}
	return &SystemTable{Run: run, cwds: map[int]string{}}
}

func (t *SystemTable) Rows() ([]Row, error) {
	if !t.read {
		t.read = true
		t.rows, t.err = t.ps()
	}
	return t.rows, t.err
}

func (t *SystemTable) ps() ([]Row, error) {
	out, status, err := t.Run("ps", "-A", "-ww", "-o", "pid=,ppid=,tty=,args=")
	if err != nil {
		return nil, err
	}
	if status != 0 {
		return nil, fmt.Errorf("ps exited %d", status)
	}
	return ParsePS(out), nil
}

// ParsePS reads "pid ppid tty args" lines; a line whose first word is not a number is skipped.
func ParsePS(out string) []Row {
	var rows []Row
	for _, line := range strings.Split(out, "\n") {
		fields, rest := splitFields(strings.TrimSpace(line), 3)
		if len(fields) < 3 {
			continue
		}
		pid, err1 := strconv.Atoi(fields[0])
		ppid, err2 := strconv.Atoi(fields[1])
		if err1 != nil || err2 != nil {
			continue
		}
		rows = append(rows, Row{PID: pid, PPID: ppid, TTY: fields[2], Args: rest})
	}
	return rows
}

// splitFields takes the first n whitespace-separated words and returns the rest of the line as written.
func splitFields(line string, n int) ([]string, string) {
	var fields []string
	for len(fields) < n {
		line = strings.TrimLeft(line, " \t")
		if line == "" {
			return fields, ""
		}
		end := strings.IndexAny(line, " \t")
		if end < 0 {
			return append(fields, line), ""
		}
		fields = append(fields, line[:end])
		line = line[end:]
	}
	return fields, strings.TrimLeft(line, " \t")
}

func (t *SystemTable) Cwds(pids []int) (map[int]string, error) {
	var missing []int
	for _, pid := range pids {
		if _, ok := t.cwds[pid]; !ok {
			missing = append(missing, pid)
		}
	}
	if len(missing) > 0 {
		found, err := t.cwdsOf(missing)
		if err != nil {
			return nil, err
		}
		for _, pid := range missing {
			t.cwds[pid] = found[pid]
		}
	}
	answer := map[int]string{}
	for _, pid := range pids {
		answer[pid] = t.cwds[pid]
	}
	return answer, nil
}

func (t *SystemTable) cwdsOf(pids []int) (map[int]string, error) {
	if info, err := os.Stat("/proc"); err == nil && info.IsDir() {
		found := map[int]string{}
		for _, pid := range pids {
			if folder, err := os.Readlink("/proc/" + strconv.Itoa(pid) + "/cwd"); err == nil {
				found[pid] = folder
			}
		}
		return found, nil
	}
	sorted := append([]int(nil), pids...)
	sort.Ints(sorted)
	words := make([]string, len(sorted))
	for index, pid := range sorted {
		words[index] = strconv.Itoa(pid)
	}
	out, status, err := t.Run("lsof", "-a", "-d", "cwd", "-Fpn", "-p", strings.Join(words, ","))
	if err != nil {
		return nil, err
	}
	return ParseLsof(out, status)
}

// ParseLsof reads lsof -Fpn output: p<pid> then n<folder>. Status 1 with no output is "none of them" (empty).
func ParseLsof(out string, status int) (map[int]string, error) {
	if status != 0 && status != 1 {
		return nil, fmt.Errorf("lsof exited %d", status)
	}
	found := map[int]string{}
	if status == 1 && strings.TrimSpace(out) == "" {
		return found, nil
	}
	pid := 0
	for _, line := range strings.Split(out, "\n") {
		if strings.HasPrefix(line, "p") {
			if value, err := strconv.Atoi(line[1:]); err == nil {
				pid = value
			}
		} else if strings.HasPrefix(line, "n") && pid != 0 {
			found[pid] = line[1:]
		}
	}
	return found, nil
}
