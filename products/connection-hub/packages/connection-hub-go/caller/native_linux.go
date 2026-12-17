// SPDX-License-Identifier: MIT
// Copyright (c) 2026 Elena Viter

//go:build linux

package caller

import (
	"context"
	"errors"
	"fmt"

	"github.com/godbus/dbus/v5"
)

const (
	secretsBusName        = "org.freedesktop.secrets"
	secretsPath           = dbus.ObjectPath("/org/freedesktop/secrets")
	secretsDefaultAlias   = dbus.ObjectPath("/org/freedesktop/secrets/aliases/default")
	secretsServiceIface   = "org.freedesktop.Secret.Service"
	secretsCollectionIfc  = "org.freedesktop.Secret.Collection"
	secretsItemIface      = "org.freedesktop.Secret.Item"
	pythonKeyringAppID    = "Python keyring library"
	secretContentTypeText = "text/plain"
)

// secretServiceBackend reads and writes the default Secret Service collection
// the way Python's keyring SecretService backend does: items found by the
// attributes {service, username}, written with {application, service,
// username} and the label "Password for '<username>' on '<service>'", plain
// text. Unlike that backend it never unlocks a collection or an item, and
// never creates the default collection: a prompt would wait forever without a
// screen (W558). A locked store is refused; the person unlocks it.
type secretServiceBackend struct{}

func platformBackend() (NativeBackend, error) { return secretServiceBackend{}, nil }

func (secretServiceBackend) Name() string { return "Linux Secret Service (D-Bus, plain session)" }

type secretValue struct {
	Session     dbus.ObjectPath
	Parameters  []byte
	Value       []byte
	ContentType string
}

func withSecrets[T any](ctx context.Context, operation func(*dbus.Conn) (T, error)) (T, error) {
	var zero T
	conn, err := dbus.ConnectSessionBus(dbus.WithContext(ctx))
	if err != nil {
		return zero, err
	}
	defer conn.Close()
	return operation(conn)
}

func isUnknownObject(err error) bool {
	var dbusErr dbus.Error
	if errors.As(err, &dbusErr) {
		switch dbusErr.Name {
		case "org.freedesktop.DBus.Error.UnknownObject", "org.freedesktop.Secret.Error.NoSuchObject",
			"org.freedesktop.DBus.Error.UnknownMethod":
			return true
		}
	}
	return false
}

func (secretServiceBackend) LockState(ctx context.Context) string {
	state, err := withSecrets(ctx, func(conn *dbus.Conn) (string, error) {
		variant, err := conn.Object(secretsBusName, secretsDefaultAlias).GetProperty(secretsCollectionIfc + ".Locked")
		if err != nil {
			if isUnknownObject(err) {
				return LockMissing, nil
			}
			return LockUnknown, nil
		}
		locked, ok := variant.Value().(bool)
		if !ok {
			return LockUnknown, nil
		}
		if locked {
			return LockLocked, nil
		}
		return LockUnlocked, nil
	})
	if err != nil {
		return LockUnknown
	}
	return state
}

func openPlainSession(ctx context.Context, conn *dbus.Conn) (dbus.ObjectPath, error) {
	var output dbus.Variant
	var session dbus.ObjectPath
	err := conn.Object(secretsBusName, secretsPath).CallWithContext(ctx, secretsServiceIface+".OpenSession", 0,
		"plain", dbus.MakeVariant("")).Store(&output, &session)
	return session, err
}

func searchItems(ctx context.Context, conn *dbus.Conn, service, account string) ([]dbus.ObjectPath, error) {
	var items []dbus.ObjectPath
	err := conn.Object(secretsBusName, secretsDefaultAlias).CallWithContext(ctx, secretsCollectionIfc+".SearchItems", 0,
		map[string]string{"service": service, "username": account}).Store(&items)
	return items, err
}

func itemLocked(conn *dbus.Conn, item dbus.ObjectPath) (bool, error) {
	variant, err := conn.Object(secretsBusName, item).GetProperty(secretsItemIface + ".Locked")
	if err != nil {
		return false, err
	}
	locked, _ := variant.Value().(bool)
	return locked, nil
}

var errSecretLocked = errors.New("the Secret Service item is locked")

