package main

import (
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"net/http"
	"time"

	"go.mau.fi/whatsmeow"
	"go.mau.fi/whatsmeow/types"
)

type historyRequest struct {
	ChatJID         string `json:"chat_jid"`
	Count           *int   `json:"count"`
	BeforeMessageID string `json:"before_message_id"`
}

func (store *MessageStore) storeHistoryChat(jid, name string, timestamp time.Time) error {
	_, err := store.db.Exec(`INSERT INTO chats (jid, name, last_message_time) VALUES (?, ?, ?)
		ON CONFLICT (jid) DO UPDATE SET
			name = COALESCE(NULLIF(chats.name, ''), excluded.name),
			last_message_time = CASE WHEN chats.last_message_time IS NULL
				OR substr(chats.last_message_time, 1, 19) < substr(excluded.last_message_time, 1, 19)
				THEN excluded.last_message_time ELSE chats.last_message_time END`, jid, name, timestamp)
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
	query += ` ORDER BY COALESCE(julianday(timestamp),
		julianday(substr(timestamp, 1, 19) || substr(timestamp, 21, 3) || ':' || substr(timestamp, 24, 2)),
		julianday(substr(timestamp, 1, 19))), id LIMIT 1`

	anchor := types.MessageInfo{MessageSource: types.MessageSource{Chat: jid}}
	err := db.QueryRowContext(ctx, query, args...).Scan(&anchor.ID, &anchor.Timestamp, &anchor.IsFromMe)
	return anchor, err
}

func handleHistoryRequest(client *whatsmeow.Client, db *sql.DB) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost {
			writeJSONError(w, http.StatusMethodNotAllowed, "Method not allowed")
			return
		}
		var req historyRequest
		if err := json.NewDecoder(http.MaxBytesReader(w, r.Body, 4096)).Decode(&req); err != nil {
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
		jid = resolveToPN(client, jid.ToNonAD())
		anchor, err := findHistoryAnchor(ctx, db, jid, req.BeforeMessageID)
		if errors.Is(err, sql.ErrNoRows) {
			writeJSONError(w, http.StatusNotFound, "No matching stored message to start the history request")
			return
		}
		if err != nil {
			writeJSONError(w, http.StatusInternalServerError, "Could not read the local history")
			return
		}
		if err := requestHistorySync(ctx, client, &anchor, count); err != nil {
			writeJSONError(w, http.StatusBadGateway, "WhatsApp did not accept the history request: "+err.Error())
			return
		}
		writeJSON(w, map[string]any{
			"status": "requested", "requested_count": count,
			"before_message_id": anchor.ID,
			"before":            anchor.Timestamp.Format(time.RFC3339),
		})
	}
}
