// SPDX-License-Identifier: MIT
// Copyright (c) 2026 Elena Viter

//go:build linux

package caller

import (
	"bufio"
	"context"
	"errors"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/godbus/dbus/v5"
)

// privateBus starts a dbus-daemon of its own, with no service directories, so nothing on it can be activated (a real
// password store least of all), and points the session bus at it for the test.
func privateBus(t *testing.T) *dbus.Conn {
	t.Helper()
	daemon, err := exec.LookPath("dbus-daemon")
	if err != nil {
		t.Skip("no dbus-daemon on this machine")
	}
	// Not t.TempDir: it carries the test's name, and a socket's path may have 107 characters at most.
	dir, err := os.MkdirTemp("", "bus")
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = os.RemoveAll(dir) })
	config := filepath.Join(dir, "bus.conf")
	if err := os.WriteFile(config, []byte(`<busconfig><type>session</type><listen>unix:dir=`+dir+`</listen>`+
		`<auth>EXTERNAL</auth><policy context="default"><allow send_destination="*" eavesdrop="true"/>`+
		`<allow eavesdrop="true"/><allow own="*"/></policy></busconfig>`), 0o600); err != nil {
		t.Fatal(err)
	}
	cmd := exec.Command(daemon, "--config-file="+config, "--print-address=1", "--nofork")
	out, err := cmd.StdoutPipe()
	if err != nil {
		t.Fatal(err)
	}
	if err := cmd.Start(); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = cmd.Process.Kill(); _ = cmd.Wait() })
	address, err := bufio.NewReader(out).ReadString('\n')
	if err != nil {
		t.Fatal(err)
	}
	t.Setenv("DBUS_SESSION_BUS_ADDRESS", strings.TrimSpace(address))
	conn, err := dbus.ConnectSessionBus()
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { _ = conn.Close() })
	return conn
}

// fakeSecrets is a Secret Service with one item in the default collection. A property read waits for hold to be
// closed, and records whether its caller was still connected when it answered.
type fakeSecrets struct {
	bus            *dbus.Conn
	locked         atomic.Bool
	hold           chan struct{}
	propertyReads  atomic.Int64
	answeredGone   atomic.Int64
	answeredLiving atomic.Int64
	createFailure  atomic.Pointer[dbus.Error]
}

const fakeItem = dbus.ObjectPath("/org/freedesktop/secrets/collection/login/1")

type fakeService struct{ f *fakeSecrets }

func (s fakeService) SearchItems(map[string]string) ([]dbus.ObjectPath, []dbus.ObjectPath, *dbus.Error) {
	if s.f.locked.Load() {
		return []dbus.ObjectPath{}, []dbus.ObjectPath{fakeItem}, nil
	}
	return []dbus.ObjectPath{fakeItem}, []dbus.ObjectPath{}, nil
}

func (fakeService) ReadAlias(string) (dbus.ObjectPath, *dbus.Error) {
	return "/org/freedesktop/secrets/collection/login", nil
}

func (fakeService) OpenSession(string, dbus.Variant) (dbus.Variant, dbus.ObjectPath, *dbus.Error) {
	return dbus.MakeVariant(""), "/org/freedesktop/secrets/session/1", nil
}

type fakeCollection struct{ f *fakeSecrets }

func (fakeCollection) SearchItems(map[string]string) ([]dbus.ObjectPath, *dbus.Error) {
	return []dbus.ObjectPath{fakeItem}, nil
}

func (c fakeCollection) CreateItem(map[string]dbus.Variant, secretValue, bool) (dbus.ObjectPath, dbus.ObjectPath, *dbus.Error) {
	return fakeItem, "/", c.f.createFailure.Load()
}

type fakeProperties struct{ f *fakeSecrets }

func (p fakeProperties) Get(sender dbus.Sender, iface, name string) (dbus.Variant, *dbus.Error) {
	p.f.propertyReads.Add(1)
	<-p.f.hold
	var living bool
	_ = p.f.bus.BusObject().Call("org.freedesktop.DBus.NameHasOwner", 0, string(sender)).Store(&living)
	if living {
		p.f.answeredLiving.Add(1)
	} else {
		p.f.answeredGone.Add(1)
	}
	return dbus.MakeVariant(p.f.locked.Load()), nil
}

type fakeItemObject struct{}

func (fakeItemObject) GetSecret(dbus.ObjectPath) (secretValue, *dbus.Error) {
	return secretValue{Session: "/org/freedesktop/secrets/session/1", Parameters: []byte{}, Value: []byte("test-only"), ContentType: "text/plain"}, nil
}

type fakeSession struct{}

func (fakeSession) Close() *dbus.Error { return nil }

func startFakeSecrets(t *testing.T, locked bool) *fakeSecrets {
	t.Helper()
	bus := privateBus(t)
	f := &fakeSecrets{bus: bus, hold: make(chan struct{})}
	f.locked.Store(locked)
	exports := []struct {
		object any
		path   dbus.ObjectPath
		iface  string
	}{
		{fakeService{f}, secretsPath, secretsServiceIface},
		{fakeCollection{f}, secretsDefaultAlias, secretsCollectionIfc},
		{fakeProperties{f}, secretsDefaultAlias, "org.freedesktop.DBus.Properties"},
		{fakeProperties{f}, fakeItem, "org.freedesktop.DBus.Properties"},
		{fakeItemObject{}, fakeItem, secretsItemIface},
		{fakeSession{}, "/org/freedesktop/secrets/session/1", "org.freedesktop.Secret.Session"},
	}
	for _, e := range exports {
		if err := bus.Export(e.object, e.path, e.iface); err != nil {
			t.Fatal(err)
		}
	}
	if reply, err := bus.RequestName(secretsBusName, dbus.NameFlagDoNotQueue); err != nil || reply != dbus.RequestNameReplyPrimaryOwner {
		t.Fatalf("could not own %s: %v", secretsBusName, err)
	}
	return f
}

