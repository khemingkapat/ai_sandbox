package main

// Gate C contract tests for WP09-B Wave 2 (wp09b-wave2-litellm).
//
// Expected public contract to be implemented in portal/litellm.go and portal/telemetry.go:
//   - NewLiteLLMClient(baseURL, masterKey string, timeout time.Duration) *LiteLLMClient
//       Initializes a LiteLLMClient using an in-memory cache by default.
//   - (c *LiteLLMClient) GetKey(studentID string) string
//       Read-only cache lookup (zero HTTP calls); returns "" when absent.
//   - (c *LiteLLMClient) GetOrCreateKey(ctx context.Context, studentID string) (string, error)
//       Idempotent virtual key provisioning with singleflight/per-user mutex guard.
//       Calls POST <baseURL>/key/generate with masterKey Bearer auth and returns the sk-... key.
//   - SubsystemProbes.LiteLLMReachable bool
//       Probed in gatherProbes via TelemetryScraper.litellmURL and mapped to services["litellm"].
//   - TelemetryScraper.litellmURL string
//       Defaults to "http://litellm-service.services.svc.cluster.local:4000/health/liveliness"
//       and respects the LITELLM_HEALTH_URL environment variable.

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

func TestWP09B_Wave2_LiteLLM_IdempotentConcurrentCreate(t *testing.T) {
	var calls atomic.Int32

	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost || r.URL.Path != "/key/generate" {
			http.Error(w, "unexpected route", http.StatusNotFound)
			return
		}
		if r.Header.Get("Authorization") != "Bearer sk-master-test" {
			http.Error(w, "unauthorized", http.StatusUnauthorized)
			return
		}
		calls.Add(1)
		// Hold briefly so concurrent callers overlap.
		time.Sleep(25 * time.Millisecond)

		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(map[string]any{
			"key": "sk-test-student1",
		})
	}))
	defer srv.Close()

	client := NewLiteLLMClient(srv.URL, "sk-master-test", 2*time.Second)

	const workers = 10
	results := make([]string, workers)
	errs := make([]error, workers)

	var wg sync.WaitGroup
	start := make(chan struct{})
	for i := 0; i < workers; i++ {
		wg.Add(1)
		go func(idx int) {
			defer wg.Done()
			<-start
			results[idx], errs[idx] = client.GetOrCreateKey(context.Background(), "student1")
		}(i)
	}
	close(start)
	wg.Wait()

	for i := 0; i < workers; i++ {
		if errs[i] != nil {
			t.Fatalf("worker %d returned unexpected error: %v", i, errs[i])
		}
		if results[i] != "sk-test-student1" {
			t.Fatalf("worker %d got key %q, want %q", i, results[i], "sk-test-student1")
		}
	}

	if got := calls.Load(); got != 1 {
		t.Fatalf("POST /key/generate call count = %d, want 1", got)
	}

	// Read-only lookup must return the cached key without issuing any extra HTTP call.
	if got := client.GetKey("student1"); got != "sk-test-student1" {
		t.Fatalf("GetKey(student1) = %q, want %q", got, "sk-test-student1")
	}
	if got := calls.Load(); got != 1 {
		t.Fatalf("POST /key/generate call count after GetKey = %d, want 1", got)
	}
}

func TestWP09B_Wave2_LiteLLM_TimeoutAndFailOpen(t *testing.T) {
	t.Run("timeout", func(t *testing.T) {
		srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			select {
			case <-time.After(3 * time.Second):
				w.Header().Set("Content-Type", "application/json")
				_ = json.NewEncoder(w).Encode(map[string]any{"key": "sk-late"})
			case <-r.Context().Done():
			}
		}))
		defer srv.Close()

		client := NewLiteLLMClient(srv.URL, "sk-master-test", 200*time.Millisecond)

		start := time.Now()
		key, err := client.GetOrCreateKey(context.Background(), "student-timeout")
		elapsed := time.Since(start)

		if err == nil {
			t.Fatalf("expected timeout error, got nil (key=%q)", key)
		}
		if key != "" {
			t.Fatalf("expected empty key on timeout, got %q", key)
		}
		if elapsed > 1500*time.Millisecond {
			t.Fatalf("GetOrCreateKey took %v, expected bounded return near 200ms", elapsed)
		}
		if got := client.GetKey("missing"); got != "" {
			t.Fatalf("GetKey(missing) = %q, want empty string", got)
		}
	})

	t.Run("http_500", func(t *testing.T) {
		srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			http.Error(w, "internal error", http.StatusInternalServerError)
		}))
		defer srv.Close()

		client := NewLiteLLMClient(srv.URL, "sk-master-test", 2*time.Second)

		key, err := client.GetOrCreateKey(context.Background(), "student-500")
		if err == nil {
			t.Fatalf("expected error on HTTP 500, got nil (key=%q)", key)
		}
		if key != "" {
			t.Fatalf("expected empty key on HTTP 500, got %q", key)
		}
		if got := client.GetKey("missing"); got != "" {
			t.Fatalf("GetKey(missing) = %q, want empty string", got)
		}
	})
}

func TestWP09B_Wave2_Telemetry_LiteLLMHealth(t *testing.T) {
	const defaultURL = "http://litellm-service.services.svc.cluster.local:4000/health/liveliness"

	t.Run("computeTelemetry_healthy_and_error", func(t *testing.T) {
		scraper := NewTelemetryScraper(time.Minute, "test-token")

		healthyResp := scraper.computeTelemetry(SubsystemProbes{
			VLLMReachable:      true,
			VLLMSmartReachable: true,
			MLflowReachable:    true,
			LiteLLMReachable:   true,
			SlurmReachable:     true,
			StorageOK:          true,
			ActiveUserSet:      map[string]bool{},
		})
		if got := healthyResp.Services["litellm"]; got != "healthy" {
			t.Fatalf("services[litellm] = %q, want %q", got, "healthy")
		}

		errorResp := scraper.computeTelemetry(SubsystemProbes{
			VLLMReachable:      true,
			VLLMSmartReachable: true,
			MLflowReachable:    true,
			LiteLLMReachable:   false,
			SlurmReachable:     true,
			StorageOK:          true,
			ActiveUserSet:      map[string]bool{},
		})
		if got := errorResp.Services["litellm"]; got != "error" {
			t.Fatalf("services[litellm] = %q, want %q", got, "error")
		}
	})

	t.Run("default_and_env_override_litellmURL", func(t *testing.T) {
		t.Setenv("LITELLM_HEALTH_URL", "")
		defaultScraper := NewTelemetryScraper(time.Minute, "test-token")
		if defaultScraper.litellmURL != defaultURL {
			t.Fatalf("default litellmURL = %q, want %q", defaultScraper.litellmURL, defaultURL)
		}

		customURL := "http://127.0.0.1:14000/health/liveliness"
		t.Setenv("LITELLM_HEALTH_URL", customURL)
		customScraper := NewTelemetryScraper(time.Minute, "test-token")
		if customScraper.litellmURL != customURL {
			t.Fatalf("override litellmURL = %q, want %q", customScraper.litellmURL, customURL)
		}
	})
}
