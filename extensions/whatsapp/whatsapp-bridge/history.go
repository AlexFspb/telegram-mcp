package main

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"net/http"
	"strings"
	"sync"
	"time"

	"go.mau.fi/whatsmeow"
	"go.mau.fi/whatsmeow/types"
)

const historyWait = 30 * time.Second

type historyProgress struct {
	Status    string    `json:"status"`
	Requested time.Time `json:"requested_at,omitzero"`
	Received  time.Time `json:"received_at,omitzero"`
	Count     int       `json:"received_count"`
	Message   string    `json:"message,omitempty"`
	usedLID   bool
}

func historyAnchorRequired() historyProgress {
	return historyProgress{
		Status:  "anchor_required",
		Message: "To request older history, the bridge needs a real message from this chat. Keep it connected and retry after a new message arrives.",
	}
}

var historyRequests = struct {
	sync.Mutex
	chats map[string]historyProgress
}{chats: make(map[string]historyProgress)}

func trackHistoryBatch(chat string, count int) {
	historyRequests.Lock()
	defer historyRequests.Unlock()
	if entry, exists := historyRequests.chats[chat]; exists {
		entry.Status = "received"
		entry.Received = time.Now()
		entry.Count += count
		historyRequests.chats[chat] = entry
	}
}

func beginHistoryRequest(chat string, canUseLID bool) (historyProgress, bool) {
	historyRequests.Lock()
	defer historyRequests.Unlock()
	now := time.Now()
	for jid, old := range historyRequests.chats {
		if now.Sub(old.Requested) > time.Hour {
			delete(historyRequests.chats, jid)
		}
	}
	previous := historyRequests.chats[chat]
	if now.Sub(previous.Requested) < historyWait {
		return previous, false
	}
	retryLID := canUseLID && !previous.Requested.IsZero() && previous.Count == 0 && !previous.usedLID
	entry := historyProgress{Status: "requested", Requested: now, usedLID: retryLID}
	historyRequests.chats[chat] = entry
	return entry, true
}

func historyTimestamp(column string) string {
	return `COALESCE(julianday(` + column + `),
		julianday(substr(` + column + `, 1, 19) || substr(` + column + `, 21, 3) || ':' || substr(` + column + `, 24, 2)),
		julianday(substr(` + column + `, 1, 19)))`
}

type historyRequest struct {
	ChatJID         string                `json:"chat_jid"`
	Count           *int                  `json:"count"`
	BeforeMessageID string                `json:"before_message_id"`
	DesktopAnchor   *desktopHistoryAnchor `json:"desktop_anchor"`
}

type desktopHistoryAnchor struct {
	ID        string `json:"id"`
	Timestamp int64  `json:"timestamp"`
}

func (anchor *desktopHistoryAnchor) messageInfo(jid types.JID, now time.Time) (types.MessageInfo, bool) {
	if anchor == nil || jid.Server != types.GroupServer || len(anchor.ID) < 8 || len(anchor.ID) > 80 ||
		strings.IndexFunc(anchor.ID, func(r rune) bool {
			return !(r >= 'A' && r <= 'Z' || r >= 'a' && r <= 'z' || r >= '0' && r <= '9')
		}) != -1 || anchor.Timestamp <= 0 || anchor.Timestamp > now.Add(5*time.Minute).Unix() {
		return types.MessageInfo{}, false
	}
	return types.MessageInfo{
		MessageSource: types.MessageSource{Chat: jid, IsGroup: true},
		ID:            anchor.ID, Timestamp: time.Unix(anchor.Timestamp, 0),
	}, true
}

func (store *MessageStore) rememberHistoryAnchor(jid string, id string, timestamp int64, fromMe bool) error {
	_, err := store.db.Exec(`INSERT INTO history_anchors (chat_jid, id, timestamp, is_from_me)
		VALUES (?, ?, ?, ?) ON CONFLICT(chat_jid) DO UPDATE SET
		id=excluded.id, timestamp=excluded.timestamp, is_from_me=excluded.is_from_me
		WHERE excluded.timestamp > history_anchors.timestamp`, jid, id, timestamp, fromMe)
	return err
}

func findKnownHistoryAnchor(ctx context.Context, db *sql.DB, jid types.JID, messageID string) (types.MessageInfo, error) {
	anchor, err := findHistoryAnchor(ctx, db, jid, messageID)
	if !errors.Is(err, sql.ErrNoRows) || messageID != "" {
		return anchor, err
	}
	var timestamp int64
	err = db.QueryRowContext(ctx, `SELECT id, timestamp, is_from_me FROM history_anchors WHERE chat_jid=?`, jid.String()).
		Scan(&anchor.ID, &timestamp, &anchor.IsFromMe)
	anchor.Timestamp = time.Unix(timestamp, 0)
	return anchor, err
}

func (store *MessageStore) storeHistoryChat(jid, name string, timestamp time.Time) error {
	_, err := store.db.Exec(`INSERT INTO chats (jid, name, last_message_time) VALUES (?, ?, ?)
		ON CONFLICT (jid) DO UPDATE SET
			name = COALESCE(NULLIF(chats.name, ''), excluded.name),
			last_message_time = CASE WHEN chats.last_message_time IS NULL OR `+
		historyTimestamp("chats.last_message_time")+" < "+historyTimestamp("excluded.last_message_time")+
		` THEN excluded.last_message_time ELSE chats.last_message_time END`, jid, name, timestamp)
	return err
}

