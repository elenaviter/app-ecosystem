package conformance

import (
	"bufio"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

// privateSecretService starts a session bus and an unlocked keyring daemon
// that live only in home, so a client keeps its Card in its own native store
// the way it does on a person's machine, and no test touches the user's store.
// It returns the environment a client needs to reach that store.
func privateSecretService(t *testing.T, home string) []string {
	t.Helper()
	for _, name := range []string{"dbus-daemon", "gnome-keyring-daemon"} {
		if _, err := exec.LookPath(name); err != nil {
			t.Skipf("Card admission needs a private Secret Service: %s is not installed", name)
		}
	}
	// A unix socket path holds at most 108 bytes; a long TMPDIR makes t.TempDir() longer than that leaves room for,
	// so the sockets (the bus, the keyring's control) go in a short folder of their own.
	runtime := home
	if len(filepath.Join(home, "keyring", "control")) > 100 {
		short, err := os.MkdirTemp("/tmp", "pbc")
		if err != nil {
			t.Fatal(err)
		}
		t.Cleanup(func() { _ = os.RemoveAll(short) })
		runtime = short
	}
	base := []string{
		"PATH=" + os.Getenv("PATH"), "HOME=" + home,
		"XDG_RUNTIME_DIR=" + runtime, "XDG_DATA_HOME=" + filepath.Join(home, "data"),
	}
	bus := exec.Command("dbus-daemon", "--session", "--nofork", "--nopidfile",
		"--address=unix:path="+filepath.Join(runtime, "bus"), "--print-address=1")
	bus.Env = base
	stdout, err := bus.StdoutPipe()
	if err != nil {
		t.Fatal(err)
	}
	if err := bus.Start(); err != nil {
		t.Fatalf("start the session bus: %v", err)
	}
	t.Cleanup(func() { _ = bus.Process.Kill(); _ = bus.Wait() })
	address := make(chan string, 1)
	go func() {
		line, _ := bufio.NewReader(stdout).ReadString('\n')
		address <- strings.TrimSpace(line)
	}()
	var busAddress string
	select {
	case busAddress = <-address:
	case <-time.After(5 * time.Second):
		t.Fatal("the session bus printed no address")
	}
	env := append(base, "DBUS_SESSION_BUS_ADDRESS="+busAddress)

	// The keyring's password guards only this temporary store; it is fixed
	// so the daemon creates and unlocks the login collection with no prompt.
	keyring := exec.Command("gnome-keyring-daemon", "--foreground", "--unlock", "--components=secrets")
	keyring.Env = env
	keyring.Stdin = strings.NewReader("conformance")
	if err := keyring.Start(); err != nil {
		t.Fatalf("start the keyring daemon: %v", err)
	}
	t.Cleanup(func() { _ = keyring.Process.Kill(); _ = keyring.Wait() })
	control := filepath.Join(runtime, "keyring", "control")
	for deadline := time.Now().Add(5 * time.Second); ; time.Sleep(50 * time.Millisecond) {
		if _, err := os.Stat(control); err == nil {
			break
		}
		if time.Now().After(deadline) {
			t.Fatal("the keyring daemon did not start")
		}
	}
	return env
}
