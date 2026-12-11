// SPDX-License-Identifier: MIT
// Copyright (c) 2026 Elena Viter

package caller

import (
	"os"
	"os/user"
	"path/filepath"
	"runtime"
	"strings"
)

// StateDirectoryEnv overrides the caller's state root, as in the Python caller.
const StateDirectoryEnv = "CONNECTION_HUB_STATE_DIR"

const appName = "connection-hub"

// StatePaths names the caller's state files under one root, exactly as
// connection_hub.caller.paths.StatePaths does.
type StatePaths struct {
	Root string
}

// NewStatePaths returns the state paths under root, with a leading "~" expanded.
func NewStatePaths(root string) StatePaths {
	return StatePaths{Root: expandUser(root)}
}

// DefaultStatePaths is StatePaths.default(): $CONNECTION_HUB_STATE_DIR when set
// (after trimming), else the user configuration directory platformdirs gives
// for "connection-hub".
func DefaultStatePaths() StatePaths { return defaultStatePathsFor(runtime.GOOS) }

func defaultStatePathsFor(goos string) StatePaths {
	if configured := strings.TrimSpace(os.Getenv(StateDirectoryEnv)); configured != "" {
		return NewStatePaths(configured)
	}
	return StatePaths{Root: userConfigDirFor(goos)}
}

func (p StatePaths) Profiles() string      { return filepath.Join(p.Root, "profiles.json") }
func (p StatePaths) Installations() string { return filepath.Join(p.Root, "client-installations.json") }
func (p StatePaths) Host() string          { return filepath.Join(p.Root, "host.json") }
func (p StatePaths) OAuthSessions() string { return filepath.Join(p.Root, "oauth-sessions.json") }

// DefaultCredentialLockDir is default_credential_lock_dir(): one directory per
// OS user, outside every state root, shared by every root that holds the same
// native credential.
func DefaultCredentialLockDir() string { return defaultCredentialLockDirFor(runtime.GOOS) }

func defaultCredentialLockDirFor(goos string) string {
	return filepath.Join(userCacheDirFor(goos), "credential-locks")
}

// userConfigDir follows platformdirs 4.x user_config_dir(appname, appauthor=False).
func userConfigDir() string { return userConfigDirFor(runtime.GOOS) }

func userConfigDirFor(goos string) string {
	switch goos {
	case "windows":
		return filepath.Join(localAppData(), appName)
	case "darwin":
		if xdg := xdgDir("XDG_CONFIG_HOME"); xdg != "" {
			return filepath.Join(xdg, appName)
		}
		return filepath.Join(homeDir(), "Library", "Application Support", appName)
	default:
		if xdg := xdgDir("XDG_CONFIG_HOME"); xdg != "" {
			return filepath.Join(xdg, appName)
		}
		return filepath.Join(homeDir(), ".config", appName)
	}
}

// userCacheDir follows platformdirs 4.x user_cache_dir(appname, appauthor=False).
func userCacheDir() string { return userCacheDirFor(runtime.GOOS) }

func userCacheDirFor(goos string) string {
	switch goos {
	case "windows":
		return filepath.Join(localAppData(), appName, "Cache")
	case "darwin":
		if xdg := xdgDir("XDG_CACHE_HOME"); xdg != "" {
			return filepath.Join(xdg, appName)
		}
		return filepath.Join(homeDir(), "Library", "Caches", appName)
	default:
		if xdg := xdgDir("XDG_CACHE_HOME"); xdg != "" {
			return filepath.Join(xdg, appName)
		}
		return filepath.Join(homeDir(), ".cache", appName)
	}
}

// xdgDir is platformdirs' _xdg_dir: the trimmed variable, only when absolute.
func xdgDir(name string) string {
	value := strings.TrimSpace(os.Getenv(name))
	if strings.HasPrefix(value, "/") {
		return value
	}
	return ""
}

func localAppData() string {
	if value := os.Getenv("LOCALAPPDATA"); value != "" {
		return filepath.Clean(value)
	}
	return filepath.Join(homeDir(), "AppData", "Local")
}

// homeDir treats an empty HOME as unset, as platformdirs' _expand_user does.
func homeDir() string {
	if home := os.Getenv("HOME"); home != "" {
		return home
	}
	if current, err := user.Current(); err == nil && current.HomeDir != "" {
		return current.HomeDir
	}
	return "/"
}

// expandUser expands a leading "~" or "~/" like Path.expanduser for the current user.
func expandUser(path string) string {
	if path == "~" {
		return homeDir()
	}
	if strings.HasPrefix(path, "~/") {
		return filepath.Join(homeDir(), path[2:])
	}
	return path
}
