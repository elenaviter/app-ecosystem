// SPDX-License-Identifier: MIT
// Copyright (c) 2026 Elena Viter

package caller

import (
	"context"
	"encoding/json"
	"regexp"
	"sort"
)

// InstallationSchema is the client-installations.json schema the Python caller writes.
const InstallationSchema = "connection_hub_cli.client_installations.v1"

// SupportedClients are the MCP clients an installation may name (SUPPORTED_CLIENTS).
var SupportedClients = []string{"claude-code", "claude-desktop", "codex", "hermes", "openclaw"}

var installationIDRE = regexp.MustCompile(`^[0-9a-f]{32}$`)

func supportedClient(client string) bool { return containsString(SupportedClients, client) }

// HelperLaunch is how a client starts the connection-hub stdio bridge
// (connection_hub.caller.models.HelperLaunch).
type HelperLaunch struct {
	Command    string
	PrefixArgs []string
}

// ManagedInstallation is one MCP client entry Connection Hub manages
// (connection_hub.caller.models.ManagedInstallation). Mode is "bridge" (the
// stdio bridge for a caller profile) or "oauth" (the client's own OAuth to an
// endpoint). Profile and Command are set only for a bridge, Endpoint only for
// an OAuth entry.
type ManagedInstallation struct {
	InstallationID string
	Client         string
	Mode           string
	Profile        *string
	ServerName     string
	Endpoint       *string
	Command        *string
	Args           []string
	CreatedAt      string
}

// RegistryKey is "<client>:<server name>", the record's key in the store.
func (m ManagedInstallation) RegistryKey() string { return m.Client + ":" + m.ServerName }

func newInstallationID(installationID string) (string, error) {
	marker := installationID
	if marker == "" {
		generated, err := uuid4Hex()
		if err != nil {
			return "", err
		}
		marker = generated
	}
	if !installationIDRE.MatchString(marker) {
		return "", configurationError("invalid_installation_id", "The client installation marker is invalid.")
	}
	return marker, nil
}

// NewBridgeInstallation is ManagedInstallation.create_bridge. installationID ""
// generates one; now "" means the current time.
func NewBridgeInstallation(client, profile, serverName string, launch HelperLaunch, installationID, now string) (ManagedInstallation, error) {
	if !supportedClient(client) {
		return ManagedInstallation{}, configurationError("unsupported_client", "Unsupported MCP client: "+client+".")
	}
	validatedProfile, err := ValidateName(profile)
	if err != nil {
		return ManagedInstallation{}, err
	}
	validatedServer, err := validateNamed(serverName, "MCP server name")
	if err != nil {
		return ManagedInstallation{}, err
	}
	marker, err := newInstallationID(installationID)
	if err != nil {
		return ManagedInstallation{}, err
	}
	args := append(append([]string{}, launch.PrefixArgs...),
		"mcp", "serve", "--profile", validatedProfile, "--installation-id", marker)
	if now == "" {
		now = utcNow()
	}
	command := launch.Command
	return ManagedInstallation{
		InstallationID: marker, Client: client, Mode: "bridge", Profile: &validatedProfile,
		ServerName: validatedServer, Command: &command, Args: args, CreatedAt: now,
	}, nil
}

// NewOAuthInstallation is ManagedInstallation.create_oauth.
func NewOAuthInstallation(client, endpoint, serverName, installationID, now string) (ManagedInstallation, error) {
	if !supportedClient(client) {
		return ManagedInstallation{}, configurationError("unsupported_client", "Unsupported MCP client: "+client+".")
	}
	validatedServer, err := validateNamed(serverName, "MCP server name")
	if err != nil {
		return ManagedInstallation{}, err
	}
	marker, err := newInstallationID(installationID)
	if err != nil {
		return ManagedInstallation{}, err
	}
	validatedEndpoint, err := ValidateEndpoint(endpoint)
	if err != nil {
		return ManagedInstallation{}, err
	}
	if now == "" {
		now = utcNow()
	}
	return ManagedInstallation{
		InstallationID: marker, Client: client, Mode: "oauth", ServerName: validatedServer,
		Endpoint: &validatedEndpoint, Args: []string{}, CreatedAt: now,
	}, nil
}

