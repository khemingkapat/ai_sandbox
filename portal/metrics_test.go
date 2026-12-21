package main

import (
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/labstack/echo/v4"
)

// TestPortalMetrics_ExpositionHappyPath verifies that /metrics returns 200 OK with
// Prometheus text exposition containing Go runtime metrics, portal HTTP metrics,
// and the active Slurm incidents gauge.
func TestPortalMetrics_ExpositionHappyPath(t *testing.T) {
	scraper := NewTelemetryScraper(30*time.Second, "test-secret")
	metrics := NewPortalMetrics(scraper)

	e := echo.New()
	e.Use(metrics.Middleware())
	e.GET("/metrics", metrics.Handler())
	e.GET("/api/ping", func(c echo.Context) error {
		return c.String(http.StatusOK, "pong")
	})

	// Trigger one instrumented route so HTTP counter & histogram series are populated.
	pingReq := httptest.NewRequest(http.MethodGet, "/api/ping", nil)
	pingRec := httptest.NewRecorder()
	e.ServeHTTP(pingRec, pingReq)
	if pingRec.Code != http.StatusOK {
		t.Fatalf("expected 200 from /api/ping, got %d", pingRec.Code)
	}

	// Scrape /metrics.
	req := httptest.NewRequest(http.MethodGet, "/metrics", nil)
	rec := httptest.NewRecorder()
	e.ServeHTTP(rec, req)

	if rec.Code != http.StatusOK {
		t.Fatalf("expected 200 from /metrics, got %d", rec.Code)
	}

	ct := rec.Header().Get("Content-Type")
	if !strings.Contains(ct, "text/plain") {
		t.Fatalf("expected text/plain Content-Type, got %q", ct)
	}

	body := rec.Body.String()
	requiredMetrics := []string{
		"go_goroutines",
		"portal_http_requests_total",
		"portal_http_request_duration_seconds",
		"portal_slurm_incidents_active",
	}
	for _, metricName := range requiredMetrics {
		if !strings.Contains(body, metricName) {
			t.Errorf("expected /metrics output to contain %q", metricName)
		}
	}

	if !strings.Contains(body, `portal_http_requests_total{method="GET",path="/api/ping",status="200"} 1`) {
		t.Errorf("expected /api/ping counter series in /metrics output; got:\n%s", body)
	}

	// Nil scraper must not panic when serving /metrics.
	nilMetrics := NewPortalMetrics(nil)
	eNil := echo.New()
	eNil.GET("/metrics", nilMetrics.Handler())
	nilReq := httptest.NewRequest(http.MethodGet, "/metrics", nil)
	nilRec := httptest.NewRecorder()
	eNil.ServeHTTP(nilRec, nilReq)
	if nilRec.Code != http.StatusOK {
		t.Fatalf("expected 200 from /metrics with nil scraper, got %d", nilRec.Code)
	}
}

// TestPortalMetrics_CardinalitySafetyAndExclusions verifies that parameterized routes
// are labeled by their Echo route template (c.Path()) rather than raw request URLs,
// and that /metrics and /healthz are excluded from HTTP request counters.
func TestPortalMetrics_CardinalitySafetyAndExclusions(t *testing.T) {
	scraper := NewTelemetryScraper(30*time.Second, "test-secret")
	metrics := NewPortalMetrics(scraper)

	e := echo.New()
	e.Use(metrics.Middleware())
	e.GET("/:user/:app", func(c echo.Context) error {
		return c.String(http.StatusOK, "workspace")
	})
	e.GET("/healthz", handleHealthz)
	e.GET("/metrics", metrics.Handler())

	// Hit parameterized route with distinct usernames/apps.
	for _, rawPath := range []string{"/alice/jupyter", "/bob/jupyter", "/charlie/vscode"} {
		req := httptest.NewRequest(http.MethodGet, rawPath, nil)
		rec := httptest.NewRecorder()
		e.ServeHTTP(rec, req)
		if rec.Code != http.StatusOK {
			t.Fatalf("expected 200 for %s, got %d", rawPath, rec.Code)
		}
	}

	// Hit excluded probe/scrape endpoints.
	for _, excluded := range []string{"/healthz", "/metrics"} {
		req := httptest.NewRequest(http.MethodGet, excluded, nil)
		rec := httptest.NewRecorder()
		e.ServeHTTP(rec, req)
		if rec.Code != http.StatusOK {
			t.Fatalf("expected 200 for %s, got %d", excluded, rec.Code)
		}
	}

	// Scrape /metrics and inspect labels.
	scrapeReq := httptest.NewRequest(http.MethodGet, "/metrics", nil)
	scrapeRec := httptest.NewRecorder()
	e.ServeHTTP(scrapeRec, scrapeReq)
	if scrapeRec.Code != http.StatusOK {
		t.Fatalf("expected 200 from /metrics, got %d", scrapeRec.Code)
	}

	body := scrapeRec.Body.String()

	// Must record route template /:user/:app with count 3.
	expectedSeries := `portal_http_requests_total{method="GET",path="/:user/:app",status="200"} 3`
	if !strings.Contains(body, expectedSeries) {
		t.Fatalf("expected aggregated template series %q in /metrics output; got:\n%s", expectedSeries, body)
	}

	// Negative proof: raw parameterized URLs must never appear as label values.
	for _, forbidden := range []string{"/alice/jupyter", "/bob/jupyter", "/charlie/vscode"} {
		if strings.Contains(body, forbidden) {
			t.Errorf("cardinality leak: raw path %q appeared in /metrics output", forbidden)
		}
	}

	// Negative proof: /metrics and /healthz must not be recorded in HTTP metrics.
	for _, excludedLabel := range []string{`path="/metrics"`, `path="/healthz"`} {
		if strings.Contains(body, excludedLabel) {
			t.Errorf("excluded endpoint label %s should not appear in /metrics output", excludedLabel)
		}
	}
}

