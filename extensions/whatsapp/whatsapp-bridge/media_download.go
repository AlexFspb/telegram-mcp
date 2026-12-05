package main

import (
	"context"
	"errors"
	"fmt"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"time"

	"go.mau.fi/whatsmeow"
)

type messageMedia struct {
	mediaType, filename, location string
	key, fileSHA256, encSHA256    []byte
	length                        uint64
}

func mediaReference(fullURL, directPath string) string {
	if uri := parseMediaCDNURL(fullURL); uri != nil &&
		(hasMediaSignature(uri) || nativeMediaPath(directPath) == "") {
		return fullURL
	}
	return directPath
}

func parseMediaCDNURL(raw string) *url.URL {
	parsed, err := url.Parse(raw)
	if err != nil || parsed.Scheme != "https" || parsed.User != nil || parsed.Fragment != "" ||
		(parsed.Port() != "" && parsed.Port() != "443") || parsed.Path == "" {
		return nil
	}
	host := strings.ToLower(parsed.Hostname())
	if host != "whatsapp.net" && !strings.HasSuffix(host, ".whatsapp.net") {
		return nil
	}
	return parsed
}

func hasMediaSignature(uri *url.URL) bool {
	query := uri.Query()
	return query.Get("oh") != "" && query.Get("oe") != ""
}

func nativeMediaPath(raw string) string {
	if !strings.HasPrefix(raw, "/") || strings.HasPrefix(raw, "//") {
		return ""
	}
	parsed, err := url.ParseRequestURI(raw)
	if err != nil || parsed.IsAbs() || strings.Contains(raw, "#") {
		return ""
	}
	if !strings.Contains(raw, "?") {
		// whatsmeow appends &hash=... and expects an existing query delimiter.
		return raw + "?"
	}
	return raw
}

func upstreamMediaStatus(err error) int {
	var upstream whatsmeow.DownloadHTTPError
	if errors.As(err, &upstream) {
		return upstream.StatusCode
	}
	return 0
}

func mediaReferenceRejected(err error) bool {
	switch upstreamMediaStatus(err) {
	case http.StatusForbidden, http.StatusNotFound, http.StatusGone:
		return true
	default:
		return false
	}
}

func (media messageMedia) download(ctx context.Context, client *whatsmeow.Client, location string) ([]byte, error) {
	ctx, cancel := context.WithTimeout(ctx, 30*time.Second)
	defer cancel()
	if len(media.key) != 32 || len(media.fileSHA256) != 32 || len(media.encSHA256) != 32 {
		return nil, errors.New("incomplete media information for download")
	}

	mediaType, ok := map[string]whatsmeow.MediaType{
		"image": whatsmeow.MediaImage, "video": whatsmeow.MediaVideo,
		"audio": whatsmeow.MediaAudio, "document": whatsmeow.MediaDocument,
	}[media.mediaType]
	if !ok {
		return nil, errors.New("unsupported media type")
	}

	var data []byte
	var err error
	var signedURL string
	path := location
	if fullURL := parseMediaCDNURL(location); fullURL != nil {
		path = fullURL.RequestURI()
		if hasMediaSignature(fullURL) {
			signedURL = location
		}
	} else if original := parseMediaCDNURL(media.location); original != nil && nativeMediaPath(path) != "" {
		// The phone's retry usually carries a relative path. If it's already
		// signed, preserve it exactly and use the original WhatsApp CDN host.
		if retryURL, parseErr := url.ParseRequestURI(path); parseErr == nil && hasMediaSignature(retryURL) {
			signedURL = original.Scheme + "://" + original.Host + path
		}
	}
	if signedURL != "" {
		// Preserve the signed URL and its query; rebuilding it can invalidate the
		// authorization on newer CDN paths. whatsmeow still verifies both hashes
		// and the ciphertext HMAC before returning the original bytes.
		data, err = client.DangerousInternals().DownloadAndDecrypt(ctx, signedURL, media.key,
			mediaType, media.encSHA256, media.fileSHA256)
	}
	if signedURL == "" || mediaReferenceRejected(err) {
		if path = nativeMediaPath(path); path == "" {
			return nil, whatsmeow.ErrNoURLPresent
		}
		data, err = client.DownloadMediaWithPath(ctx, path, media.encSHA256, media.fileSHA256,
			media.key, mediaType, "", false)
	}
	if err != nil {
		return nil, fmt.Errorf("failed to download media: %w", err)
	}
	if media.length != 0 && uint64(len(data)) != media.length {
		return nil, errors.New("downloaded media length does not match the original")
	}
	return data, nil
}

func mediaCachePath(chatJID, messageID, filename string) (string, error) {
	chatName := strings.ReplaceAll(chatJID, ":", "_")
	if chatName == "" || chatName == "." || chatName == ".." || strings.ContainsAny(chatName, `/\`) {
		return "", errors.New("invalid chat JID")
	}
	chatDir := filepath.Join("store", chatName)
	if err := os.MkdirAll(chatDir, 0755); err != nil {
		return "", fmt.Errorf("failed to create chat directory: %w", err)
	}
	localPath, err := safeMediaPath(chatDir, messageID, filename)
	if err != nil {
		return "", err
	}
	return filepath.Abs(localPath)
}

func saveMedia(path string, data []byte) error {
	temporary, err := os.CreateTemp(filepath.Dir(path), ".media-*")
	if err != nil {
		return err
	}
	defer os.Remove(temporary.Name())
	_, writeErr := temporary.Write(data)
	closeErr := temporary.Close()
	if writeErr != nil || closeErr != nil {
		return errors.Join(writeErr, closeErr)
	}
	return os.Rename(temporary.Name(), path)
}
