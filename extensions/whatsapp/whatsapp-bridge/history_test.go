package main

import (
	"context"
	"database/sql"
	"errors"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"go.mau.fi/whatsmeow/types"
)

func TestFindHistoryAnchor(t *testing.T) {
	db, err := sql.Open("sqlite3", ":memory:")
	if err != nil {
		t.Fatal(err)
	}
	defer db.Close()
	_, err = db.Exec(`CREATE TABLE messages (id TEXT, chat_jid TEXT, timestamp TIMESTAMP, is_from_me BOOLEAN)`)
	if err != nil {
		t.Fatal(err)
	}
	jid := types.NewJID("history-test", types.GroupServer)
	firstTime := time.Date(2026, time.November, 14, 15, 30, 0, 0, time.FixedZone("CET", 3600))
	secondTime := firstTime.Add(time.Minute).UTC()
	for _, row := range [][]any{
		{"first", jid.String(), firstTime, false},
		{"second", jid.String(), secondTime, true},
		{"other", "other@g.us", firstTime.Add(-time.Hour), false},
	} {
		if _, err := db.Exec("INSERT INTO messages VALUES (?, ?, ?, ?)", row...); err != nil {
			t.Fatal(err)
		}
	}
	first, err := findHistoryAnchor(context.Background(), db, jid, "")
	if err != nil || first.ID != "first" || !first.Timestamp.Equal(firstTime) {
		t.Fatalf("oldest anchor: %+v, %v", first, err)
	}
	second, err := findHistoryAnchor(context.Background(), db, jid, "second")
	if err != nil || second.ID != "second" || !second.IsFromMe || !second.Timestamp.Equal(secondTime) {
		t.Fatalf("explicit anchor: %+v, %v", second, err)
	}
	if _, err := findHistoryAnchor(context.Background(), db, jid, "other"); !errors.Is(err, sql.ErrNoRows) {
		t.Fatalf("anchor from another chat: %v", err)
	}
}

func TestHistoryRequestValidation(t *testing.T) {
	handler := handleHistoryRequest(nil, nil)
	for _, tc := range []struct {
		body string
		code int
	}{
		{`{"chat_jid":"history-test@g.us","count":0}`, http.StatusBadRequest},
		{`{"chat_jid":"history-test@g.us","count":101}`, http.StatusBadRequest},
		{`{"chat_jid":"status@broadcast"}`, http.StatusBadRequest},
		{`{"chat_jid":"history-test@g.us"}`, http.StatusServiceUnavailable},
	} {
		response := httptest.NewRecorder()
		handler.ServeHTTP(response, httptest.NewRequest(http.MethodPost, "/api/history", strings.NewReader(tc.body)))
		if response.Code != tc.code {
			t.Errorf("status for %s = %d, want %d", tc.body, response.Code, tc.code)
		}
	}
}
