// SPDX-License-Identifier: MIT
// Copyright (c) 2026 Elena Viter

package caller

import (
	"context"
	"io"
	"os"
	"os/exec"
	"runtime"
	"time"
)

// BrowserOpener shows the authorization page to the person. It returns false
// when the page could not be handed to a browser, and an error when opening
// failed; either ends the sign-in with oauth_browser_open_failed.
type BrowserOpener func(authorizationURL string) (bool, error)

// DefaultBrowserOpener stands in for Python's webbrowser.open: on macOS it
// runs /usr/bin/open; on Linux it runs xdg-open when a graphical session is
// present (DISPLAY or WAYLAND_DISPLAY) and the program is on PATH. Anywhere
// else it returns false. Use PrintAuthorizationURL where no browser is.
func DefaultBrowserOpener(authorizationURL string) (bool, error) {
	return openBrowser(runtime.GOOS, authorizationURL)
}

func openBrowser(goos, authorizationURL string) (bool, error) {
	var command *exec.Cmd
	switch goos {
	case "darwin":
		command = exec.Command("/usr/bin/open", authorizationURL)
	case "linux", "freebsd", "openbsd", "netbsd":
		if os.Getenv("DISPLAY") == "" && os.Getenv("WAYLAND_DISPLAY") == "" {
			return false, nil
		}
		path, err := exec.LookPath("xdg-open")
		if err != nil {
			return false, nil
		}
		command = exec.Command(path, authorizationURL)
	default:
		return false, nil
	}
	command.Stdin, command.Stdout, command.Stderr = nil, nil, nil
	if err := command.Run(); err != nil {
		if _, exited := err.(*exec.ExitError); exited {
			return false, nil
		}
		return false, err
	}
	return true, nil
}

// PrintAuthorizationURL is the connection-hub command line's --no-open
// opener: it writes the authorization URL to w for the person to open, and
// accepts.
func PrintAuthorizationURL(w io.Writer) BrowserOpener {
	return func(authorizationURL string) (bool, error) {
		_, err := io.WriteString(w, "Open this authorization URL in a browser:\n"+authorizationURL+"\n")
		return err == nil, err
	}
}

type browserAuthorization struct {
	protectedResourceMetadataURL string
	resource                     protectedResourceMetadata
	server                       authorizationServerMetadata
	authorizationResource        string
	scope                        string
	registration                 registrationRequest
	callbackPort                 *int
	timeout                      time.Duration
	opener                       BrowserOpener
	wait                         *signInWait
}

// authorizeBrowser is BrowserAuthorizationFlow.authorize_discovered: PKCE
// through the loopback callback, for already validated metadata.
func (c *oauthClient) authorizeBrowser(ctx context.Context, request browserAuthorization) (oauthGrant, error) {
	server := request.server
	if server.RevocationEndpoint == "" {
		return oauthGrant{}, authorizationError("oauth_revocation_unsupported", "The authorization server does not publish token revocation.")
	}
	if request.registration.clientMetadataURL != "" && server.ClientIDMetadataDocumentSupported && request.callbackPort == nil {
		return oauthGrant{}, authorizationError("oauth_cimd_callback_port_required",
			"CIMD authorization requires --callback-port matching a redirect URI published by the client metadata document.")
	}
	pkce, err := GeneratePKCE()
	if err != nil {
		return oauthGrant{}, authorizationError("oauth_callback_configuration_invalid", "The OAuth callback configuration is invalid.")
	}
	port := 0
	if request.callbackPort != nil {
		port = *request.callbackPort
	}
	callback, err := NewLoopbackCallbackServer(pkce.State, server.Issuer, server.AuthorizationResponseIssuerRequired, port)
	if err != nil {
		return oauthGrant{}, err
	}
	defer callback.Close()
	registration := request.registration
	registration.redirectURI = callback.RedirectURI()
	client, err := askPatiently(ctx, request.wait, false, func(ctx context.Context) (oauthClientRegistration, error) {
		return c.registerNativeClient(ctx, server, registration)
	})
	if err != nil {
		return oauthGrant{}, err
	}
	page, err := authorizationURL(server, client, callback.RedirectURI(), request.authorizationResource, pkce, request.scope, nil)
	if err != nil {
		return oauthGrant{}, err
	}
	opener := request.opener
	if opener == nil {
		opener = DefaultBrowserOpener
	}
	opened, err := opener(page)
	if err != nil {
		return oauthGrant{}, authorizationError("oauth_browser_open_failed", "Connection Hub CLI could not open the authorization page.")
	}
	if !opened {
		return oauthGrant{}, authorizationError("oauth_browser_open_failed", "The browser did not accept the authorization page.")
	}
	response, err := callback.Wait(ctx, request.timeout)
	if err != nil {
		return oauthGrant{}, err
	}
	token, err := c.exchangeCode(ctx, server, client, callback.RedirectURI(), request.authorizationResource,
		response.code, pkce.codeVerifier, request.scope)
	if err != nil {
		return oauthGrant{}, err
	}
	return oauthGrant{protectedResourceMetadataURL: request.protectedResourceMetadataURL, resource: request.resource,
		server: server, registration: client, token: token}, nil
}
