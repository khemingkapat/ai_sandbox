package main

import (
	"bytes"
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/golang-jwt/jwt/v5"
	"github.com/labstack/echo/v4"
	corev1 "k8s.io/api/core/v1"
	networkingv1 "k8s.io/api/networking/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/client-go/kubernetes/fake"
)

// syncBuffer is a concurrency-safe io.Writer for deterministic audit log capture under -race.
type syncBuffer struct {
	mu  sync.Mutex
	buf bytes.Buffer
}

func (s *syncBuffer) Write(p []byte) (int, error) {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.buf.Write(p)
}

func (s *syncBuffer) String() string {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.buf.String()
}

func (s *syncBuffer) Reset() {
	s.mu.Lock()
	defer s.mu.Unlock()
	s.buf.Reset()
}

func parseAuditLines(t *testing.T, raw string) []map[string]any {
	t.Helper()
	trimmed := strings.TrimSpace(raw)
	if trimmed == "" {
		return nil
	}
	lines := strings.Split(trimmed, "\n")
	records := make([]map[string]any, 0, len(lines))
	for i, line := range lines {
		line = strings.TrimSpace(line)
		if line == "" {
			continue
		}
		var rec map[string]any
		if err := json.Unmarshal([]byte(line), &rec); err != nil {
			t.Fatalf("audit log line %d is not valid JSON: %v\nraw line: %s", i, err, line)
		}
		records = append(records, rec)
	}
	return records
}

func assertRequiredAuditFields(t *testing.T, rec map[string]any) {
	t.Helper()
	required := []string{
		"timestamp",
		"user",
		"role",
		"source_ip",
		"action",
		"target",
		"status",
		"latency_ms",
	}
	for _, field := range required {
		if _, ok := rec[field]; !ok {
			t.Errorf("audit JSON record missing required field %q: %#v", field, rec)
		}
	}

	if ts, ok := rec["timestamp"].(string); !ok || ts == "" {
		t.Errorf("expected non-empty RFC3339 timestamp string, got %#v", rec["timestamp"])
	} else if _, err := time.Parse(time.RFC3339Nano, ts); err != nil {
		t.Errorf("timestamp %q is not valid RFC3339/RFC3339Nano: %v", ts, err)
	}

	if _, ok := rec["user"].(string); !ok {
		t.Errorf("expected string user field, got %T (%#v)", rec["user"], rec["user"])
	}
	if _, ok := rec["role"].(string); !ok {
		t.Errorf("expected string role field, got %T (%#v)", rec["role"], rec["role"])
	}
	if ip, ok := rec["source_ip"].(string); !ok || ip == "" {
		t.Errorf("expected non-empty string source_ip, got %#v", rec["source_ip"])
	}
	if action, ok := rec["action"].(string); !ok || action == "" {
		t.Errorf("expected non-empty string action, got %#v", rec["action"])
	}
	if target, ok := rec["target"].(string); !ok || target == "" {
		t.Errorf("expected non-empty string target, got %#v", rec["target"])
	}
	if _, ok := rec["status"].(float64); !ok {
		t.Errorf("expected numeric status, got %T (%#v)", rec["status"], rec["status"])
	}
	if lat, ok := rec["latency_ms"].(float64); !ok || lat < 0 {
		t.Errorf("expected non-negative numeric latency_ms, got %#v", rec["latency_ms"])
	}
}

func mintAuditTestHS256JWT(t *testing.T, secret []byte, sub, role string) string {
	t.Helper()
	claims := jwt.MapClaims{
		"iss":        "https://auth.cpe.eng.cmu.ac.th",
		"sub":        sub,
		"student_id": sub,
		"aud":        "cpe-ai-sandbox",
		"role":       role,
		"iat":        time.Now().Unix(),
		"exp":        time.Now().Add(1 * time.Hour).Unix(),
	}
	tok := jwt.NewWithClaims(jwt.SigningMethodHS256, claims)
	signed, err := tok.SignedString(secret)
	if err != nil {
		t.Fatalf("failed to sign test JWT: %v", err)
	}
	return signed
}

