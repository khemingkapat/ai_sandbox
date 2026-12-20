package main

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"strings"
	"sync"
	"time"
)

const defaultLiteLLMTimeout = 2 * time.Second

type litellmInFlightCall struct {
	wg  sync.WaitGroup
	key string
	err error
}

// LiteLLMClient provisions and caches per-user virtual API keys from LiteLLM Proxy.
type LiteLLMClient struct {
	baseURL    string
	masterKey  string
	httpClient *http.Client

	mu       sync.RWMutex
	keys     map[string]string
	flightMu sync.Mutex
	inFlight map[string]*litellmInFlightCall
}

// NewLiteLLMClient initializes a LiteLLMClient using an in-memory cache.
// If timeout <= 0, it defaults to 2 seconds.
func NewLiteLLMClient(baseURL, masterKey string, timeout time.Duration) *LiteLLMClient {
	if timeout <= 0 {
		timeout = defaultLiteLLMTimeout
	}
	return &LiteLLMClient{
		baseURL:    strings.TrimRight(strings.TrimSpace(baseURL), "/"),
		masterKey:  strings.TrimSpace(masterKey),
		httpClient: &http.Client{Timeout: timeout},
		keys:       make(map[string]string),
		inFlight:   make(map[string]*litellmInFlightCall),
	}
}

// GetKey performs a read-only cache lookup for studentID with zero HTTP calls.
// Returns an empty string when absent.
func (c *LiteLLMClient) GetKey(studentID string) string {
	if c == nil || studentID == "" {
		return ""
	}
	c.mu.RLock()
	defer c.mu.RUnlock()
	return c.keys[studentID]
}

// GetOrCreateKey returns a cached virtual API key or idempotently calls POST /key/generate.
// Concurrent calls for the same studentID are coalesced so LiteLLM is called at most once.
func (c *LiteLLMClient) GetOrCreateKey(ctx context.Context, studentID string) (string, error) {
	if c == nil {
		return "", errors.New("litellm client not initialized")
	}
	if studentID == "" {
		return "", errors.New("student_id is required")
	}
	if key := c.GetKey(studentID); key != "" {
		return key, nil
	}
	if c.baseURL == "" || c.masterKey == "" {
		return "", errors.New("litellm client not configured")
	}

	c.flightMu.Lock()
	if key := c.GetKey(studentID); key != "" {
		c.flightMu.Unlock()
		return key, nil
	}
	if call, ok := c.inFlight[studentID]; ok {
		c.flightMu.Unlock()
		call.wg.Wait()
		return call.key, call.err
	}
	call := &litellmInFlightCall{}
	call.wg.Add(1)
	c.inFlight[studentID] = call
	c.flightMu.Unlock()

	defer func() {
		c.flightMu.Lock()
		delete(c.inFlight, studentID)
		c.flightMu.Unlock()
		call.wg.Done()
	}()

	key, err := c.generateKey(ctx, studentID)
	call.key = key
	call.err = err
	if err == nil && key != "" {
		c.mu.Lock()
		c.keys[studentID] = key
		c.mu.Unlock()
	}
	return key, err
}

func (c *LiteLLMClient) generateKey(ctx context.Context, studentID string) (string, error) {
	payload := map[string]any{
		"user_id": studentID,
		"metadata": map[string]string{
			"student_id": studentID,
		},
	}
	bodyBytes, err := json.Marshal(payload)
	if err != nil {
		return "", fmt.Errorf("marshal litellm key request: %w", err)
	}

	endpoint := c.baseURL + "/key/generate"
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, endpoint, bytes.NewReader(bodyBytes))
	if err != nil {
		return "", fmt.Errorf("build litellm key request: %w", err)
	}
	req.Header.Set("Authorization", "Bearer "+c.masterKey)
	req.Header.Set("Content-Type", "application/json")

	resp, err := c.httpClient.Do(req)
	if err != nil {
		return "", fmt.Errorf("litellm key request failed: %w", err)
	}
	defer func() { _ = resp.Body.Close() }()

	if resp.StatusCode < 200 || resp.StatusCode >= 300 {
		msg, _ := io.ReadAll(io.LimitReader(resp.Body, 512))
		return "", fmt.Errorf("litellm returned HTTP %d: %s", resp.StatusCode, strings.TrimSpace(string(msg)))
	}

	var result struct {
		Key string `json:"key"`
	}
	if err := json.NewDecoder(resp.Body).Decode(&result); err != nil {
		return "", fmt.Errorf("decode litellm key response: %w", err)
	}
	if result.Key == "" {
		return "", errors.New("litellm response missing key field")
	}
	return result.Key, nil
}
