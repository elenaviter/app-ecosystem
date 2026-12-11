package conformance

import (
	"bufio"
	"bytes"
	"crypto/sha1"
	"encoding/base64"
	"encoding/binary"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"strings"
	"sync"
	"testing"
)

// The board's Data Bus as the relay meets it: Socket.IO (protocol 5) over
// Engine.IO (protocol 4) on a WebSocket at /socket.io/. The relay presents
// its Card in the namespace handshake, publishes each operation with
// data_bus.publish and an acknowledgement, and reads the operation's outcome
// from a chat_service event. This fake speaks only that much, with no
// dependency beyond the standard library.

// busPublish is one operation the relay published, as the board received it.
type busPublish struct {
	MessageID      string         `json:"message_id"`
	Subject        string         `json:"subject"`
	ObjectRef      string         `json:"object_ref"`
	IdempotencyKey string         `json:"idempotency_key"`
	Payload        map[string]any `json:"payload"`
}

// busOutcome is the board's answer to one publish: the receipt's data for a
// result, or the error's fields for an error.
type busOutcome struct {
	Error bool
	Data  map[string]any
}

// dataBus records every admission and publish. Its handler scripts the
// board's answer per operation; with none, every operation is refused with
// conformance_unscripted so a case sees exactly what it did not expect.
type dataBus struct {
	t         *testing.T
	bearer    string
	refusal   string
	mu        sync.Mutex
	admitted  int
	refused   []string
	publishes []busPublish
	events    []string
	handle    func(busPublish) busOutcome
}

func newDataBus(t *testing.T, bearer string) *dataBus {
	return &dataBus{t: t, bearer: bearer, refusal: "delegated_card_refused"}
}

// revoke makes the board refuse the Card from now on with code, as a board
// does once its owner revoked or replaced it.
func (b *dataBus) revoke(code string) {
	b.mu.Lock()
	defer b.mu.Unlock()
	b.bearer, b.refusal = "", code
}

func (b *dataBus) script(handle func(busPublish) busOutcome) {
	b.mu.Lock()
	defer b.mu.Unlock()
	b.handle = handle
}

func (b *dataBus) snapshot() (admitted int, refused []string, publishes []busPublish, events []string) {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.admitted, append([]string(nil), b.refused...), append([]busPublish(nil), b.publishes...), append([]string(nil), b.events...)
}

func (b *dataBus) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	if !strings.EqualFold(r.Header.Get("Upgrade"), "websocket") || r.URL.Query().Get("EIO") != "4" {
		http.Error(w, "this board speaks Engine.IO 4 over WebSocket only", http.StatusBadRequest)
		return
	}
	conn, err := acceptWebSocket(w, r)
	if err != nil {
		b.t.Errorf("data bus: %v", err)
		return
	}
	defer conn.close()
	if err := conn.writeText(`0{"sid":"conformance-engine","upgrades":[],"pingInterval":25000,"pingTimeout":20000,"maxPayload":1000000}`); err != nil {
		return
	}
	admitted := false
	for {
		message, err := conn.readText()
		if err != nil {
			return
		}
		switch {
		case message == "3": // a pong; this fake never pings
		case message == "2":
			_ = conn.writeText("3")
		case strings.HasPrefix(message, "4"):
			if !b.socketPacket(conn, message[1:], &admitted) {
				return
			}
		}
	}
}