// TestAuditMiddleware_SingleLineSchemaAndCanonicalActions verifies AC-4:
// single-line JSON emission with all 8 required fields, fallback http_request,
// and enrichment via SetAuditEvent / SetAuditIdentity for every canonical action.
func TestAuditMiddleware_SingleLineSchemaAndCanonicalActions(t *testing.T) {
	// Passing nil writer must succeed without panicking (defaults to os.Stdout).
	if mw := AuditMiddleware(nil); mw == nil {
		t.Fatal("AuditMiddleware(nil) returned nil middleware")
	}

	var buf syncBuffer
	e := echo.New()
	e.Use(AuditMiddleware(&buf))

	e.GET("/api/ping", func(c echo.Context) error {
		c.Set("unified_user", &UnifiedUserContext{StudentID: "65070501111", Role: "student"})
		return c.String(http.StatusOK, "pong")
	})

	// 1. Default fallback action: http_request.
	req := httptest.NewRequest(http.MethodGet, "/api/ping", nil)
	req.RemoteAddr = "10.35.123.50:41234"
	rec := httptest.NewRecorder()
	e.ServeHTTP(rec, req)
	if rec.Code != http.StatusOK {
		t.Fatalf("expected 200 OK, got %d", rec.Code)
	}

	records := parseAuditLines(t, buf.String())
	if len(records) != 1 {
		t.Fatalf("expected exactly 1 audit JSON line, got %d:\n%s", len(records), buf.String())
	}
	assertRequiredAuditFields(t, records[0])
	if records[0]["action"] != "http_request" {
		t.Errorf("expected fallback action 'http_request', got %#v", records[0]["action"])
	}
	if records[0]["user"] != "65070501111" || records[0]["role"] != "student" {
		t.Errorf("expected user=65070501111 role=student, got user=%#v role=%#v", records[0]["user"], records[0]["role"])
	}
	if records[0]["target"] != "/api/ping" {
		t.Errorf("expected target '/api/ping', got %#v", records[0]["target"])
	}
	if int(records[0]["status"].(float64)) != http.StatusOK {
		t.Errorf("expected status 200, got %#v", records[0]["status"])
	}

	// 2. Every canonical action enriched via SetAuditEvent + SetAuditIdentity emits exactly 1 line.
	canonicalCases := []struct {
		action string
		target string
		user   string
		role   string
		status int
	}{
		{"sso_login_success", "/api/auth/sso", "65070501111", "student", http.StatusFound},
		{"sso_login_failure", "/api/auth/sso", "anonymous", "anonymous", http.StatusUnauthorized},
		{"auth_denied", "/api/admin/status", "anonymous", "anonymous", http.StatusUnauthorized},
		{"rbac_denied", "/api/admin/status", "65070501111", "student", http.StatusForbidden},
		{"cross_tenant_denied", "/65070502222/jupyter", "65070501111", "student", http.StatusForbidden},
		{"lab_launch", "01_intro.ipynb", "65070501111", "student", http.StatusFound},
		{"lab_clone", "01_intro.ipynb", "65070501111", "student", http.StatusOK},
		{"session_spawn", "jupyterlab", "65070501111", "student", http.StatusOK},
		{"session_delete", "sess-1234", "65070501111", "student", http.StatusOK},
		{"slurm_job_submit", "batch-gpu", "65070501111", "student", http.StatusOK},
		{"slurm_job_cancel", "4201", "65070501111", "student", http.StatusOK},
	}

	for _, tc := range canonicalCases {
		t.Run(tc.action, func(t *testing.T) {
			buf.Reset()
			eCase := echo.New()
			eCase.Use(AuditMiddleware(&buf))
			eCase.GET("/test-event", func(c echo.Context) error {
				SetAuditIdentity(c, tc.user, tc.role)
				SetAuditEvent(c, tc.action, tc.target)
				return c.String(tc.status, "done")
			})

			r := httptest.NewRequest(http.MethodGet, "/test-event", nil)
			r.RemoteAddr = "10.35.123.51:50000"
			w := httptest.NewRecorder()
			eCase.ServeHTTP(w, r)

			lines := parseAuditLines(t, buf.String())
			if len(lines) != 1 {
				t.Fatalf("expected exactly 1 audit line for %s, got %d:\n%s", tc.action, len(lines), buf.String())
			}
			assertRequiredAuditFields(t, lines[0])
			if lines[0]["action"] != tc.action {
				t.Errorf("expected action %q, got %#v", tc.action, lines[0]["action"])
			}
			if lines[0]["target"] != tc.target {
				t.Errorf("expected target %q, got %#v", tc.target, lines[0]["target"])
			}
			if lines[0]["user"] != tc.user {
				t.Errorf("expected user %q, got %#v", tc.user, lines[0]["user"])
			}
			if lines[0]["role"] != tc.role {
				t.Errorf("expected role %q, got %#v", tc.role, lines[0]["role"])
			}
			if int(lines[0]["status"].(float64)) != tc.status {
				t.Errorf("expected status %d, got %#v", tc.status, lines[0]["status"])
			}
		})
	}
}