func findHistoryAnchor(ctx context.Context, db *sql.DB, jid types.JID, messageID string) (types.MessageInfo, error) {
	query := `SELECT id, timestamp, is_from_me FROM messages
		WHERE chat_jid = ? AND id != '' AND timestamp IS NOT NULL`
	args := []any{jid.String()}
	if messageID != "" {
		query += " AND id = ?"
		args = append(args, messageID)
	}
	// Legacy modernc timestamps can include a zone name following the offset.
	// SQLite needs the zone-free portion when julianday cannot parse the whole value.
	query += " ORDER BY " + historyTimestamp("timestamp") + ", id LIMIT 1"

	anchor := types.MessageInfo{MessageSource: types.MessageSource{Chat: jid}}
	err := db.QueryRowContext(ctx, query, args...).Scan(&anchor.ID, &anchor.Timestamp, &anchor.IsFromMe)
	return anchor, err
}

func getHistoryProgress(ctx context.Context, db *sql.DB, jid types.JID) (historyProgress, error) {
	historyRequests.Lock()
	entry, found := historyRequests.chats[jid.String()]
	historyRequests.Unlock()
	if found {
		if entry.Status == "requested" && time.Since(entry.Requested) >= historyWait {
			entry.Status = "no_response"
		}
		return entry, nil
	}
	var hasAnchor bool
	err := db.QueryRowContext(ctx, `SELECT EXISTS(
		SELECT 1 FROM messages WHERE chat_jid = ? AND id != '' AND timestamp IS NOT NULL
		UNION ALL SELECT 1 FROM history_anchors WHERE chat_jid = ?
	)`, jid.String(), jid.String()).Scan(&hasAnchor)
	if err != nil {
		return historyProgress{}, err
	}
	if !hasAnchor {
		return historyAnchorRequired(), nil
	}
	return historyProgress{Status: "idle"}, nil
}

func handleHistoryRequest(client *whatsmeow.Client, db *sql.DB) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost && r.Method != http.MethodGet {
			writeJSONError(w, http.StatusMethodNotAllowed, "Method not allowed")
			return
		}
		var req historyRequest
		if r.Method == http.MethodGet {
			req.ChatJID = r.URL.Query().Get("chat_jid")
		} else if err := json.NewDecoder(http.MaxBytesReader(w, r.Body, 4096)).Decode(&req); err != nil {
			writeJSONError(w, http.StatusBadRequest, "Invalid history request")
			return
		}
		jid, err := types.ParseJID(req.ChatJID)
		if err != nil || jid.User == "" || (jid.Server != types.GroupServer && jid.Server != types.DefaultUserServer && jid.Server != types.HiddenUserServer) {
			writeJSONError(w, http.StatusBadRequest, "A group or personal chat JID is required")
			return
		}
		count := 50
		if req.Count != nil {
			count = *req.Count
		}
		if count < 1 || count > 100 {
			writeJSONError(w, http.StatusBadRequest, "Count must be between 1 and 100")
			return
		}
		if client == nil || !client.IsConnected() || !client.IsLoggedIn() {
			writeJSONError(w, http.StatusServiceUnavailable, "WhatsApp bridge is not connected")
			return
		}
		ctx, cancel := context.WithTimeout(r.Context(), 20*time.Second)
		defer cancel()
		wireJID := jid.ToNonAD()
		jid = resolveToPN(client, jid.ToNonAD())
		if r.Method == http.MethodGet {
			entry, err := getHistoryProgress(ctx, db, jid)
			if err != nil {
				writeJSONError(w, http.StatusInternalServerError, "Could not read the local history")
				return
			}
			writeJSON(w, entry)
			return
		}
		anchor, err := findKnownHistoryAnchor(ctx, db, jid, req.BeforeMessageID)
		anchorSource := "bridge"
		if errors.Is(err, sql.ErrNoRows) && req.BeforeMessageID == "" && managedBridge() {
			if candidate, ok := req.DesktopAnchor.messageInfo(jid, time.Now()); ok {
				anchor, err = candidate, nil
				anchorSource = "whatsapp_desktop"
			}
		}
		if errors.Is(err, sql.ErrNoRows) {
			if req.BeforeMessageID != "" {
				writeJSONError(w, http.StatusNotFound, "The requested before_message_id is not stored in this chat")
				return
			}
			writeJSON(w, historyAnchorRequired())
			return
		}
		if err != nil {
			writeJSONError(w, http.StatusInternalServerError, "Could not read the local history")
			return
		}
		lid := types.EmptyJID
		if wireJID.Server == types.DefaultUserServer {
			lid, _ = client.Store.LIDs.GetLIDForPN(ctx, wireJID)
		}
		entry, allowed := beginHistoryRequest(jid.String(), !lid.IsEmpty())
		if !allowed {
			w.Header().Set("Retry-After", "30")
			writeJSONError(w, http.StatusTooManyRequests, "Wait 30 seconds between requests for this chat")
			return
		}
		if entry.usedLID {
			wireJID = lid
		}
		anchor.Chat = wireJID
		if err := requestHistorySync(ctx, client, &anchor, count); err != nil {
			historyRequests.Lock()
			entry.Status = "send_failed"
			historyRequests.chats[jid.String()] = entry
			historyRequests.Unlock()
			writeJSONError(w, http.StatusBadGateway, "WhatsApp did not accept the history request: "+err.Error())
			return
		}
		writeJSON(w, map[string]any{
			"status": "requested", "requested_count": count,
			"before_message_id": anchor.ID,
			"before":            anchor.Timestamp.Format(time.RFC3339),
			"anchor_source":     anchorSource,
		})
	}
}