// TestPortalMetrics_IncidentGaugeAndConcurrency verifies that Slurm incidents recorded
// via HandleSlurmWebhook update portal_slurm_incidents_active accurately and safely under -race.
func TestPortalMetrics_IncidentGaugeAndConcurrency(t *testing.T) {
	scraper := NewTelemetryScraper(30*time.Second, "test-secret")
	metrics := NewPortalMetrics(scraper)

	e := echo.New()
	e.Use(metrics.Middleware())
	e.GET("/metrics", metrics.Handler())
	e.POST("/api/internal/webhook/slurm", scraper.HandleSlurmWebhook)

	if got := scraper.IncidentCount(); got != 0 {
		t.Fatalf("expected initial IncidentCount() == 0, got %d", got)
	}

	const workers = 5
	const perWorker = 5
	expectedTotal := workers * perWorker

	var wg sync.WaitGroup

	// Concurrent writers posting failed Slurm job incidents.
	for w := 0; w < workers; w++ {
		wg.Add(1)
		go func(workerID int) {
			defer wg.Done()
			for i := 0; i < perWorker; i++ {
				payload := fmt.Sprintf(
					`{"job_id":"%d-%d","user":"student%d","account":"ai-lab","partition":"batch-gpu","exit_code":137,"status":"FAILED","log_tail":"CUDA OOM"}`,
					workerID, i, workerID,
				)
				req := httptest.NewRequest(http.MethodPost, "/api/internal/webhook/slurm", strings.NewReader(payload))
				req.Header.Set("Content-Type", "application/json")
				req.Header.Set("Authorization", "Bearer test-secret")
				rec := httptest.NewRecorder()
				e.ServeHTTP(rec, req)
				if rec.Code != http.StatusCreated {
					t.Errorf("worker %d iter %d: expected 201 Created, got %d", workerID, i, rec.Code)
				}
			}
		}(w)
	}

	// Concurrent readers scraping /metrics and reading IncidentCount().
	for r := 0; r < 4; r++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			for i := 0; i < 10; i++ {
				_ = scraper.IncidentCount()
				req := httptest.NewRequest(http.MethodGet, "/metrics", nil)
				rec := httptest.NewRecorder()
				e.ServeHTTP(rec, req)
				if rec.Code != http.StatusOK {
					t.Errorf("concurrent /metrics scrape returned %d", rec.Code)
				}
			}
		}()
	}

	wg.Wait()

	if got := scraper.IncidentCount(); got != expectedTotal {
		t.Fatalf("expected IncidentCount() == %d, got %d", expectedTotal, got)
	}

	// Final scrape must reflect exact incident count in Prometheus gauge.
	req := httptest.NewRequest(http.MethodGet, "/metrics", nil)
	rec := httptest.NewRecorder()
	e.ServeHTTP(rec, req)
	if rec.Code != http.StatusOK {
		t.Fatalf("expected 200 from /metrics, got %d", rec.Code)
	}

	expectedGauge := fmt.Sprintf("portal_slurm_incidents_active %d", expectedTotal)
	if !strings.Contains(rec.Body.String(), expectedGauge) {
		t.Fatalf("expected %q in /metrics output; got:\n%s", expectedGauge, rec.Body.String())
	}
}