// TestAuditMiddleware_RealHandlers_SSO_RBAC_CrossTenant_And_Labs verifies AC-4 and AC-7
// against real Portal handlers and middleware (handleSSO, loginAction, handleVLLMAuth,
// UnifiedJWTMiddleware, RequireRole, TenantIsolationMiddleware, handleCloneLab, handleLaunchLab).
func TestAuditMiddleware_RealHandlers_SSO_RBAC_CrossTenant_And_Labs(t *testing.T) {
	secret := []byte("wp13c-audit-test-hs256-secret-32b")
	verifier := NewUnifiedJWTVerifier(UnifiedAuthConfig{
		DevSecret:  secret,
		AllowedAud: []string{"cpe-ai-sandbox"},
	})
	app := &AppServer{jwtVerifier: verifier}
	studentJWT := mintAuditTestHS256JWT(t, secret, "65070501234", "student")

	// Prepare temporary LABS_DIR, PROJECTS_DIR, and Slurm JWT key for real handlers.
	labsDir := t.TempDir()
	projectsDir := t.TempDir()
	if err := os.WriteFile(filepath.Join(labsDir, "intro.ipynb"), []byte(`{"cells":[]}`), 0644); err != nil {
		t.Fatalf("failed to seed lab notebook: %v", err)
	}
	slurmKeyFile := filepath.Join(t.TempDir(), "jwt_hs256.key")
	if err := os.WriteFile(slurmKeyFile, secret, 0600); err != nil {
		t.Fatalf("failed to write slurm key file: %v", err)
	}
	t.Setenv("LABS_DIR", labsDir)
	t.Setenv("PROJECTS_DIR", projectsDir)
	t.Setenv("UNIVERSITY_JWT_SECRET", string(secret))

	origKeyPath := jwtKeyPath
	origIdentityMgr := identityManager
	origSM := sessionManager
	origProbe := labReadyProbe
	origManifestLookup := lookupJupyterManifest
	defer func() {
		jwtKeyPath = origKeyPath
		identityManager = origIdentityMgr
		sessionManager = origSM
		labReadyProbe = origProbe
		lookupJupyterManifest = origManifestLookup
	}()

	jwtKeyPath = slurmKeyFile
	identityManager = nil
	fakeClient := fake.NewSimpleClientset()
	sessionManager = &SessionManager{
		client:     fakeClient,
		namespace:  "workload",
		traefikDir: t.TempDir(),
	}
	labReadyProbe = func(_ context.Context, _ string) error { return nil }
	lookupJupyterManifest = func(_ string) *AppManifest {
		return &AppManifest{
			ID:        "jupyterlab",
			Name:      "JupyterLab",
			Type:      "interactive",
			Image:     "interactive-jupyter:latest",
			SlurmArgs: map[string]string{"cpus-per-task": "2", "mem": "4G"},
		}
	}

	var buf syncBuffer
	e := echo.New()
	e.Use(AuditMiddleware(&buf))

	e.GET("/api/auth/sso", app.handleSSO)
	e.POST("/login", loginAction)
	e.GET("/api/auth/vllm", handleVLLMAuth)

	adminGroup := e.Group("/api/admin")
	adminGroup.Use(UnifiedJWTMiddleware(verifier))
	adminGroup.Use(RequireRole("admin"))
	adminGroup.GET("/status", func(c echo.Context) error {
		return c.JSON(http.StatusOK, map[string]string{"status": "ok"})
	})

	proxyGroup := e.Group("/:user/:app")
	proxyGroup.Use(UnifiedJWTMiddleware(verifier))
	proxyGroup.Use(TenantIsolationMiddleware())
	proxyGroup.GET("", func(c echo.Context) error {
		return c.String(http.StatusOK, "workspace")
	})

	uiGroup := e.Group("")
	uiGroup.Use(UnifiedJWTMiddleware(verifier))
	uiGroup.POST("/api/labs/clone", handleCloneLab)
	uiGroup.GET("/launch", handleLaunchLab)

	// 1. SSO login success via /api/auth/sso.
	buf.Reset()
	req := httptest.NewRequest(http.MethodGet, "/api/auth/sso?token="+studentJWT+"&redirect=/workspaces", nil)
	rec := httptest.NewRecorder()
	e.ServeHTTP(rec, req)
	if rec.Code != http.StatusFound {
		t.Fatalf("expected 302 from valid SSO, got %d", rec.Code)
	}
	lines := parseAuditLines(t, buf.String())
	if len(lines) != 1 {
		t.Fatalf("expected 1 audit line for SSO success, got %d", len(lines))
	}
	assertRequiredAuditFields(t, lines[0])
	if lines[0]["action"] != "sso_login_success" || int(lines[0]["status"].(float64)) != http.StatusFound {
		t.Errorf("expected action=sso_login_success status=302, got %#v", lines[0])
	}
	if lines[0]["user"] != "65070501234" || lines[0]["role"] != "student" {
		t.Errorf("expected user=65070501234 role=student, got %#v / %#v", lines[0]["user"], lines[0]["role"])
	}

	// 2. SSO login failure via /api/auth/sso.
	buf.Reset()
	req = httptest.NewRequest(http.MethodGet, "/api/auth/sso?token=invalid.token.value", nil)
	rec = httptest.NewRecorder()
	e.ServeHTTP(rec, req)
	if rec.Code != http.StatusUnauthorized {
		t.Fatalf("expected 401 from invalid SSO, got %d", rec.Code)
	}
	lines = parseAuditLines(t, buf.String())
	if len(lines) != 1 {
		t.Fatalf("expected 1 audit line for SSO failure, got %d", len(lines))
	}
	assertRequiredAuditFields(t, lines[0])
	if lines[0]["action"] != "sso_login_failure" || int(lines[0]["status"].(float64)) != http.StatusUnauthorized {
		t.Errorf("expected action=sso_login_failure status=401, got %#v", lines[0])
	}

	// 3. Unauthenticated JSON request -> 401 auth_denied.
	buf.Reset()
	req = httptest.NewRequest(http.MethodGet, "/api/admin/status", nil)
	req.Header.Set("Accept", "application/json")
	rec = httptest.NewRecorder()
	e.ServeHTTP(rec, req)
	if rec.Code != http.StatusUnauthorized {
		t.Fatalf("expected 401 for unauthenticated API request, got %d", rec.Code)
	}
	lines = parseAuditLines(t, buf.String())
	if len(lines) != 1 {
		t.Fatalf("expected 1 audit line for 401 auth_denied, got %d", len(lines))
	}
	assertRequiredAuditFields(t, lines[0])
	if lines[0]["action"] != "auth_denied" || int(lines[0]["status"].(float64)) != http.StatusUnauthorized {
		t.Errorf("expected action=auth_denied status=401, got %#v", lines[0])
	}

	// 4. Unauthenticated HTML browser request -> 302 auth_denied.
	buf.Reset()
	req = httptest.NewRequest(http.MethodGet, "/api/admin/status", nil)
	req.Header.Set("Accept", "text/html")
	rec = httptest.NewRecorder()
	e.ServeHTTP(rec, req)
	if rec.Code != http.StatusFound {
		t.Fatalf("expected 302 for unauthenticated HTML request, got %d", rec.Code)
	}
	lines = parseAuditLines(t, buf.String())
	if len(lines) != 1 {
		t.Fatalf("expected 1 audit line for 302 auth_denied, got %d", len(lines))
	}
	assertRequiredAuditFields(t, lines[0])
	if lines[0]["action"] != "auth_denied" || int(lines[0]["status"].(float64)) != http.StatusFound {
		t.Errorf("expected action=auth_denied status=302, got %#v", lines[0])
	}

	// 5. AC-7: Student attempting admin route -> 403 rbac_denied with authenticated user & role.
	buf.Reset()
	req = httptest.NewRequest(http.MethodGet, "/api/admin/status", nil)
	req.Header.Set("Authorization", "Bearer "+studentJWT)
	rec = httptest.NewRecorder()
	e.ServeHTTP(rec, req)
	if rec.Code != http.StatusForbidden {
		t.Fatalf("expected 403 for student hitting /api/admin/status, got %d", rec.Code)
	}
	lines = parseAuditLines(t, buf.String())
	if len(lines) != 1 {
		t.Fatalf("expected 1 audit line for rbac_denied, got %d", len(lines))
	}
	assertRequiredAuditFields(t, lines[0])
	if lines[0]["action"] != "rbac_denied" || int(lines[0]["status"].(float64)) != http.StatusForbidden {
		t.Errorf("expected action=rbac_denied status=403, got %#v", lines[0])
	}
	if lines[0]["user"] != "65070501234" || lines[0]["role"] != "student" {
		t.Errorf("expected authenticated user=65070501234 role=student on rbac_denied, got %#v", lines[0])
	}

	// 6. AC-7: Student attempting another student's workspace -> 403 cross_tenant_denied.
	buf.Reset()
	req = httptest.NewRequest(http.MethodGet, "/65070509999/jupyter", nil)
	req.Header.Set("Authorization", "Bearer "+studentJWT)
	rec = httptest.NewRecorder()
	e.ServeHTTP(rec, req)
	if rec.Code != http.StatusForbidden {
		t.Fatalf("expected 403 for cross-tenant workspace access, got %d", rec.Code)
	}
	lines = parseAuditLines(t, buf.String())
	if len(lines) != 1 {
		t.Fatalf("expected 1 audit line for cross_tenant_denied, got %d", len(lines))
	}
	assertRequiredAuditFields(t, lines[0])
	if lines[0]["action"] != "cross_tenant_denied" || int(lines[0]["status"].(float64)) != http.StatusForbidden {
		t.Errorf("expected action=cross_tenant_denied status=403, got %#v", lines[0])
	}
	if lines[0]["user"] != "65070501234" || lines[0]["role"] != "student" {
		t.Errorf("expected authenticated user=65070501234 role=student on cross_tenant_denied, got %#v", lines[0])
	}

	// 7. Lab clone -> 200 lab_clone.
	buf.Reset()
	req = httptest.NewRequest(http.MethodPost, "/api/labs/clone", strings.NewReader(`{"lab":"intro.ipynb"}`))
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Authorization", "Bearer "+studentJWT)
	rec = httptest.NewRecorder()
	e.ServeHTTP(rec, req)
	if rec.Code != http.StatusOK {
		t.Fatalf("expected 200 from handleCloneLab, got %d: %s", rec.Code, rec.Body.String())
	}
	lines = parseAuditLines(t, buf.String())
	if len(lines) != 1 {
		t.Fatalf("expected 1 audit line for lab_clone, got %d", len(lines))
	}
	assertRequiredAuditFields(t, lines[0])
	if lines[0]["action"] != "lab_clone" || int(lines[0]["status"].(float64)) != http.StatusOK {
		t.Errorf("expected action=lab_clone status=200, got %#v", lines[0])
	}
	if lines[0]["user"] != "65070501234" || lines[0]["role"] != "student" {
		t.Errorf("expected user=65070501234 role=student on lab_clone, got %#v", lines[0])
	}

	// 8. Lab launch via real handleLaunchLab -> 302 lab_launch.
	buf.Reset()
	req = httptest.NewRequest(http.MethodGet, "/launch?lab=intro.ipynb", nil)
	req.Header.Set("Authorization", "Bearer "+studentJWT)
	rec = httptest.NewRecorder()
	e.ServeHTTP(rec, req)
	if rec.Code != http.StatusFound {
		t.Fatalf("expected 302 from handleLaunchLab, got %d: %s", rec.Code, rec.Body.String())
	}
	lines = parseAuditLines(t, buf.String())
	if len(lines) != 1 {
		t.Fatalf("expected 1 audit line for lab_launch, got %d", len(lines))
	}
	assertRequiredAuditFields(t, lines[0])
	if lines[0]["action"] != "lab_launch" || int(lines[0]["status"].(float64)) != http.StatusFound {
		t.Errorf("expected action=lab_launch status=302, got %#v", lines[0])
	}
	if lines[0]["user"] != "65070501234" || lines[0]["role"] != "student" {
		t.Errorf("expected user=65070501234 role=student on lab_launch, got %#v", lines[0])
	}

	// 9. POST /login via real loginAction (success -> 303 sso_login_success, failure -> 401 sso_login_failure).
	buf.Reset()
	form := url.Values{}
	form.Set("jwt_token", studentJWT)
	req = httptest.NewRequest(http.MethodPost, "/login", strings.NewReader(form.Encode()))
	req.Header.Set("Content-Type", "application/x-www-form-urlencoded")
	rec = httptest.NewRecorder()
	e.ServeHTTP(rec, req)
	if rec.Code != http.StatusSeeOther {
		t.Fatalf("expected 303 from valid POST /login, got %d: %s", rec.Code, rec.Body.String())
	}
	lines = parseAuditLines(t, buf.String())
	if len(lines) != 1 {
		t.Fatalf("expected 1 audit line for POST /login success, got %d", len(lines))
	}
	assertRequiredAuditFields(t, lines[0])
	if lines[0]["action"] != "sso_login_success" || int(lines[0]["status"].(float64)) != http.StatusSeeOther {
		t.Errorf("expected action=sso_login_success status=303, got %#v", lines[0])
	}
	if lines[0]["user"] != "65070501234" {
		t.Errorf("expected user=65070501234 on POST /login success, got %#v", lines[0])
	}

	buf.Reset()
	badForm := url.Values{}
	badForm.Set("jwt_token", "invalid.login.token")
	req = httptest.NewRequest(http.MethodPost, "/login", strings.NewReader(badForm.Encode()))
	req.Header.Set("Content-Type", "application/x-www-form-urlencoded")
	rec = httptest.NewRecorder()
	e.ServeHTTP(rec, req)
	if rec.Code != http.StatusUnauthorized {
		t.Fatalf("expected 401 from invalid POST /login, got %d", rec.Code)
	}
	lines = parseAuditLines(t, buf.String())
	if len(lines) != 1 {
		t.Fatalf("expected 1 audit line for POST /login failure, got %d", len(lines))
	}
	assertRequiredAuditFields(t, lines[0])
	if lines[0]["action"] != "sso_login_failure" || int(lines[0]["status"].(float64)) != http.StatusUnauthorized {
		t.Errorf("expected action=sso_login_failure status=401, got %#v", lines[0])
	}

	// 10. GET /api/auth/vllm via real handleVLLMAuth (401 -> auth_denied).
	buf.Reset()
	req = httptest.NewRequest(http.MethodGet, "/api/auth/vllm", nil)
	rec = httptest.NewRecorder()
	e.ServeHTTP(rec, req)
	if rec.Code != http.StatusUnauthorized {
		t.Fatalf("expected 401 from unauthenticated /api/auth/vllm, got %d", rec.Code)
	}
	lines = parseAuditLines(t, buf.String())
	if len(lines) != 1 {
		t.Fatalf("expected 1 audit line for /api/auth/vllm 401, got %d", len(lines))
	}
	assertRequiredAuditFields(t, lines[0])
	if lines[0]["action"] != "auth_denied" || int(lines[0]["status"].(float64)) != http.StatusUnauthorized {
		t.Errorf("expected action=auth_denied status=401 on /api/auth/vllm, got %#v", lines[0])
	}
}

