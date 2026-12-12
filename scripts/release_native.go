// Build deterministic archives and describe a complete native client release.
package main

import (
	"archive/tar"
	"compress/gzip"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"os"
	"path/filepath"
	"strings"
	"time"
)

type artifact struct {
	Archive       string `json:"archive"`
	ArchiveSHA256 string `json:"archive_sha256"`
	PBSHA256      string `json:"pb_sha256"`
}

type manifest struct {
	Version      string              `json:"version"`
	SourceCommit string              `json:"source_commit"`
	GoVersion    string              `json:"go_version"`
	Platforms    map[string]artifact `json:"platforms"`
}

func main() {
	var err error
	switch {
	case len(os.Args) == 3 && os.Args[1] == "archive":
		err = archive(os.Args[2])
	case len(os.Args) == 4 && os.Args[1] == "manifest":
		err = writeManifest(os.Args[2], os.Args[3])
	default:
		err = fmt.Errorf("usage: scripts/release-pb manifest-native VERSION TARGETS_DIR")
	}
	if err != nil {
		fmt.Fprintln(os.Stderr, err)
		os.Exit(1)
	}
}

func archive(name string) (err error) {
	file, err := os.OpenFile(name, os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0644)
	if err != nil {
		return err
	}
	defer func() { err = errors.Join(err, file.Close()) }()
	compressed := gzip.NewWriter(file)
	defer func() { err = errors.Join(err, compressed.Close()) }()
	writer := tar.NewWriter(compressed)
	defer func() { err = errors.Join(err, writer.Close()) }()

	for _, member := range []string{"GO_VERSION", "PB_SHA256", "PLATFORM", "SOURCE_COMMIT", "pb"} {
		data, err := os.ReadFile(member)
		if err != nil {
			return err
		}
		mode := int64(0644)
		if member == "pb" {
			mode = 0755
		}
		header := &tar.Header{Name: member, Mode: mode, Size: int64(len(data)), ModTime: time.Unix(0, 0), Format: tar.FormatUSTAR}
		if err := writer.WriteHeader(header); err != nil {
			return err
		}
		if _, err := writer.Write(data); err != nil {
			return err
		}
	}
	return nil
}

func writeManifest(version, root string) error {
	result := manifest{Version: version, Platforms: map[string]artifact{}}
	for _, platform := range []string{"darwin-amd64", "darwin-arm64", "linux-amd64", "linux-arm64"} {
		dir := filepath.Join(root, platform)
		values := make(map[string]string)
		for _, name := range []string{"SOURCE_COMMIT", "GO_VERSION", "PLATFORM"} {
			raw, err := os.ReadFile(filepath.Join(dir, name))
			if err != nil {
				return err
			}
			values[name] = strings.TrimSpace(string(raw))
		}
		if result.SourceCommit == "" {
			result.SourceCommit, result.GoVersion = values["SOURCE_COMMIT"], values["GO_VERSION"]
		}
		if result.SourceCommit == "" || result.GoVersion == "" || values["PLATFORM"] != platform ||
			values["SOURCE_COMMIT"] != result.SourceCommit || values["GO_VERSION"] != result.GoVersion {
			return fmt.Errorf("%s: inconsistent release provenance", platform)
		}
		name := "pb-" + platform + ".tar.gz"
		archiveSHA, err := checkedDigest(dir, name, name+".sha256")
		if err != nil {
			return err
		}
		pbSHA, err := checkedDigest(dir, "pb", "PB_SHA256")
		if err != nil {
			return err
		}
		result.Platforms[platform] = artifact{Archive: name, ArchiveSHA256: archiveSHA, PBSHA256: pbSHA}
	}
	encoder := json.NewEncoder(os.Stdout)
	encoder.SetIndent("", "  ")
	return encoder.Encode(result)
}

func checkedDigest(dir, file, checksum string) (string, error) {
	want, err := os.ReadFile(filepath.Join(dir, checksum))
	if err != nil {
		return "", err
	}
	input, err := os.Open(filepath.Join(dir, file))
	if err != nil {
		return "", err
	}
	defer input.Close()
	hash := sha256.New()
	if _, err := io.Copy(hash, input); err != nil {
		return "", err
	}
	got := hex.EncodeToString(hash.Sum(nil))
	fields := strings.Fields(string(want))
	if len(fields) != 2 || fields[0] != got || fields[1] != file {
		return "", fmt.Errorf("%s: checksum mismatch", input.Name())
	}
	return got, nil
}
