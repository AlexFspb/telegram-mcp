package main

import (
	"context"
	"errors"
	"fmt"
	"strconv"
	"sync"
	"time"

	"go.mau.fi/whatsmeow"
	"go.mau.fi/whatsmeow/proto/waMmsRetry"
	"go.mau.fi/whatsmeow/types"
	"go.mau.fi/whatsmeow/types/events"
	waLog "go.mau.fi/whatsmeow/util/log"
)

const mediaRetryTimeout = 90 * time.Second

type mediaRetryKey struct {
	chat, id string
}

type mediaRetryStatus struct {
	Success        bool   `json:"success"`
	State          string `json:"state"`
	Message        string `json:"message"`
	Path           string `json:"path,omitempty"`
	UpstreamStatus int    `json:"upstream_status,omitempty"`
}

type mediaRetryAttempt struct {
	media   messageMedia
	fromMe  bool
	status  mediaRetryStatus
	updated time.Time
}

type mediaRetryTracker struct {
	mu       sync.Mutex
	attempts map[mediaRetryKey]*mediaRetryAttempt
}

var mediaRetries = mediaRetryTracker{attempts: make(map[mediaRetryKey]*mediaRetryAttempt)}

func (tracker *mediaRetryTracker) start(key mediaRetryKey, media messageMedia, fromMe bool) *mediaRetryAttempt {
	tracker.mu.Lock()
	defer tracker.mu.Unlock()
	now := time.Now()
	for oldKey, old := range tracker.attempts {
		if now.Sub(old.updated) > 30*time.Minute {
			delete(tracker.attempts, oldKey)
		}
	}
	if existing := tracker.attempts[key]; existing != nil &&
		(existing.status.State == "pending" || existing.status.State == "downloading") {
		return nil
	}
	attempt := &mediaRetryAttempt{
		media: media, fromMe: fromMe, updated: now,
		status: mediaRetryStatus{Success: true, State: "pending", Message: "Waiting for the linked phone to respond"},
	}
	tracker.attempts[key] = attempt
	time.AfterFunc(mediaRetryTimeout, func() {
		tracker.mu.Lock()
		defer tracker.mu.Unlock()
		if tracker.attempts[key] == attempt && attempt.status.State == "pending" {
			attempt.media = messageMedia{}
			attempt.status = mediaRetryStatus{State: "timeout", Message: "The linked phone did not respond to the media request"}
			attempt.updated = time.Now()
		}
	})
	return attempt
}

func (tracker *mediaRetryTracker) claim(key mediaRetryKey, fromMe bool) (*mediaRetryAttempt, messageMedia) {
	tracker.mu.Lock()
	defer tracker.mu.Unlock()
	attempt := tracker.attempts[key]
	if attempt == nil || attempt.fromMe != fromMe || attempt.status.State != "pending" {
		return nil, messageMedia{}
	}
	media := attempt.media
	attempt.media = messageMedia{}
	attempt.status = mediaRetryStatus{Success: true, State: "downloading", Message: "The phone responded; checking the returned media"}
	attempt.updated = time.Now()
	return attempt, media
}

func (tracker *mediaRetryTracker) finish(key mediaRetryKey, attempt *mediaRetryAttempt, status mediaRetryStatus) {
	tracker.mu.Lock()
	defer tracker.mu.Unlock()
	if tracker.attempts[key] == attempt {
		attempt.media = messageMedia{}
		attempt.status = status
		attempt.updated = time.Now()
	}
}

func (tracker *mediaRetryTracker) status(key mediaRetryKey) mediaRetryStatus {
	tracker.mu.Lock()
	defer tracker.mu.Unlock()
	if attempt := tracker.attempts[key]; attempt != nil {
		return attempt.status
	}
	return mediaRetryStatus{State: "idle", Message: "No media request was sent for this message"}
}

func mediaRetryParticipant(ctx context.Context, client *whatsmeow.Client, chat types.JID, stored, legacy string, fromMe bool) (types.JID, error) {
	participant, err := types.ParseJID(stored)
	if err != nil || participant.User == "" ||
		(participant.Server != types.DefaultUserServer && participant.Server != types.HiddenUserServer) {
		if fromMe {
			participant = client.Store.GetJID()
		} else if _, err := strconv.ParseUint(legacy, 10, 64); err == nil && legacy != chat.User {
			participant = types.NewJID(legacy, types.DefaultUserServer)
		} else {
			return types.EmptyJID, errors.New("group participant is missing from the stored message")
		}
	}
	participant = participant.ToNonAD()
	if participant.IsEmpty() {
		return types.EmptyJID, errors.New("group participant is missing from the stored message")
	}
	if participant.Server == types.DefaultUserServer && client.Store.LIDs != nil {
		// Older bridge releases stored a PN even when the original group message
		// used LID addressing. A current group lookup supplies that addressing mode
		// and refreshes the stored mappings, when the phone-number mapping exists.
		lookup, cancel := context.WithTimeout(ctx, 4*time.Second)
		defer cancel()
		if group, err := client.GetGroupInfo(lookup, chat); err == nil && group.AddressingMode == types.AddressingModeLID {
			if fromMe && !client.Store.GetLID().IsEmpty() {
				return client.Store.GetLID().ToNonAD(), nil
			}
			if lid, err := client.Store.LIDs.GetLIDForPN(lookup, participant); err == nil && !lid.IsEmpty() {
				return lid.ToNonAD(), nil
			}
		}
	}
	return participant, nil
}