// TestAuditMiddleware_RealHandlers_SessionsAndSlurmJobs verifies AC-4 against real
// submitJob and cancelJob handlers for interactive session_spawn / session_delete
// and batch slurm_job_submit / slurm_job_cancel.
func TestAuditMiddleware_RealHandlers_SessionsAndSlurmJobs(t *testing.T) {
	secret := []byte("wp13c-jobs-audit-test-secret-32b")
	verifier := NewUnifiedJWTVerifier(UnifiedAuthConfig{
		DevSecret:  secret,
		AllowedAud: []string{"cpe-ai-sandbox"},
	})
	studentJWT := mintAuditTestHS256JWT(t, secret, "65070501234", "student")

	projectsDir := t.TempDir()
	projectWorkspace := filepath.Join(projectsDir, "project1")
	if err := os.MkdirAll(projectWorkspace, 0755); err != nil {
		t.Fatalf("failed to create project workspace: %v", err)
	}
	scriptContent := "#!/bin/bash\n#SBATCH --partition=batch-cpu\necho hello\n"
	if err := os.WriteFile(filepath.Join(projectWorkspace, "train.slurm"), []byte(scriptContent), 0644); err != nil {
		t.Fatalf("failed to write test slurm script: %v", err)
	}
	t.Setenv("PROJECTS_DIR", projectsDir)

	slurmStub := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		switch {
		case r.Method == http.MethodPost && r.URL.Path == "/slurm/v0.0.42/job/submit":
			_, _ = w.Write([]byte(`{"job_id": 101}`))
		case r.Method == http.MethodGet && r.URL.Path == "/slurm/v0.0.42/job/101":
			_, _ = w.Write([]byte(`{"jobs": [{"job_id": 101}]}`))
		case r.Method == http.MethodDelete && r.URL.Path == "/slurm/v0.0.42/job/101":
			_, _ = w.Write([]byte(`{}`))
		default:
			http.NotFound(w, r)
		}
	}))
	defer slurmStub.Close()

	origSlurmURL := slurmRestURL
	origIdentityMgr := identityManager
	origSM := sessionManager
	origScanApps := scanAppsFunc
	origJWTKeyPath := jwtKeyPath
	origTokenLifespan := tokenLifespan
	defer func() {
		slurmRestURL = origSlurmURL
		identityManager = origIdentityMgr
		sessionManager = origSM
		scanAppsFunc = origScanApps
		jwtKeyPath = origJWTKeyPath
		tokenLifespan = origTokenLifespan
	}()

	slurmKeyFile := filepath.Join(t.TempDir(), "slurm_hs256.key")
	if err := os.WriteFile(slurmKeyFile, []byte("wp13c-test-slurm-signing-key-32b"), 0o600); err != nil {
		t.Fatalf("failed to write temp slurm key: %v", err)
	}
	jwtKeyPath = slurmKeyFile
	tokenLifespan = 1800
	slurmSessionJWT, err := makeSlurmToken("65070501234", "project1")
	if err != nil {
		t.Fatalf("failed to mint Slurm session JWT: %v", err)
	}

	slurmRestURL = slurmStub.URL
	identityManager = nil
	scanAppsFunc = func(_ string) []AppManifest {
		return []AppManifest{
			{
				ID:        "jupyterlab",
				Name:      "JupyterLab",
				Type:      "interactive",
				Image:     "interactive-jupyter:latest",
				SlurmArgs: map[string]string{"cpus-per-task": "2", "mem": "4G"},
			},
		}
	}

	fakeClient := fake.NewSimpleClientset(
		&corev1.Pod{ObjectMeta: metav1.ObjectMeta{Name: "session-sess42", Namespace: "workload"}},
		&corev1.Service{ObjectMeta: metav1.ObjectMeta{Name: "svc-sess42", Namespace: "workload"}},
		&networkingv1.Ingress{ObjectMeta: metav1.ObjectMeta{Name: "ing-sess42", Namespace: "workload"}},
	)
	sessionManager = &SessionManager{
		client:     fakeClient,
		namespace:  "workload",
		traefikDir: t.TempDir(),
	}

	var buf syncBuffer
	e := echo.New()
	e.Use(AuditMiddleware(&buf))
	ui := e.Group("")
	ui.Use(UnifiedJWTMiddleware(verifier))
	ui.POST("/jobs/submit", submitJob)
	ui.DELETE("/jobs/:job_id", cancelJob)

	// 1. Interactive session_spawn via POST /jobs/submit (app_id=jupyterlab).
	buf.Reset()
	req := httptest.NewRequest(http.MethodPost, "/jobs/submit", strings.NewReader(`{"app_id":"jupyterlab"}`))
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Authorization", "Bearer "+studentJWT)
	rec := httptest.NewRecorder()
	e.ServeHTTP(rec, req)
	if rec.Code != http.StatusOK {
		t.Fatalf("expected 200 from interactive submitJob, got %d: %s", rec.Code, rec.Body.String())
	}
	lines := parseAuditLines(t, buf.String())
	if len(lines) != 1 {
		t.Fatalf("expected 1 audit line for session_spawn, got %d", len(lines))
	}
	assertRequiredAuditFields(t, lines[0])
	if lines[0]["action"] != "session_spawn" || int(lines[0]["status"].(float64)) != http.StatusOK {
		t.Errorf("expected action=session_spawn status=200, got %#v", lines[0])
	}
	if lines[0]["user"] != "65070501234" || lines[0]["role"] != "student" {
		t.Errorf("expected user=65070501234 role=student on session_spawn, got %#v", lines[0])
	}

	// 2. Interactive session_delete via DELETE /jobs/sess42.
	buf.Reset()
	req = httptest.NewRequest(http.MethodDelete, "/jobs/sess42", nil)
	req.Header.Set("Authorization", "Bearer "+studentJWT)
	rec = httptest.NewRecorder()
	e.ServeHTTP(rec, req)
	if rec.Code != http.StatusOK {
		t.Fatalf("expected 200 from interactive cancelJob, got %d: %s", rec.Code, rec.Body.String())
	}
	lines = parseAuditLines(t, buf.String())
	if len(lines) != 1 {
		t.Fatalf("expected 1 audit line for session_delete, got %d", len(lines))
	}
	assertRequiredAuditFields(t, lines[0])
	if lines[0]["action"] != "session_delete" || int(lines[0]["status"].(float64)) != http.StatusOK {
		t.Errorf("expected action=session_delete status=200, got %#v", lines[0])
	}
	if lines[0]["user"] != "65070501234" || lines[0]["role"] != "student" {
		t.Errorf("expected user=65070501234 role=student on session_delete, got %#v", lines[0])
	}

	// 3. Batch slurm_job_submit via POST /jobs/submit (script_path=train.slurm).
	buf.Reset()
	req = httptest.NewRequest(http.MethodPost, "/jobs/submit", strings.NewReader(`{"script_path":"train.slurm"}`))
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Authorization", "Bearer "+studentJWT)
	req.AddCookie(&http.Cookie{Name: "session", Value: slurmSessionJWT})
	rec = httptest.NewRecorder()
	e.ServeHTTP(rec, req)
	if rec.Code != http.StatusOK {
		t.Fatalf("expected 200 from batch submitJob, got %d: %s", rec.Code, rec.Body.String())
	}
	lines = parseAuditLines(t, buf.String())
	if len(lines) != 1 {
		t.Fatalf("expected 1 audit line for slurm_job_submit, got %d", len(lines))
	}
	assertRequiredAuditFields(t, lines[0])
	if lines[0]["action"] != "slurm_job_submit" || int(lines[0]["status"].(float64)) != http.StatusOK {
		t.Errorf("expected action=slurm_job_submit status=200, got %#v", lines[0])
	}
	if lines[0]["user"] != "65070501234" || lines[0]["role"] != "student" {
		t.Errorf("expected user=65070501234 role=student on slurm_job_submit, got %#v", lines[0])
	}

	// 4. Batch slurm_job_cancel via DELETE /jobs/101.
	sessionManager = nil
	buf.Reset()
	req = httptest.NewRequest(http.MethodDelete, "/jobs/101", nil)
	req.Header.Set("Authorization", "Bearer "+studentJWT)
	req.AddCookie(&http.Cookie{Name: "session", Value: slurmSessionJWT})
	rec = httptest.NewRecorder()
	e.ServeHTTP(rec, req)
	if rec.Code != http.StatusOK {
		t.Fatalf("expected 200 from batch cancelJob, got %d: %s", rec.Code, rec.Body.String())
	}
	lines = parseAuditLines(t, buf.String())
	if len(lines) != 1 {
		t.Fatalf("expected 1 audit line for slurm_job_cancel, got %d", len(lines))
	}
	assertRequiredAuditFields(t, lines[0])
	if lines[0]["action"] != "slurm_job_cancel" || int(lines[0]["status"].(float64)) != http.StatusOK {
		t.Errorf("expected action=slurm_job_cancel status=200, got %#v", lines[0])
	}
	if lines[0]["user"] != "65070501234" || lines[0]["role"] != "student" {
		t.Errorf("expected user=65070501234 role=student on slurm_job_cancel, got %#v", lines[0])
	}
}

