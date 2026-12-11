// SPDX-License-Identifier: MIT
// Copyright (c) 2026 Elena Viter

//go:build !unix

package caller

import (
	"context"
	"errors"
	"time"
)

type fileLock struct{}

var errLockTimeout = errors.New("lock timeout")

// acquireFileLock is not provided on this platform yet: the Python caller's
// Windows lock (msvcrt) is not ported, and a lock that does not exclude the
// Python process would be worse than none.
func acquireFileLock(context.Context, string, time.Duration) (*fileLock, error) {
	return nil, errors.New("file locks are not supported on this platform by the Go caller")
}

func (l *fileLock) release() {}