func requestMediaRetry(ctx context.Context, client *whatsmeow.Client, messageStore *MessageStore, key mediaRetryKey) error {
	media, err := messageStore.GetMediaInfo(key.id, key.chat)
	if err != nil {
		return fmt.Errorf("failed to get media info: %w", err)
	}
	if len(media.key) != 32 || len(media.fileSHA256) != 32 || len(media.encSHA256) != 32 {
		return errors.New("the stored message has incomplete media information")
	}
	chat, err := types.ParseJID(key.chat)
	if err != nil || chat.User == "" {
		return errors.New("invalid chat JID")
	}
	var stored, legacy string
	var fromMe bool
	err = messageStore.db.QueryRowContext(ctx,
		"SELECT COALESCE(sender_jid, ''), COALESCE(sender, ''), is_from_me FROM messages WHERE id = ? AND chat_jid = ?",
		key.id, key.chat,
	).Scan(&stored, &legacy, &fromMe)
	if err != nil {
		return fmt.Errorf("failed to read message sender: %w", err)
	}
	isGroup := chat.Server == types.GroupServer
	participant := chat
	if isGroup {
		participant, err = mediaRetryParticipant(ctx, client, chat, stored, legacy, fromMe)
		if err != nil {
			return err
		}
	}
	attempt := mediaRetries.start(key, media, fromMe)
	if attempt == nil {
		return nil
	}
	info := types.MessageInfo{
		ID: key.id,
		MessageSource: types.MessageSource{
			Chat: chat, Sender: participant, IsFromMe: fromMe, IsGroup: isGroup,
		},
	}
	if err := client.SendMediaRetryReceipt(ctx, &info, media.key); err != nil {
		status := mediaRetryStatus{State: "failed", Message: "Could not send the media request to the linked phone"}
		mediaRetries.finish(key, attempt, status)
		return errors.New(status.Message)
	}
	return nil
}

func handleMediaRetry(client *whatsmeow.Client, evt *events.MediaRetry, logger waLog.Logger) {
	key := mediaRetryKey{chat: evt.ChatID.String(), id: evt.MessageID}
	attempt, media := mediaRetries.claim(key, evt.FromMe)
	if attempt == nil {
		logger.Warnf("media retry response for unknown message %s", evt.MessageID)
		return
	}
	status := recoverMedia(client, evt, media, key)
	mediaRetries.finish(key, attempt, status)
	// Keep the terminal log tags consumed by recover_audios.py.
	switch status.State {
	case "recovered":
		fmt.Printf("MEDIA RETRY %s: SUCCESS recovered %d bytes -> %s\n", key.id, media.length, status.Path)
	case "not_on_phone":
		fmt.Printf("MEDIA RETRY %s: NOTONPHONE %s\n", key.id, status.Message)
	default:
		fmt.Printf("MEDIA RETRY %s: ERROR %s\n", key.id, status.Message)
	}
}

func recoverMedia(client *whatsmeow.Client, evt *events.MediaRetry, media messageMedia, key mediaRetryKey) mediaRetryStatus {
	reply, err := whatsmeow.DecryptMediaRetryNotification(evt, media.key)
	if errors.Is(err, whatsmeow.ErrMediaNotAvailableOnPhone) ||
		(err == nil && reply.GetResult() == waMmsRetry.MediaRetryNotification_NOT_FOUND) {
		return mediaRetryStatus{State: "not_on_phone", Message: "The phone reported that this media is unavailable"}
	}
	if err != nil {
		return mediaRetryStatus{State: "failed", Message: "Could not verify the phone's retry response"}
	}
	if reply.GetResult() != waMmsRetry.MediaRetryNotification_SUCCESS {
		return mediaRetryStatus{State: "failed", Message: fmt.Sprintf("The phone rejected the media request (%s)", reply.GetResult())}
	}
	data, err := media.download(context.Background(), client, reply.GetDirectPath())
	if err != nil {
		status := mediaRetryStatus{State: "failed", Message: "Could not verify or download the refreshed media", UpstreamStatus: upstreamMediaStatus(err)}
		if status.UpstreamStatus != 0 {
			status.Message = fmt.Sprintf("WhatsApp rejected the refreshed media (HTTP %d)", status.UpstreamStatus)
		}
		return status
	}
	path, err := mediaCachePath(key.chat, key.id, media.filename)
	if err != nil || saveMedia(path, data) != nil {
		return mediaRetryStatus{State: "failed", Message: "Could not save the refreshed media"}
	}
	return mediaRetryStatus{Success: true, State: "recovered", Message: "Recovered and verified media from the phone", Path: path}
}