// TestAuditMiddleware_SecretRedactionNegativeProof verifies AC-5:
// raw JWTs in Authorization headers, sandbox_token/session cookies, form jwt_token,
// and ?token= query strings MUST NEVER appear anywhere in emitted audit JSON output
// (on success or 401/302 failures).
func TestAuditMiddleware_SecretRedactionNegativeProof(t *testing.T) {
	secret := []byte("wp13c-secret-redaction-test-key!!")
	verifier := NewUnifiedJWTVerifier(UnifiedAuthConfig{
		DevSecret:  secret,
		AllowedAud: []string{"cpe-ai-sandbox"},
	})
	app := &AppServer{jwtVerifier: verifier}

	validSentinelJWT := mintAuditTestHS256JWT(t, secret, "65070507777", "student")
	invalidSentinelJWT := "sentinel-invalid-jwt-secret-999999"
	slurmSentinelCookie := "sentinel-slurm-session-jwt-888888"
	formSentinelJWT := "sentinel-form-jwt-secret-777777"

	var buf syncBuffer
	e := echo.New()
	e.Use(AuditMiddleware(&buf))
	e.GET("/api/auth/sso", app.handleSSO)
	e.GET("/login", loginPage)
	e.POST("/login", loginAction)

	protected := e.Group("/api/protected")
	protected.Use(UnifiedJWTMiddleware(verifier))
	protected.GET("", func(c echo.Context) error {
		return c.String(http.StatusOK, "secret-ok")
	})

	// 1. SSO success with ?token=
	req := httptest.NewRequest(http.MethodGet, "/api/auth/sso?token="+validSentinelJWT+"&redirect=/", nil)
	e.ServeHTTP(httptest.NewRecorder(), req)

	// 2. SSO failure (401) with ?token=
	req = httptest.NewRequest(http.MethodGet, "/api/auth/sso?token="+invalidSentinelJWT, nil)
	e.ServeHTTP(httptest.NewRecorder(), req)

	// 3. /login GET failure (401) with ?token=
	req = httptest.NewRequest(http.MethodGet, "/login?token="+invalidSentinelJWT, nil)
	e.ServeHTTP(httptest.NewRecorder(), req)

	// 4. /login POST failure (401) with form jwt_token=<sentinel>
	form := url.Values{}
	form.Set("jwt_token", formSentinelJWT)
	req = httptest.NewRequest(http.MethodPost, "/login", strings.NewReader(form.Encode()))
	req.Header.Set("Content-Type", "application/x-www-form-urlencoded")
	e.ServeHTTP(httptest.NewRecorder(), req)

	// 5. Protected route with Authorization: Bearer <validSentinelJWT>
	req = httptest.NewRequest(http.MethodGet, "/api/protected?token="+invalidSentinelJWT, nil)
	req.Header.Set("Authorization", "Bearer "+validSentinelJWT)
	e.ServeHTTP(httptest.NewRecorder(), req)

	// 6. Protected route (200) with sandbox_token and session cookies
	req = httptest.NewRequest(http.MethodGet, "/api/protected", nil)
	req.AddCookie(&http.Cookie{Name: "sandbox_token", Value: validSentinelJWT})
	req.AddCookie(&http.Cookie{Name: "session", Value: slurmSentinelCookie})
	e.ServeHTTP(httptest.NewRecorder(), req)

	// 7. Protected route (401) with invalid cookie-only credentials
	req = httptest.NewRequest(http.MethodGet, "/api/protected", nil)
	req.Header.Set("Accept", "application/json")
	req.AddCookie(&http.Cookie{Name: "sandbox_token", Value: invalidSentinelJWT})
	req.AddCookie(&http.Cookie{Name: "session", Value: slurmSentinelCookie})
	e.ServeHTTP(httptest.NewRecorder(), req)

	// 8. Protected route HTML failure (302) with invalid Bearer token + ?token=
	req = httptest.NewRequest(http.MethodGet, "/api/protected?token="+invalidSentinelJWT, nil)
	req.Header.Set("Accept", "text/html")
	req.Header.Set("Authorization", "Bearer "+invalidSentinelJWT)
	e.ServeHTTP(httptest.NewRecorder(), req)

	rawOutput := buf.String()
	records := parseAuditLines(t, rawOutput)
	if len(records) != 8 {
		t.Fatalf("expected 8 audit lines, got %d:\n%s", len(records), rawOutput)
	}

	forbiddenSubstrings := []string{
		validSentinelJWT,
		invalidSentinelJWT,
		slurmSentinelCookie,
		formSentinelJWT,
		"Bearer ",
		"sandbox_token=",
		"session=",
		"?token=",
	}
	for _, forbidden := range forbiddenSubstrings {
		if strings.Contains(rawOutput, forbidden) {
			t.Errorf("SECRET LEAK: audit log output contained forbidden substring %q\noutput:\n%s", forbidden, rawOutput)
		}
	}

	for i, rec := range records {
		target, _ := rec["target"].(string)
		if strings.Contains(target, "?") {
			t.Errorf("record %d target must not include query string, got %q", i, target)
		}
	}
}

