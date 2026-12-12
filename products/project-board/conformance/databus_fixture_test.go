package conformance

import (
	"bufio"
	"bytes"
	"crypto/sha1"
	"crypto/sha256"
	"encoding/base64"
	"encoding/binary"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/url"
	"strings"
	"sync"
	"testing"
	"time"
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

// The bundle the fake board is, from setup's endpoint: tenant, project and
// bundle id, as KDCube names a bundle resource.
const (
	busTenant  = "example"
	busProject = "sample"
	busBundle  = "problem-board@1-0"
	// busRejected is what python-socketio answers when the connect handler
	// returns False, as KDCube's ingress does for every refused Card: no code.
	busRejected = `{"message":"Connection rejected by server"}`
	// busIngressSchema is KDCube's publish acknowledgement schema.
	busIngressSchema = "kdcube.data_bus.ingress.v1"
)

// workerPartition is the Data Bus partition the board allows a Card to
// publish on: the worker stream of its principal, card:<access_id>.
func workerPartition(accessID string) string {
	digest := sha256.Sum256([]byte("card:" + accessID))
	return "work:worker-stream:" + hex.EncodeToString(digest[:])[:32]
}

// admissionProblem is why KDCube's ingress refuses a Card's connect, or "":
// one delegated bearer with no other credential beside it (an empty value is
// absent), this bundle's tenant, project and bundle id, and a
// delegated_resource whose decoded path names this bundle
// (delegated_data_bus_auth.py, chat.py _handle_connect). The server stores
// client_role and never refuses on it.
func admissionProblem(auth map[string]any, bearer string) string {
	present := func(name string) bool {
		value, ok := auth[name]
		if !ok || value == nil {
			return false
		}
		text, isText := value.(string)
		return !isText || text != ""
	}
	given, _ := auth["delegated_bearer_token"].(string)
	switch {
	case given == "" || bearer == "" || given != bearer:
		return "bearer"
	case present("federated_token") || present("federated_data_bus_token") || present("data_bus_token") ||
		present("user_session_id"):
		return "ambiguous_credentials"
	case auth["tenant"] != busTenant || auth["project"] != busProject || auth["bundle_id"] != busBundle:
		return "bundle_scope"
	}
	resource, _ := auth["delegated_resource"].(string)
	parsed, err := url.Parse(resource)
	if err != nil || (parsed.Scheme != "http" && parsed.Scheme != "https") || parsed.Host == "" ||
		parsed.RawQuery != "" || parsed.ForceQuery || parsed.Fragment != "" {
		return "delegated_resource"
	}
	var segments []string
	for _, part := range strings.Split(parsed.EscapedPath(), "/") {
		if part == "" {
			continue
		}
		decoded, err := url.PathUnescape(part)
		if err != nil {
			return "delegated_resource"
		}
		segments = append(segments, decoded)
	}
	if len(segments) < 6 || segments[0] != "api" || segments[1] != "integrations" || segments[2] != "bundles" ||
		segments[3] != busTenant || segments[4] != busProject || segments[5] != busBundle {
		return "delegated_resource"
	}
	return ""
}

// dataBus records every admission and publish. Its handler scripts the
// board's answer per operation; with none, every operation is refused with
// conformance_unscripted so a case sees exactly what it did not expect.
type dataBus struct {
	t         *testing.T
	bearer    string
	accessID  string
	mu        sync.Mutex
	admitted  int
	refused   []string
	publishes []busPublish
	events    []string
	handle    func(busPublish) busOutcome
}

func newDataBus(t *testing.T, bearer string) *dataBus {
	return &dataBus{t: t, bearer: bearer, accessID: "conformance-card"}
}

// refuseCards makes the board refuse every Card on its Data Bus from now on,
// as KDCube's ingress does: a bare connection rejection with no code.
func (b *dataBus) refuseCards() {
	b.mu.Lock()
	defer b.mu.Unlock()
	b.bearer = ""
}

// admitOnly makes the board admit only bearer from now on: the Card's session was re-minted, and the bearer it
// replaced is refused.
func (b *dataBus) admitOnly(bearer string) {
	b.mu.Lock()
	defer b.mu.Unlock()
	b.bearer = bearer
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
	if err != nil { // recorded, never t.Errorf from this server goroutine; a case reads refused
		b.mu.Lock()
		b.refused = append(b.refused, "websocket_handshake")
		b.mu.Unlock()
		return
	}
	defer conn.close()
	// a client that stops talking never holds this server goroutine
	_ = conn.conn.SetReadDeadline(time.Now().Add(30 * time.Second))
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
		b.mu.Lock()
		problem := admissionProblem(auth, b.bearer)
		if problem == "" {
			b.admitted++
			*admitted = true
		} else {
			b.refused = append(b.refused, problem)
		}
		b.mu.Unlock()
		if !*admitted {
			_ = conn.writeText("44" + prefix + busRejected)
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
			b.mu.Lock()
			b.refused = append(b.refused, "malformed_event")
			b.mu.Unlock()
			return false
		}
		var event string
		_ = json.Unmarshal(args[0], &event)
		if !*admitted {
			b.mu.Lock()
			b.refused = append(b.refused, "event_before_admission:"+event)
			b.mu.Unlock()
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
		BundleID string       `json:"bundle_id"`
		Messages []busPublish `json:"messages"`
	}
	rejected := func(reason string) map[string]any {
		return map[string]any{"schema": busIngressSchema, "status": "rejected", "accepted": []any{},
			"rejected": []any{map[string]any{"index": nil, "error": reason}}}
	}
	if err := json.Unmarshal(args[0], &batch); err != nil {
		return rejected("payload must be an object"), nil
	}
	if batch.BundleID != busBundle {
		return rejected("bundle_id is not this bundle"), nil
	}
	if len(batch.Messages) == 0 {
		return rejected("messages[] is required"), nil
	}
	b.mu.Lock()
	partition := workerPartition(b.accessID)
	b.mu.Unlock()
	accepted := []map[string]any{}
	var outcomes []map[string]any
	for index, message := range batch.Messages {
		b.mu.Lock()
		b.publishes = append(b.publishes, message)
		b.mu.Unlock()
		accepted = append(accepted, map[string]any{"message_id": message.MessageID, "stream_id": fmt.Sprintf("1-%d", index)})
		outcome := busOutcome{Error: true, Data: map[string]any{"code": "conformance_unscripted", "message": "No answer is scripted for " + message.Subject + "."}}
		switch {
		case message.ObjectRef != partition:
			// the board's handler: the Card publishes only on its own worker stream
			// a 403 the board carries in details.domain_status (entrypoint.py problem_board_command)
			outcome = busOutcome{Error: true, Data: map[string]any{"code": "work_worker_stream_partition_denied",
				"message": "The worker stream partition does not belong to this card.",
				"details": map[string]any{"domain_status": 403}}}
		case handle != nil:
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
	return map[string]any{"schema": busIngressSchema, "status": "accepted", "accepted": accepted, "rejected": []any{}}, outcomes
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
	b.script(answerWith(objects))
}

// answerWith is answer's handler, for a case that wraps it to check a
// publish at the moment it arrives.
func answerWith(objects map[string]map[string]any) func(busPublish) busOutcome {
	return func(message busPublish) busOutcome {
		operation, _ := message.Payload["operation"].(string)
		object, ok := objects[operation]
		if !ok {
			return busOutcome{Error: true, Data: map[string]any{"code": "conformance_unscripted", "message": "No answer is scripted for " + operation + "."}}
		}
		return busOutcome{Data: map[string]any{"ok": true, "operation": operation, "object": object}}
	}
}