// socketPacket handles one Socket.IO packet; false ends the connection.
func (b *dataBus) socketPacket(conn *webSocket, packet string, admitted *bool) bool {
	if packet == "" {
		return true
	}
	kind, rest := packet[0], packet[1:]
	namespace := "/"
	if strings.HasPrefix(rest, "/") {
		end := strings.IndexByte(rest, ',')
		if end < 0 {
			namespace, rest = rest, ""
		} else {
			namespace, rest = rest[:end], rest[end+1:]
		}
	}
	prefix := ""
	if namespace != "/" {
		prefix = namespace + ","
	}
	switch kind {
	case '0': // namespace connect, with the Card in its auth
		var auth map[string]any
		_ = json.Unmarshal([]byte(rest), &auth)
		bearer, _ := auth["delegated_bearer_token"].(string)
		b.mu.Lock()
		refusal := b.refusal
		if b.bearer != "" && bearer == b.bearer && auth["client_role"] == "service" {
			b.admitted++
			*admitted = true
		} else {
			b.refused = append(b.refused, fmt.Sprintf("bearer_match=%v client_role=%v", bearer == b.bearer, auth["client_role"]))
		}
		b.mu.Unlock()
		if !*admitted {
			body, _ := json.Marshal(map[string]any{
				"message": refusal,
				"data":    map[string]any{"code": refusal, "reason": "The board refused this Card."},
			})
			_ = conn.writeText("44" + prefix + string(body))
			return true
		}
		return conn.writeText("40"+prefix+`{"sid":"conformance-socket"}`) == nil
	case '1': // namespace disconnect
		return false
	case '2': // an event, with an acknowledgement id when the client waits for one
		digits := 0
		for digits < len(rest) && rest[digits] >= '0' && rest[digits] <= '9' {
			digits++
		}
		ackID, body := rest[:digits], rest[digits:]
		var args []json.RawMessage
		if err := json.Unmarshal([]byte(body), &args); err != nil || len(args) == 0 {
			b.t.Errorf("data bus: malformed event %q", packet)
			return false
		}
		var event string
		_ = json.Unmarshal(args[0], &event)
		if !*admitted {
			b.t.Errorf("data bus: event %q before admission", event)
			return false
		}
		ack, outcomes := b.event(event, args[1:])
		if ackID != "" {
			reply, _ := json.Marshal([]any{ack})
			if conn.writeText("43"+prefix+ackID+string(reply)) != nil {
				return false
			}
		}
		for _, outcome := range outcomes {
			push, _ := json.Marshal([]any{"chat_service", outcome})
			if conn.writeText("42"+prefix+string(push)) != nil {
				return false
			}
		}
		return true
	}
	return true
}

// event answers one client event: its acknowledgement and the service events
// that follow it.
func (b *dataBus) event(name string, args []json.RawMessage) (any, []map[string]any) {
	b.mu.Lock()
	b.events = append(b.events, name)
	handle := b.handle
	b.mu.Unlock()
	if name != "data_bus.publish" || len(args) == 0 {
		return map[string]any{"ok": false, "error": "conformance_unscripted"}, nil
	}
	var batch struct {
		Messages []busPublish `json:"messages"`
	}
	if err := json.Unmarshal(args[0], &batch); err != nil {
		b.t.Errorf("data bus: malformed publish: %v", err)
	}
	accepted := []map[string]any{}
	var outcomes []map[string]any
	for _, message := range batch.Messages {
		b.mu.Lock()
		b.publishes = append(b.publishes, message)
		b.mu.Unlock()
		accepted = append(accepted, map[string]any{"message_id": message.MessageID})
		outcome := busOutcome{Error: true, Data: map[string]any{"code": "conformance_unscripted", "message": "No answer is scripted for " + message.Subject + "."}}
		if handle != nil {
			outcome = handle(message)
		}
		kind := "kdcube.data_bus.result"
		if outcome.Error {
			kind = "kdcube.data_bus.error"
		}
		outcomes = append(outcomes, map[string]any{
			"type": kind,
			"data": map[string]any{
				"message_id": message.MessageID,
				"subject":    message.Subject,
				"object_ref": message.ObjectRef,
				"data":       outcome.Data,
			},
		})
	}
	return map[string]any{"status": "accepted", "accepted": accepted}, outcomes
}

// webSocket is the server side of one RFC 6455 connection, text frames only.
type webSocket struct {
	conn   net.Conn
	reader *bufio.Reader
	write  sync.Mutex
}

