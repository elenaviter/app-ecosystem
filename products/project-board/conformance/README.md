# Client conformance suite

Run from this directory with Go 1.22 or later:

```sh
PB_CLIENT=/absolute/path/to/pb go test -count=1 -v ./...
```

The runner invokes the executable without importing client code. Each case
uses a temporary home and a loopback fake board. The current cases verify
setup against the board's MCP discovery responses, the file written on
success, and the named refusal and absence of that file when the endpoint
does not identify itself as the board.

The suite currently covers setup. Worker commands, mail delivery and
settlement, relay reconnects, and longer-running relay observations still
need cases.
