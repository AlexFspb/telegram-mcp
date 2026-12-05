package main

import (
	"context"
	"io"
	"net/http"
	"strings"
	"testing"

	"go.mau.fi/whatsmeow"
	"go.mau.fi/whatsmeow/store"
	"go.mau.fi/whatsmeow/types"
	"go.mau.fi/whatsmeow/types/events"
)

type mediaTestTransport func(*http.Request) (*http.Response, error)

func (f mediaTestTransport) RoundTrip(r *http.Request) (*http.Response, error) { return f(r) }

func TestDownloadsUseExactSignedMediaURL(t *testing.T) {
	const signed = "https://mmg.whatsapp.net/o1/v/t24/sample.enc?oh=demo%2fsign&oe=deadbeef&ccb=9-4"
	client := whatsmeow.NewClient(&store.Device{}, nil)
	client.SetMediaHTTPClient(&http.Client{Transport: mediaTestTransport(func(r *http.Request) (*http.Response, error) {
		if r.Method != http.MethodGet || r.URL.String() != signed {
			t.Fatalf("signed media URL was changed: %s %s", r.Method, r.URL)
		}
		return &http.Response{StatusCode: http.StatusBadRequest, Body: io.NopCloser(strings.NewReader("")), Header: make(http.Header)}, nil
	})})
	media := messageMedia{mediaType: "image", key: make([]byte, 32), fileSHA256: make([]byte, 32), encSHA256: make([]byte, 32)}
	_, err := media.download(context.Background(), client, signed)
	if status := upstreamMediaStatus(err); status != http.StatusBadRequest {
		t.Fatalf("upstream status = %d (%v), expected HTTP 400 from original URL", status, err)
	}
}

func TestMediaPathKeepsSignatureAndQueryDelimiter(t *testing.T) {
	const raw = "/v/t62.7118-24/file.enc?ccb=11-4&oh=demo&oe=6AA1BE81"
	for input, want := range map[string]string{raw: raw, "/file.enc": "/file.enc?", "//third.party/path": "", "relative": ""} {
		if actual := nativeMediaPath(input); actual != want {
			t.Errorf("native path for %q = %q, want %q", input, actual, want)
		}
	}
	if actual := mediaReference("", raw); actual != raw {
		t.Errorf("direct-path-only media reference was not retained: %q", actual)
	}
}

func TestMediaRetryTracksChatAndPhoneUnavailable(t *testing.T) {
	tracker := mediaRetryTracker{attempts: make(map[mediaRetryKey]*mediaRetryAttempt)}
	key := mediaRetryKey{chat: "123@g.us", id: "MEDIA-1"}
	otherChat := mediaRetryKey{chat: "456@g.us", id: key.id}
	if tracker.start(key, messageMedia{}, false) == nil || tracker.start(otherChat, messageMedia{}, true) == nil {
		t.Fatal("retry keys must distinguish the same message ID in two different chats")
	}
	if tracker.start(key, messageMedia{}, false) != nil {
		t.Fatal("duplicate request started while the same retry was pending")
	}
	attempt, media := tracker.claim(key, false)
	if attempt == nil || tracker.status(key).State != "downloading" {
		t.Fatal("retry response did not advance from pending")
	}
	result := recoverMedia(nil, &events.MediaRetry{
		ChatID: types.NewJID("123", types.GroupServer), MessageID: key.id,
		Error: &events.MediaRetryError{Code: 2},
	}, media, key)
	tracker.finish(key, attempt, result)
	if tracker.status(key).State != "not_on_phone" || tracker.status(otherChat).State != "pending" {
		t.Fatal("phone response did not update only the matching retry")
	}
}