// TestAuditMiddleware_NoiseSuppressionAndAuthVerifyFailure verifies AC-6:
// 200 responses on /healthz, /metrics, and /api/auth/verify emit zero log lines,
// whereas 401 on /api/auth/verify emits an auth_denied audit line.
func TestAuditMiddleware_NoiseSuppressionAndAuthVerifyFailure(t *testing.T) {
	secret := []byte("wp13c-noise-suppression-secret-32b")
	verifier := NewUnifiedJWTVerifier(UnifiedAuthConfig{
		DevSecret:  secret,
		AllowedAud: []string{"cpe-ai-sandbox"},
	})
	app := &AppServer{jwtVerifier: verifier}
	validJWT := mintAuditTestHS256JWT(t, secret, "65070501234", "student")

	var buf syncBuffer
	e := echo.New()
	e.Use(AuditMiddleware(&buf))
	e.GET("/healthz", handleHealthz)
	e.GET("/metrics", func(c echo.Context) error {
		return c.String(http.StatusOK, "# metrics\n")
	})
	e.GET("/api/auth/verify", app.handleAuthVerify)

	// 1. 200 on /healthz -> 0 lines.
	rec := httptest.NewRecorder()
	e.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "/healthz", nil))
	if rec.Code != http.StatusOK {
		t.Fatalf("expected 200 from /healthz, got %d", rec.Code)
	}

	// 2. 200 on /metrics -> 0 lines.
	rec = httptest.NewRecorder()
	e.ServeHTTP(rec, httptest.NewRequest(http.MethodGet, "/metrics", nil))
	if rec.Code != http.StatusOK {
		t.Fatalf("expected 200 from /metrics, got %d", rec.Code)
	}

	// 3. 200 on authenticated /api/auth/verify -> 0 lines.
	req := httptest.NewRequest(http.MethodGet, "/api/auth/verify", nil)
	req.Header.Set("Authorization", "Bearer "+validJWT)
	rec = httptest.NewRecorder()
	e.ServeHTTP(rec, req)
	if rec.Code != http.StatusOK {
		t.Fatalf("expected 200 from authenticated /api/auth/verify, got %d", rec.Code)
	}

	if lines := parseAuditLines(t, buf.String()); len(lines) != 0 {
		t.Fatalf("expected 0 audit log lines for 200 on /healthz, /metrics, /api/auth/verify; got %d:\n%s", len(lines), buf.String())
	}

	// 4. 401 on unauthenticated /api/auth/verify -> MUST emit 1 auth_denied line.
	req = httptest.NewRequest(http.MethodGet, "/api/auth/verify", nil)
	req.Header.Set("Accept", "application/json")
	rec = httptest.NewRecorder()
	e.ServeHTTP(rec, req)
	if rec.Code != http.StatusUnauthorized {
		t.Fatalf("expected 401 from unauthenticated /api/auth/verify, got %d", rec.Code)
	}

	lines := parseAuditLines(t, buf.String())
	if len(lines) != 1 {
		t.Fatalf("expected 1 audit log line for 401 on /api/auth/verify, got %d:\n%s", len(lines), buf.String())
	}
	assertRequiredAuditFields(t, lines[0])
	if lines[0]["action"] != "auth_denied" {
		t.Errorf("expected action 'auth_denied' on 401 /api/auth/verify, got %#v", lines[0]["action"])
	}
	if int(lines[0]["status"].(float64)) != http.StatusUnauthorized {
		t.Errorf("expected status 401, got %#v", lines[0]["status"])
	}
}