// toDict is ManagedInstallation.to_dict.
func (m ManagedInstallation) toDict() map[string]any {
	args := make([]any, len(m.Args))
	for index, arg := range m.Args {
		args[index] = arg
	}
	return map[string]any{
		"installation_id": m.InstallationID,
		"client":          m.Client,
		"mode":            m.Mode,
		"profile":         optionalString(m.Profile),
		"server_name":     m.ServerName,
		"endpoint":        optionalString(m.Endpoint),
		"command":         optionalString(m.Command),
		"args":            args,
		"record_version":  2,
		"created_at":      m.CreatedAt,
	}
}

// installationArgs is tuple(str(item) for item in value.get("args", ())):
// absent is empty, a list gives each item's str, a string gives its
// characters. Anything else is refused (Python iterates a JSON object's keys
// in document order, which a decoded map no longer holds).
//
// A list element must be a string, an integer, a boolean or null, whose str
// Go reproduces exactly. A float, list or object element is refused: Python's
// str of those (repr of floats, "[1, 2]", "{'a': 1}") is not reproduced.
func installationArgs(value map[string]any) ([]string, bool) {
	raw, present := value["args"]
	if !present {
		return []string{}, true
	}
	switch typed := raw.(type) {
	case []any:
		args := make([]string, len(typed))
		for index, item := range typed {
			text, ok := installationArg(item)
			if !ok {
				return nil, false
			}
			args[index] = text
		}
		return args, true
	case string:
		args := []string{}
		for _, r := range typed {
			args = append(args, string(r))
		}
		return args, true
	}
	return nil, false
}

// jsonInteger is a JSON number without a fraction or exponent: json.loads
// reads it as an int, of any size.
var jsonInteger = regexp.MustCompile(`^-?(0|[1-9][0-9]*)$`)

// installationArg is str(item) for one args list element, or false when Go
// does not reproduce Python's str for its type.
func installationArg(item any) (string, bool) {
	switch typed := item.(type) {
	case nil, string, bool:
		return pyStr(typed), true
	case json.Number:
		text := string(typed)
		if !jsonInteger.MatchString(text) {
			return "", false
		}
		if text == "-0" {
			return "0", true
		}
		return text, true
	}
	return "", false
}

// installationFromDict is ManagedInstallation.from_dict.
func installationFromDict(value map[string]any) (ManagedInstallation, error) {
	invalid := configurationError("invalid_installation_record", "A stored client installation record is invalid.")
	installationID, ok1 := requiredText(value, "installation_id")
	client, ok2 := requiredText(value, "client")
	if !(ok1 && ok2) {
		return ManagedInstallation{}, invalid
	}
	mode := "bridge"
	if raw, ok := value["mode"]; ok && pyTruthy(raw) {
		mode = pyStr(raw)
	}
	var profile *string
	if raw, ok := value["profile"]; ok && raw != nil {
		validated, err := ValidateName(pyStr(raw))
		if err != nil {
			return ManagedInstallation{}, invalid
		}
		profile = &validated
	}
	rawServer, ok := requiredText(value, "server_name")
	if !ok {
		return ManagedInstallation{}, invalid
	}
	serverName, err := validateNamed(rawServer, "MCP server name")
	if err != nil {
		return ManagedInstallation{}, invalid
	}
	var endpoint *string
	if raw, ok := value["endpoint"]; ok && raw != nil {
		validated, err := ValidateEndpoint(pyStr(raw))
		if err != nil {
			return ManagedInstallation{}, invalid
		}
		endpoint = &validated
	}
	var command *string
	if raw, ok := value["command"]; ok && raw != nil {
		text := pyStr(raw)
		command = &text
	}
	args, ok := installationArgs(value)
	if !ok {
		return ManagedInstallation{}, invalid
	}
	createdAt, ok := requiredText(value, "created_at")
	if !ok {
		return ManagedInstallation{}, invalid
	}
	installation := ManagedInstallation{
		InstallationID: installationID, Client: client, Mode: mode, Profile: profile, ServerName: serverName,
		Endpoint: endpoint, Command: command, Args: args, CreatedAt: createdAt,
	}
	bridgeInvalid := mode == "bridge" && (profile == nil || command == nil || *command == "" || endpoint != nil)
	oauthInvalid := mode == "oauth" && (profile != nil || endpoint == nil || command != nil || len(args) > 0)
	if !supportedClient(client) || (mode != "bridge" && mode != "oauth") ||
		!installationIDRE.MatchString(installationID) || bridgeInvalid || oauthInvalid {
		return ManagedInstallation{}, invalid
	}
	return installation, nil
}

