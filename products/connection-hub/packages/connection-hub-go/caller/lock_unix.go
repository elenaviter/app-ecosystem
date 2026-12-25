// SPDX-License-Identifier: MIT
// Copyright (c) 2026 Elena Viter

//go:build unix

package caller

import (
	"context"
	"errors"
	"os"
	"syscall"
	"time"
)

// fileLock is an exclusive advisory lock on one file, compatible with the
// Python caller's filelock (FileLock / AsyncFileLock use flock on Unix), so a
// Go and a Python process serialize on the same state.
type fileLock struct {
	file *os.File
}

var errLockTimeout = errors.New("lock timeout")

const lockPollInterval = 50 * time.Millisecond

// acquireFileLock waits up to timeout (or until ctx ends) for the lock at path.
func acquireFileLock(ctx context.Context, path string, timeout time.Duration) (*fileLock, error) {
	file, err := os.OpenFile(path, os.O_RDWR|os.O_CREATE, 0o600)
	if err != nil {
		return nil, err
	}
	deadline := time.Now().Add(timeout)
	for {
		err = syscall.Flock(int(file.Fd()), syscall.LOCK_EX|syscall.LOCK_NB)
		if err == nil {
			return &fileLock{file: file}, nil
		}
		if !errors.Is(err, syscall.EWOULDBLOCK) && !errors.Is(err, syscall.EINTR) {
			_ = file.Close()
			return nil, err
		}
		if time.Now().After(deadline) {
			_ = file.Close()
			return nil, errLockTimeout
		}
		select {
		case <-ctx.Done():
			_ = file.Close()
			return nil, ctx.Err()
		case <-time.After(lockPollInterval):
		}
	}
}

func (l *fileLock) release() {
	if l == nil || l.file == nil {
		return
	}
	_ = syscall.Flock(int(l.file.Fd()), syscall.LOCK_UN)
	_ = l.file.Close()
	l.file = nil
}