func waitFor(t *testing.T, what string, cond func() bool) {
	t.Helper()
	deadline := time.Now().Add(5 * time.Second)
	for !cond() {
		if time.Now().After(deadline) {
			t.Fatalf("timed out waiting for %s", what)
		}
		time.Sleep(5 * time.Millisecond)
	}
}

func TestSecretServiceWriteDetectsOnlyAnExplicitLostSession(t *testing.T) {
	fake := startFakeSecrets(t, false)
	close(fake.hold)
	for _, name := range []string{
		"org.freedesktop.Secret.Error.NoSession",
		"org.freedesktop.Secret.Error.IsLocked",
		"org.freedesktop.Secret.Error.NoSuchObject",
		"org.freedesktop.DBus.Error.AccessDenied",
	} {
		fake.createFailure.Store(dbus.NewError(name, nil))
		err := (secretServiceBackend{}).Set(context.Background(), "test-service", "test-account", "fixture")
		if err == nil || errors.Is(err, errSecretServiceNoSession) != (name == "org.freedesktop.Secret.Error.NoSession") {
			t.Errorf("CreateItem response %s had the wrong classification", name)
		}
	}
}

func TestACancelledStoreCallReturnsAtOnceAndClosesOnlyAfterTheAnswer(t *testing.T) {
	f := startFakeSecrets(t, false)
	ctx, cancel := context.WithCancel(context.Background())
	returned := make(chan string, 1)
	go func() { returned <- secretServiceBackend{}.LockState(ctx) }()
	waitFor(t, "the property read to arrive", func() bool { return f.propertyReads.Load() == 1 })
	started := time.Now()
	cancel()
	select {
	case state := <-returned:
		if state != LockUnknown {
			t.Fatalf("a cancelled lock read answered %q, want %q", state, LockUnknown)
		}
		if time.Since(started) > time.Second {
			t.Fatalf("the cancelled call took %s to return", time.Since(started))
		}
	case <-time.After(2 * time.Second):
		t.Fatal("the cancelled call did not return while its answer was pending")
	}
	if open := storeCallsPending(); open != 1 {
		t.Fatalf("store connections open after the cancel: %d, want 1 (kept for the pending answer)", open)
	}
	close(f.hold)
	if !DrainStoreCalls(5 * time.Second) {
		t.Fatal("the drain did not end after the answer")
	}
	if f.answeredGone.Load() != 0 || f.answeredLiving.Load() != 1 {
		t.Fatalf("the answer found its caller gone %d times, living %d", f.answeredGone.Load(), f.answeredLiving.Load())
	}
}

func TestTheDrainWaitsForAPendingCallAndGivesUpAtItsBound(t *testing.T) {
	f := startFakeSecrets(t, false)
	var mu sync.Mutex
	var lines []string
	previous := StoreCallNotice
	StoreCallNotice = func(code, operation string, pending int64) {
		mu.Lock()
		defer mu.Unlock()
		lines = append(lines, code+" "+operation)
	}
	t.Cleanup(func() { StoreCallNotice = previous })
	ctx, cancel := context.WithCancel(context.Background())
	go secretServiceBackend{}.LockState(ctx)
	waitFor(t, "the property read to arrive", func() bool { return f.propertyReads.Load() == 1 })
	cancel()
	started := time.Now()
	if DrainStoreCalls(200 * time.Millisecond) {
		t.Fatal("the drain ended while a call was still unanswered")
	}
	if waited := time.Since(started); waited < 200*time.Millisecond || waited > 2*time.Second {
		t.Fatalf("the drain gave up after %s, want its 200ms bound", waited)
	}
	mu.Lock()
	got := strings.Join(lines, ";")
	mu.Unlock()
	if got != "store_call_pending_at_exit drain" {
		t.Fatalf("notice lines %q, want one store_call_pending_at_exit", got)
	}
	close(f.hold)
	if !DrainStoreCalls(5 * time.Second) {
		t.Fatal("the drain did not end once the call answered")
	}
}

func TestGetRefusesALockedItemFromTheServiceSearchWithoutAPropertyRead(t *testing.T) {
	f := startFakeSecrets(t, true)
	close(f.hold)
	_, ok, err := secretServiceBackend{}.Get(context.Background(), "svc", "acct")
	if !errors.Is(err, errSecretLocked) || ok {
		t.Fatalf("Get of a locked item: ok %v, err %v; want errSecretLocked", ok, err)
	}
	if reads := f.propertyReads.Load(); reads != 0 {
		t.Fatalf("Get read %d properties, want none", reads)
	}
	f.locked.Store(false)
	value, ok, err := secretServiceBackend{}.Get(context.Background(), "svc", "acct")
	if err != nil || !ok || value != "test-only" {
		t.Fatalf("Get of an unlocked item: %q %v %v", value, ok, err)
	}
	if !DrainStoreCalls(5 * time.Second) {
		t.Fatal("store connections left open")
	}
}
