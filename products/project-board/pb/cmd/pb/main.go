// Command pb is the Go Project Board client (W1198, W1163). Installed as pb-go beside the Python pb until it covers
// the whole client; the Python pb hands a command Go owns to it before any network or keyring work.
package main

import (
	"os"

	"pb/internal/cli"
)

func main() {
	os.Exit(cli.Main(os.Args[1:], os.Stdout, os.Stderr))
}