func (secretServiceBackend) Get(ctx context.Context, service, account string) (string, bool, error) {
	type result struct {
		value string
		ok    bool
	}
	found, err := withSecrets(ctx, func(conn *dbus.Conn) (result, error) {
		items, err := searchItems(ctx, conn, service, account)
		if err != nil || len(items) == 0 {
			return result{}, err
		}
		item := items[0]
		if locked, err := itemLocked(conn, item); err != nil {
			return result{}, err
		} else if locked {
			return result{}, errSecretLocked
		}
		session, err := openPlainSession(ctx, conn)
		if err != nil {
			return result{}, err
		}
		defer conn.Object(secretsBusName, session).Call("org.freedesktop.Secret.Session.Close", 0)
		var secret secretValue
		if err := conn.Object(secretsBusName, item).CallWithContext(ctx, secretsItemIface+".GetSecret", 0, session).Store(&secret); err != nil {
			return result{}, err
		}
		return result{value: string(secret.Value), ok: true}, nil
	})
	return found.value, found.ok, err
}

func (secretServiceBackend) Set(ctx context.Context, service, account, value string) error {
	_, err := withSecrets(ctx, func(conn *dbus.Conn) (struct{}, error) {
		session, err := openPlainSession(ctx, conn)
		if err != nil {
			return struct{}{}, err
		}
		defer conn.Object(secretsBusName, session).Call("org.freedesktop.Secret.Session.Close", 0)
		properties := map[string]dbus.Variant{
			secretsItemIface + ".Label": dbus.MakeVariant(fmt.Sprintf("Password for '%s' on '%s'", account, service)),
			secretsItemIface + ".Attributes": dbus.MakeVariant(map[string]string{
				"application": pythonKeyringAppID, "service": service, "username": account,
			}),
		}
		secret := secretValue{Session: session, Parameters: []byte{}, Value: []byte(value), ContentType: secretContentTypeText}
		var item, prompt dbus.ObjectPath
		if err := conn.Object(secretsBusName, secretsDefaultAlias).CallWithContext(ctx, secretsCollectionIfc+".CreateItem", 0,
			properties, secret, true).Store(&item, &prompt); err != nil {
			return struct{}{}, err
		}
		if prompt != "/" {
			// A prompt means the store wants a person; it is not answered here.
			conn.Object(secretsBusName, prompt).Call("org.freedesktop.Secret.Prompt.Dismiss", 0)
			return struct{}{}, errSecretLocked
		}
		return struct{}{}, nil
	})
	return err
}

func (secretServiceBackend) Delete(ctx context.Context, service, account string) (bool, error) {
	return withSecrets(ctx, func(conn *dbus.Conn) (bool, error) {
		items, err := searchItems(ctx, conn, service, account)
		if err != nil || len(items) == 0 {
			return false, err
		}
		var prompt dbus.ObjectPath
		if err := conn.Object(secretsBusName, items[0]).CallWithContext(ctx, secretsItemIface+".Delete", 0).Store(&prompt); err != nil {
			return false, err
		}
		if prompt != "/" {
			conn.Object(secretsBusName, prompt).Call("org.freedesktop.Secret.Prompt.Dismiss", 0)
			return false, errSecretLocked
		}
		return true, nil
	})
}

// List is secretServiceBackend's NativeLister: the default collection's items
// whose service attribute is service, and each one's username attribute. The
// attributes are readable while the item is locked, and no secret is read.
func (secretServiceBackend) List(ctx context.Context, service string) ([]string, error) {
	return withSecrets(ctx, func(conn *dbus.Conn) ([]string, error) {
		var items []dbus.ObjectPath
		if err := conn.Object(secretsBusName, secretsDefaultAlias).CallWithContext(ctx,
			secretsCollectionIfc+".SearchItems", 0, map[string]string{"service": service}).Store(&items); err != nil {
			return nil, err
		}
		accounts := make([]string, 0, len(items))
		for _, item := range items {
			variant, err := conn.Object(secretsBusName, item).GetProperty(secretsItemIface + ".Attributes")
			if err != nil {
				return nil, err
			}
			attributes, _ := variant.Value().(map[string]string)
			if attributes["service"] == service && attributes["username"] != "" {
				accounts = append(accounts, attributes["username"])
			}
		}
		return sortedOnce(accounts), nil
	})
}