func acceptWebSocket(w http.ResponseWriter, r *http.Request) (*webSocket, error) {
	key := r.Header.Get("Sec-WebSocket-Key")
	if key == "" {
		http.Error(w, "missing Sec-WebSocket-Key", http.StatusBadRequest)
		return nil, errors.New("upgrade without a key")
	}
	hijacker, ok := w.(http.Hijacker)
	if !ok {
		return nil, errors.New("the server cannot hand over the connection")
	}
	conn, buffered, err := hijacker.Hijack()
	if err != nil {
		return nil, err
	}
	sum := sha1.Sum([]byte(key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"))
	accept := base64.StdEncoding.EncodeToString(sum[:])
	if _, err := buffered.WriteString("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: " + accept + "\r\n\r\n"); err != nil {
		conn.Close()
		return nil, err
	}
	if err := buffered.Flush(); err != nil {
		conn.Close()
		return nil, err
	}
	return &webSocket{conn: conn, reader: buffered.Reader}, nil
}

func (s *webSocket) close() {
	s.write.Lock()
	_, _ = s.conn.Write([]byte{0x88, 0})
	s.write.Unlock()
	s.conn.Close()
}

// readText returns the next complete text message, answering pings and
// joining fragments on the way.
func (s *webSocket) readText() (string, error) {
	var message []byte
	for {
		header := make([]byte, 2)
		if _, err := io.ReadFull(s.reader, header); err != nil {
			return "", err
		}
		final, opcode := header[0]&0x80 != 0, header[0]&0x0f
		masked, length := header[1]&0x80 != 0, uint64(header[1]&0x7f)
		switch length {
		case 126:
			extended := make([]byte, 2)
			if _, err := io.ReadFull(s.reader, extended); err != nil {
				return "", err
			}
			length = uint64(binary.BigEndian.Uint16(extended))
		case 127:
			extended := make([]byte, 8)
			if _, err := io.ReadFull(s.reader, extended); err != nil {
				return "", err
			}
			length = binary.BigEndian.Uint64(extended)
		}
		if length > 1<<24 {
			return "", fmt.Errorf("frame of %d bytes", length)
		}
		var mask [4]byte
		if masked {
			if _, err := io.ReadFull(s.reader, mask[:]); err != nil {
				return "", err
			}
		}
		payload := make([]byte, length)
		if _, err := io.ReadFull(s.reader, payload); err != nil {
			return "", err
		}
		if masked {
			for i := range payload {
				payload[i] ^= mask[i%4]
			}
		}
		switch opcode {
		case 0x8:
			return "", io.EOF
		case 0x9:
			if err := s.frame(0xA, payload); err != nil {
				return "", err
			}
			continue
		case 0xA:
			continue
		case 0x0, 0x1:
			message = append(message, payload...)
			if final {
				return string(message), nil
			}
		default:
			return "", fmt.Errorf("unsupported opcode %d", opcode)
		}
	}
}

func (s *webSocket) writeText(message string) error { return s.frame(0x1, []byte(message)) }

func (s *webSocket) frame(opcode byte, payload []byte) error {
	var header bytes.Buffer
	header.WriteByte(0x80 | opcode)
	switch n := len(payload); {
	case n < 126:
		header.WriteByte(byte(n))
	case n < 1<<16:
		header.WriteByte(126)
		_ = binary.Write(&header, binary.BigEndian, uint16(n))
	default:
		header.WriteByte(127)
		_ = binary.Write(&header, binary.BigEndian, uint64(n))
	}
	s.write.Lock()
	defer s.write.Unlock()
	if _, err := s.conn.Write(append(header.Bytes(), payload...)); err != nil {
		return err
	}
	return nil
}

// answer scripts the board to apply each named Project Board operation with
// the given object, and to refuse every other one as unscripted.
func (b *dataBus) answer(objects map[string]map[string]any) {
	b.script(func(message busPublish) busOutcome {
		operation, _ := message.Payload["operation"].(string)
		object, ok := objects[operation]
		if !ok {
			return busOutcome{Error: true, Data: map[string]any{"code": "conformance_unscripted", "message": "No answer is scripted for " + operation + "."}}
		}
		return busOutcome{Data: map[string]any{"ok": true, "operation": operation, "object": object}}
	})
}
