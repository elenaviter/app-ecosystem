package hostconfig

import (
	"os"
	"path/filepath"
	"testing"
)

func layout(t *testing.T, root, target, deployment, host string) Host {
	t.Helper()
	dir := filepath.Join(root, "problem-board", "targets", target, deployment, "apps", App, "hosts", host)
	if err := os.MkdirAll(dir, 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(dir, "relay.json"), []byte("{}"), 0o600); err != nil {
		t.Fatal(err)
	}
	return Host{Dir: dir, Config: filepath.Join(dir, "relay.json"), TargetID: target, HostID: host}
}

func pointer(t *testing.T, root, target, deployment, config string) {
	t.Helper()
	path := filepath.Join(root, "problem-board", "targets", target, deployment, "default.json")
	if err := os.WriteFile(path, []byte(`{"config": "`+config+`"}`), 0o600); err != nil {
		t.Fatal(err)
	}
}

func TestHostsAndTheirNames(t *testing.T) {
	root, _ := filepath.EvalSymlinks(t.TempDir())
	layout(t, root, "board-b", "ten__proj", "mac")
	layout(t, root, "board-a", "ten__proj", "mac")
	hosts, err := Hosts(root)
	if err != nil || len(hosts) != 2 || hosts[0].TargetID != "board-a" || hosts[0].Tenant != "ten" || hosts[0].Project != "proj" || hosts[0].HostID != "mac" {
		t.Fatalf("%v %+v", err, hosts)
	}
}

func TestKdcubeProfileOnlyWhenItsOnePointerNamesThisConfig(t *testing.T) {
	root, _ := filepath.EvalSymlinks(t.TempDir())
	host := layout(t, root, "board-a", "ten__proj", "mac")
	if KdcubeProfile(root, host) != "" {
		t.Fatal("no pointer must give no profile")
	}
	pointer(t, root, "board-a", "ten__proj", host.Config)
	if got := KdcubeProfile(root, host); got != "board-a" {
		t.Fatalf("got %q", got)
	}
	other := layout(t, root, "board-a", "ten__other", "mac")
	pointer(t, root, "board-a", "ten__other", other.Config)
	if KdcubeProfile(root, host) != "" {
		t.Fatal("an ambiguous profile must give none")
	}
}

func TestRootFromTheEnvironment(t *testing.T) {
	dir, _ := filepath.EvalSymlinks(t.TempDir())
	t.Setenv(RootEnv, dir)
	if got, err := Root(); err != nil || got != dir {
		t.Fatalf("%q %v", got, err)
	}
}
