package main

import (
	"crypto/subtle"
	"fmt"
	"io"
	"mime"
	"net"
	"net/http"
	"os"
	"path/filepath"
	"time"
)

func managedBridge() bool { return os.Getenv("WHATSAPP_MANAGED") == "1" }

func managedAPI(host, token string, next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Cache-Control", "no-store")
		if r.Host != host || len(r.Header.Values("Origin")) != 0 {
			http.Error(w, "Forbidden", http.StatusForbidden)
			return
		}
		if subtle.ConstantTimeCompare([]byte(r.Header.Get("Authorization")), []byte("Bearer "+token)) != 1 {
			http.Error(w, "Unauthorized", http.StatusUnauthorized)
			return
		}
		if r.Method == http.MethodPost {
			mediaType, _, err := mime.ParseMediaType(r.Header.Get("Content-Type"))
			if err != nil || mediaType != "application/json" {
				http.Error(w, "Expected application/json", http.StatusUnsupportedMediaType)
				return
			}
			r.Body = http.MaxBytesReader(w, r.Body, 1<<20)
		}
		next.ServeHTTP(w, r)
	})
}

func readOutgoingMedia(path string) ([]byte, error) {
	if !managedBridge() {
		return os.ReadFile(path)
	}
	dir := os.Getenv("WHATSAPP_OUTBOX")
	if !filepath.IsAbs(dir) || !filepath.IsAbs(path) {
		return nil, fmt.Errorf("place the file in the WhatsApp outbox first")
	}
	root, err := os.OpenRoot(dir)
	if err != nil {
		return nil, fmt.Errorf("WhatsApp outbox unavailable")
	}
	defer root.Close()
	relative, err := filepath.Rel(dir, path)
	if err != nil || !filepath.IsLocal(relative) {
		return nil, fmt.Errorf("place the file in the WhatsApp outbox first")
	}
	file, err := root.Open(relative)
	if err != nil {
		return nil, fmt.Errorf("WhatsApp outbox file unavailable")
	}
	defer file.Close()
	info, err := file.Stat()
	const limit = 100 << 20
	if err != nil || !info.Mode().IsRegular() || info.Size() > limit {
		return nil, fmt.Errorf("WhatsApp outbox file unavailable or over 100 MiB")
	}
	data, err := io.ReadAll(io.LimitReader(file, limit+1))
	if len(data) > limit {
		return nil, fmt.Errorf("WhatsApp outbox file is over 100 MiB")
	}
	return data, err
}

func serveManagedAPI(addr, token string, handler http.Handler) {
	cert, key := os.Getenv("WHATSAPP_TLS_CERT"), os.Getenv("WHATSAPP_TLS_KEY")
	host, _, err := net.SplitHostPort(addr)
	if err != nil || host != "127.0.0.1" || len(token) < 32 || cert == "" || key == "" {
		fmt.Println("Invalid managed HTTPS configuration")
		os.Exit(1)
	}
	server := &http.Server{Addr: addr, Handler: managedAPI(addr, token, handler),
		ReadHeaderTimeout: 5 * time.Second, MaxHeaderBytes: 16 << 10}
	if err := server.ListenAndServeTLS(cert, key); err != nil {
		fmt.Println("Managed HTTPS endpoint could not start")
		os.Exit(1)
	}
}