// InstallationStore is connection_hub.caller.state.InstallationStore over
// client-installations.json.
type InstallationStore struct {
	document *atomicJSONState
}

// NewInstallationStore opens the installation store at path (StatePaths.Installations()).
func NewInstallationStore(path string) *InstallationStore {
	return &InstallationStore{document: newAtomicJSONState(path, InstallationSchema, "installations")}
}

// Path is the client-installations.json path.
func (s *InstallationStore) Path() string { return s.document.path }

func recordAsInstallation(raw any) (ManagedInstallation, error) {
	value, ok := raw.(map[string]any)
	if !ok {
		return ManagedInstallation{}, configurationError("invalid_installation_record",
			"A stored client installation record is invalid.")
	}
	return installationFromDict(value)
}

// List returns every installation, sorted by registry key.
func (s *InstallationStore) List(ctx context.Context) ([]ManagedInstallation, error) {
	document, err := s.document.read(ctx)
	if err != nil {
		return nil, err
	}
	raw := document["installations"].(map[string]any)
	keys := make([]string, 0, len(raw))
	for key := range raw {
		keys = append(keys, key)
	}
	sort.Strings(keys)
	installations := make([]ManagedInstallation, 0, len(keys))
	for _, key := range keys {
		installation, err := recordAsInstallation(raw[key])
		if err != nil {
			return nil, err
		}
		installations = append(installations, installation)
	}
	return installations, nil
}

// ForProfile returns the installations of the named profile, in List order.
func (s *InstallationStore) ForProfile(ctx context.Context, profile string) ([]ManagedInstallation, error) {
	all, err := s.List(ctx)
	if err != nil {
		return nil, err
	}
	matching := []ManagedInstallation{}
	for _, installation := range all {
		if installation.Profile != nil && *installation.Profile == profile {
			matching = append(matching, installation)
		}
	}
	return matching, nil
}

// Get returns the installation of serverName for client, or (nil, nil).
func (s *InstallationStore) Get(ctx context.Context, client, serverName string) (*ManagedInstallation, error) {
	document, err := s.document.read(ctx)
	if err != nil {
		return nil, err
	}
	raw, ok := document["installations"].(map[string]any)[client+":"+serverName].(map[string]any)
	if !ok {
		return nil, nil
	}
	installation, err := installationFromDict(raw)
	if err != nil {
		return nil, err
	}
	return &installation, nil
}

// Add stores a new installation, or installation_exists.
func (s *InstallationStore) Add(ctx context.Context, installation ManagedInstallation) error {
	record := installation.toDict()
	return s.document.mutate(ctx, func(document map[string]any) error {
		installations := document["installations"].(map[string]any)
		if _, exists := installations[installation.RegistryKey()]; exists {
			return configurationError("installation_exists",
				"Connection Hub already manages '"+installation.ServerName+"' for "+installation.Client+".")
		}
		installations[installation.RegistryKey()] = record
		return nil
	})
}

// Remove deletes the installation of serverName for client and returns it,
// or installation_not_found.
func (s *InstallationStore) Remove(ctx context.Context, client, serverName string) (ManagedInstallation, error) {
	key := client + ":" + serverName
	var removed ManagedInstallation
	err := s.document.mutate(ctx, func(document map[string]any) error {
		installations := document["installations"].(map[string]any)
		raw, ok := installations[key].(map[string]any)
		delete(installations, key)
		if !ok {
			return configurationError("installation_not_found",
				"Connection Hub does not manage '"+serverName+"' for "+client+".")
		}
		installation, err := installationFromDict(raw)
		if err != nil {
			return err
		}
		removed = installation
		return nil
	})
	return removed, err
}