// TestAuditMiddleware_ConcurrencyRaceSafety verifies zero data races under `go test -race`
// when concurrent requests hit AuditMiddleware simultaneously.
func TestAuditMiddleware_ConcurrencyRaceSafety(t *testing.T) {
	var buf syncBuffer
	e := echo.New()
	e.Use(AuditMiddleware(&buf))

	e.GET("/healthz", handleHealthz)
	e.POST("/jobs/submit", func(c echo.Context) error {
		SetAuditIdentity(c, "student-race", "student")
		SetAuditEvent(c, "slurm_job_submit", "batch-cpu")
		return c.String(http.StatusOK, "submitted")
	})

	const workers = 8
	const perWorker = 10
	var wg sync.WaitGroup

	for w := 0; w < workers; w++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			for i := 0; i < perWorker; i++ {
				// Half noisy suppressed requests, half audited requests.
				hRec := httptest.NewRecorder()
				e.ServeHTTP(hRec, httptest.NewRequest(http.MethodGet, "/healthz", nil))
				if hRec.Code != http.StatusOK {
					t.Errorf("expected 200 on /healthz, got %d", hRec.Code)
				}

				jRec := httptest.NewRecorder()
				e.ServeHTTP(jRec, httptest.NewRequest(http.MethodPost, "/jobs/submit", nil))
				if jRec.Code != http.StatusOK {
					t.Errorf("expected 200 on /jobs/submit, got %d", jRec.Code)
				}
			}
		}()
	}

	wg.Wait()

	lines := parseAuditLines(t, buf.String())
	expected := workers * perWorker
	if len(lines) != expected {
		t.Fatalf("expected %d audit lines from concurrent requests, got %d", expected, len(lines))
	}
	for i, line := range lines {
		if line["action"] != "slurm_job_submit" {
			t.Errorf("line %d: expected action slurm_job_submit, got %#v", i, line["action"])
		}
	}
}
