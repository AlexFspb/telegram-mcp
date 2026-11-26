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

func TestHistoryRequestSuppressesDuplicateAndTracksBatch(t *testing.T) {
	const chat = "history-request-test@g.us"
	if _, allowed := beginHistoryRequest(chat, false); !allowed {
		t.Fatal("first history request was rejected")
	}
	if _, allowed := beginHistoryRequest(chat, false); allowed {
		t.Fatal("duplicate history request was accepted")
	}
	trackHistoryBatch(chat, 5)
	entry, allowed := beginHistoryRequest(chat, false)
	if allowed || entry.Status != "received" || entry.Count != 5 {
		t.Fatalf("unexpected progress: %+v", entry)
	}
}

func TestHistoryProgressWaitsForAStoredAnchor(t *testing.T) {
	store := setupPollStore(t)
	jid := types.NewJID("history-empty-test", types.GroupServer)
	when := time.Now()
	if err := store.StoreChat(jid.String(), "fixture", when); err != nil {
		t.Fatal(err)
	}
	ctx := context.Background()
	progress, err := getHistoryProgress(ctx, store.db, jid)
	if err != nil || progress.Status != "anchor_required" || progress.Message == "" {
		t.Fatalf("expected instructions for a missing anchor: %+v, %v", progress, err)
	}
	if err := store.StoreMessage("first-message", jid.String(), "sender", "content", when,
		false, "", "", "", nil, nil, nil, 0); err != nil {
		t.Fatal(err)
	}
	progress, err = getHistoryProgress(ctx, store.db, jid)
	if err != nil || progress.Status != "idle" {
		t.Fatalf("expected idle once an anchor arrives: %+v, %v", progress, err)
	}
}

func TestDesktopHistoryAnchorRequiresAGroupAndValidMetadata(t *testing.T) {
	now := time.Now()
	jid := types.NewJID("fixture", types.GroupServer)
	anchor := &desktopHistoryAnchor{ID: "GROUP1234", Timestamp: now.Unix()}
	info, ok := anchor.messageInfo(jid, now)
	if !ok || info.Chat != jid || info.IsFromMe || info.ID != anchor.ID {
		t.Fatalf("unexpected desktop anchor: %+v", info)
	}
	if _, ok := anchor.messageInfo(types.NewJID("fixture", types.DefaultUserServer), now); ok {
		t.Fatal("accepted a desktop cursor for a private chat")
	}
	anchor.Timestamp = now.Add(time.Hour).Unix()
	if _, ok := anchor.messageInfo(jid, now); ok {
		t.Fatal("accepted a future timestamp")
	}
}

func TestHistoryKeepsCachedAttachmentAndSender(t *testing.T) {
	store := setupPollStore(t)
	const chat, message = "history-store-test@g.us", "test-image"
	now := time.Now()
	if err := store.StoreChat(chat, "fixture", now); err != nil {
		t.Fatal(err)
	}
	if err := store.StoreMessage(message, chat, "author", "caption", now, false,
		"image", "image_legacy.jpg", "https://example.invalid/photo", nil, nil, nil, 70); err != nil {
		t.Fatal(err)
	}
	if err := store.StoreMessage(message, chat, "", "", now, false,
		"image", "image.jpg", "", nil, nil, nil, 0); err != nil {
		t.Fatal(err)
	}
	var author, body, name, url string
	var size int
	err := store.db.QueryRow("SELECT sender, content, filename, url, file_length FROM messages WHERE id=?", message).
		Scan(&author, &body, &name, &url, &size)
	if err != nil || author != "author" || body != "caption" || name != "image_legacy.jpg" ||
		url != "https://example.invalid/photo" || size != 70 {
		t.Fatalf("history changed existing attachment or author: %q %q %q %q %d, %v",
			author, body, name, url, size, err)
	}
}
