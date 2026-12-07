// Package hostconfig finds this machine's Project Board host folders, the way the Python client lays them out
// (host_config.host_state_path): <root>/problem-board/targets/<target>/<tenant>__<project>/apps/problem-board@1-0/
// hosts/<host>/relay.json, with <root> from KDCUBE_CLIENT_RUNTIME_HOME or ~/.kdcube/client-runtime.
// Only the person's own client folders are read; nothing here opens a network connection.
package hostconfig

import (
	"encoding/json"
	"os"
	"path/filepath"
	"regexp"
	"sort"
	"strings"
)

// RootEnv names the client folder when it is not ~/.kdcube/client-runtime.
const RootEnv = "KDCUBE_CLIENT_RUNTIME_HOME"

// App is the board app whose host folders are read.
const App = "problem-board@1-0"

// kdcubeProfileRE is resume_command.KDCUBE_PROFILE_RE: a plain word needing no quoting.
var kdcubeProfileRE = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$`)

// Host is one host folder: a board deployment (target, tenant, project) as seen by this machine's relay.
type Host struct {
	Dir      string `json:"-"`
	Config   string `json:"-"`
	TargetID string `json:"target_id"`
	Tenant   string `json:"tenant"`
	Project  string `json:"platform_project"`
	HostID   string `json:"host_id"`
}

// Root is the client runtime folder, resolved like client_runtime_root().
func Root() (string, error) {
	configured := strings.TrimSpace(os.Getenv(RootEnv))
	if configured == "" {
		home, err := os.UserHomeDir()
		if err != nil {
			return "", err
		}
		configured = filepath.Join(home, ".kdcube", "client-runtime")
	} else if configured == "~" || strings.HasPrefix(configured, "~/") {
		home, err := os.UserHomeDir()
		if err != nil {
			return "", err
		}
		configured = filepath.Join(home, strings.TrimPrefix(configured, "~"))
	}
	return resolve(configured), nil
}

// resolve is Path.resolve(): absolute, links followed where the path exists. Only pb's own folders pass through it.
func resolve(path string) string {
	absolute, err := filepath.Abs(path)
	if err != nil {
		return filepath.Clean(path)
	}
	if real, err := filepath.EvalSymlinks(absolute); err == nil {
		return real
	}
	return absolute
}

// Hosts lists every host folder under root that has a relay config, sorted by target, deployment and host.
func Hosts(root string) ([]Host, error) {
	pattern := filepath.Join(root, "problem-board", "targets", "*", "*", "apps", App, "hosts", "*", "relay.json")
	matches, err := filepath.Glob(pattern)
	if err != nil {
		return nil, err
	}
	sort.Strings(matches)
	hosts := make([]Host, 0, len(matches))
	for _, config := range matches {
		dir := filepath.Dir(config)
		deployment := filepath.Base(filepath.Dir(filepath.Dir(filepath.Dir(filepath.Dir(dir)))))
		tenant, project, _ := strings.Cut(deployment, "__")
		hosts = append(hosts, Host{
			Dir:      dir,
			Config:   config,
			TargetID: filepath.Base(filepath.Dir(filepath.Dir(filepath.Dir(filepath.Dir(filepath.Dir(dir)))))),
			Tenant:   tenant,
			Project:  project,
			HostID:   filepath.Base(dir),
		})
	}
	return hosts, nil
}

// KdcubeProfile is the KDCube profile name that selects exactly this host's config, or "" (host_config.profile_name_of,
// as machine_agents._board_profile reads it): the target id, when its one pointed-at config is this one.
func KdcubeProfile(root string, host Host) string {
	if !kdcubeProfileRE.MatchString(host.TargetID) {
		return ""
	}
	pointers, _ := filepath.Glob(filepath.Join(root, "problem-board", "targets", host.TargetID, "*", "default.json"))
	sort.Strings(pointers)
	var configs []string
	for _, pointer := range pointers {
		raw, err := os.ReadFile(pointer)
		if err != nil {
			continue
		}
		var value struct {
			Config string `json:"config"`
		}
		if json.Unmarshal(raw, &value) != nil || strings.TrimSpace(value.Config) == "" {
			continue
		}
		configs = append(configs, resolve(strings.TrimSpace(value.Config)))
	}
	if len(configs) == 1 && configs[0] == resolve(host.Config) {
		return host.TargetID
	}
	return ""
}
