package main

import (
	"bytes"
	"context"
	"database/sql"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"net/http"
	"strconv"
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
// When SetDB is called with a Postgres *sql.DB, keys persist across Portal restarts
// in the portal_litellm_keys table.
type LiteLLMClient struct {
	baseURL    string
	masterKey  string
	httpClient *http.Client

	defaultRPMLimit  int
	defaultTPMLimit  int
	defaultMaxBudget float64

	db       *sql.DB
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
	rpm, _ := strconv.Atoi(getEnv("LITELLM_DEFAULT_RPM_LIMIT", "0"))
	tpm, _ := strconv.Atoi(getEnv("LITELLM_DEFAULT_TPM_LIMIT", "0"))
	budget, _ := strconv.ParseFloat(getEnv("LITELLM_DEFAULT_MAX_BUDGET", "0"), 64)
	return &LiteLLMClient{
		baseURL:          strings.TrimRight(strings.TrimSpace(baseURL), "/"),
		masterKey:        strings.TrimSpace(masterKey),
		httpClient:       &http.Client{Timeout: timeout},
		defaultRPMLimit:  rpm,
		defaultTPMLimit:  tpm,
		defaultMaxBudget: budget,
		keys:             make(map[string]string),
		inFlight:         make(map[string]*litellmInFlightCall),
	}
}

// SetDB attaches a database connection for persisting student_id -> api_key across restarts.
func (c *LiteLLMClient) SetDB(db *sql.DB) error {
	if c == nil || db == nil {
		return nil
	}
	const ddl = `CREATE TABLE IF NOT EXISTS portal_litellm_keys (
		student_id TEXT PRIMARY KEY,
		api_key    TEXT NOT NULL,
		created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
	)`
	if _, err := db.Exec(ddl); err != nil {
		return fmt.Errorf("create portal_litellm_keys table: %w", err)
	}
	c.mu.Lock()
	c.db = db
	c.mu.Unlock()
	return nil
}

// GetKey performs a read-only cache (and optional DB) lookup for studentID with zero HTTP calls to LiteLLM.
// Returns an empty string when absent.
func (c *LiteLLMClient) GetKey(studentID string) string {
	if c == nil || studentID == "" {
		return ""
	}
	c.mu.RLock()
	key := c.keys[studentID]
	db := c.db
	c.mu.RUnlock()
	if key != "" {
		return key
	}
	if db == nil {
		return ""
	}
	var dbKey string
	if err := db.QueryRow(`SELECT api_key FROM portal_litellm_keys WHERE student_id = $1`, studentID).Scan(&dbKey); err != nil {
		if !errors.Is(err, sql.ErrNoRows) {
			log.Printf("Warning: failed reading portal_litellm_keys for %s: %v", studentID, err)
		}
		return ""
	}
	if dbKey != "" {
		c.mu.Lock()
		c.keys[studentID] = dbKey
		c.mu.Unlock()
	}
	return dbKey
}

// GetOrCreateKey returns a cached/persisted virtual API key or idempotently calls POST /key/generate.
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
		db := c.db
		c.mu.Unlock()
		if db != nil {
			if _, dbErr := db.Exec(
				`INSERT INTO portal_litellm_keys (student_id, api_key) VALUES ($1, $2)
				 ON CONFLICT (student_id) DO UPDATE SET api_key = EXCLUDED.api_key`,
				studentID, key,
			); dbErr != nil {
				log.Printf("Warning: failed persisting portal_litellm_keys for %s: %v", studentID, dbErr)
			}
		}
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
	if c.defaultRPMLimit > 0 {
		payload["rpm_limit"] = c.defaultRPMLimit
	}
	if c.defaultTPMLimit > 0 {
		payload["tpm_limit"] = c.defaultTPMLimit
	}
	if c.defaultMaxBudget > 0 {
		payload["max_budget"] = c.defaultMaxBudget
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
