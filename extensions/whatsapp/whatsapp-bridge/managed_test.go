package main

import (
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

func TestManagedAPI(t *testing.T) {
	const host = "127.0.0.1:8081"
	handler := managedAPI(host, "test", http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.WriteHeader(http.StatusNoContent)
	}))
	for _, tt := range []struct {
		host, token, origin, contentType string
		want                             int
	}{
		{host, "", "", "application/json", 401},
		{"not-local.invalid", "test", "", "application/json", 403},
		{host, "test", "https://example.invalid", "application/json", 403},
		{host, "test", "", "text/plain", 415},
		{host, "test", "", "application/json; charset=utf-8", 204},
	} {
		req := httptest.NewRequest("POST", "https://"+tt.host+"/api/history", strings.NewReader("{}"))
		if tt.token != "" {
			req.Header.Set("Authorization", "Bearer "+tt.token)
		}
		if tt.origin != "" {
			req.Header.Set("Origin", tt.origin)
		}
		req.Header.Set("Content-Type", tt.contentType)
		reply := httptest.NewRecorder()
		handler.ServeHTTP(reply, req)
		if reply.Code != tt.want {
			t.Errorf("response %d, expected %d", reply.Code, tt.want)
		}
	}
}

func TestManagedOutbox(t *testing.T) {
	t.Setenv("WHATSAPP_MANAGED", "1")
	outbox, outside := t.TempDir(), t.TempDir()
	t.Setenv("WHATSAPP_OUTBOX", outbox)
	for _, dir := range []string{outbox, outside} {
		if err := os.WriteFile(filepath.Join(dir, "sample.txt"), []byte("fixture"), 0600); err != nil {
			t.Fatal(err)
		}
	}
	if data, err := readOutgoingMedia(filepath.Join(outbox, "sample.txt")); err != nil || string(data) != "fixture" {
		t.Fatalf("file inside outbox: %q, %v", data, err)
	}
	if _, err := readOutgoingMedia(filepath.Join(outside, "sample.txt")); err == nil {
		t.Fatal("input outside outbox was accepted")
	}
}
