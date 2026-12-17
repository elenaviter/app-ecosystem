// SPDX-License-Identifier: MIT
// Copyright (c) 2026 Elena Viter

package caller

import (
	"fmt"
	"os"
	"sync"
	"time"
)

// StoreReplyTimeout bounds how long a native store call waits for its answer: D-Bus's own default reply timeout.
// A connection that still waits past it is closed, and StoreCallNotice says so.
const StoreReplyTimeout = 25 * time.Second

// StoreCallNotice receives one fixed line when a store call was still unanswered at the end of its bounded wait:
// a code and an operation name, never an item, an attribute or a value. It writes to standard error unless a
// program replaces it.
var StoreCallNotice = func(code, operation string, pending int64) {
	fmt.Fprintf(os.Stderr, "connection-hub store code=%s operation=%s pending=%d\n", code, operation, pending)
}

// storeCalls counts the native store connections still open, each one waiting for the answer to a call its caller
// may already have given up on. A Secret Service connection that closes while a property read is unanswered can
// abort gnome-keyring (46.1: a property read answered after its caller left finds no client and the daemon
// asserts), and a daemon restarted that way comes back locked. So a connection is closed only once its call has
// answered or timed out, and a program waits for them with DrainStoreCalls before it exits.
// A WaitGroup is not used: a drain that gave up leaves its Wait running, and a later call's Add would race it.
var (
	storeCallsMu   sync.Mutex
	storeCallsOpen int64
	storeCallsIdle = closedChannel() // closed whenever no store call is open
)

func closedChannel() chan struct{} {
	idle := make(chan struct{})
	close(idle)
	return idle
}

func storeCallStarted() {
	storeCallsMu.Lock()
	defer storeCallsMu.Unlock()
	if storeCallsOpen == 0 {
		storeCallsIdle = make(chan struct{})
	}
	storeCallsOpen++
}

func storeCallEnded() {
	storeCallsMu.Lock()
	defer storeCallsMu.Unlock()
	storeCallsOpen--
	if storeCallsOpen == 0 {
		close(storeCallsIdle)
	}
}

// storeCallsPending is how many store connections are still open.
func storeCallsPending() int64 {
	storeCallsMu.Lock()
	defer storeCallsMu.Unlock()
	return storeCallsOpen
}

// DrainStoreCalls waits, at most timeout, until every native store call has answered and its connection is closed.
// A program calls it before it exits (a stop signal, or a command that gave up waiting on the store), because an
// exit closes those connections too. It returns false, after one StoreCallNotice line, when some were still waiting.
func DrainStoreCalls(timeout time.Duration) bool {
	storeCallsMu.Lock()
	idle := storeCallsIdle
	storeCallsMu.Unlock()
	select {
	case <-idle:
		return true
	case <-time.After(timeout):
		StoreCallNotice("store_call_pending_at_exit", "drain", storeCallsPending())
		return false
	}
}
