package main

import (
	"bytes"
	"context"
	"database/sql"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"testing"

	"github.com/golang-jwt/jwt/v5"
	"github.com/labstack/echo/v4"
	_ "github.com/mattn/go-sqlite3"
	"gopkg.in/yaml.v3"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/client-go/kubernetes/fake"
)

func TestWP14C_ManifestNVAndSlurmFields(t *testing.T) {
	targetApp := &AppManifest{
		ID:          "python-gpu",
		Type:        "batch",
		ImageFile:   "python-gpu.sif",
		SourcePath:  "/mnt/storage/common/software",
		ExecCommand: "python3 train.py",
	}
	finalSlurmArgs := map[string]string{
		"partition": "batch-gpu",
		"gres":      "gpu:1",
		"mem":       "10G",
		"time":      "00:20:00",
	}

	script, jobDesc := buildBatchScriptAndJobDesc(
		targetApp,
		finalSlurmArgs,
		"student1",
		"project1",
		"/mnt/storage/projects/project1",
		"test-inference-token",
	)

	if !strings.Contains(script, "apptainer exec --nv --bind /mnt/storage:/mnt/storage") {
		t.Errorf("expected generated script to contain 'apptainer exec --nv --bind /mnt/storage:/mnt/storage', got:\n%s", script)
	}
	if jobDesc == nil {
		t.Fatal("expected non-nil jobDesc")
	}
	if jobDesc.TresPerNode == nil || *jobDesc.TresPerNode != "gres/gpu:1" {
		t.Errorf("expected TresPerNode='gres/gpu:1', got %v", jobDesc.TresPerNode)
	}
	if jobDesc.MemoryPerNode == nil || jobDesc.MemoryPerNode.Number == nil || *jobDesc.MemoryPerNode.Number != 10240 {
		t.Errorf("expected MemoryPerNode.Number=10240, got %+v", jobDesc.MemoryPerNode)
	}
	if jobDesc.TimeLimit == nil || jobDesc.TimeLimit.Number == nil || *jobDesc.TimeLimit.Number != 20 {
		t.Errorf("expected TimeLimit.Number=20, got %+v", jobDesc.TimeLimit)
	}
}

func TestWP14C_SubmitSlurmScript_HappyPath(t *testing.T) {
	projectsDir := t.TempDir()
	t.Setenv("PROJECTS_DIR", projectsDir)

	project := "project1"
	scriptDir := filepath.Join(projectsDir, project, "my_labs")
	if err := os.MkdirAll(scriptDir, 0755); err != nil {
		t.Fatalf("failed to create script dir: %v", err)
	}
	scriptPath := filepath.Join(scriptDir, "submit_qlora_gpu.slurm")
	scriptContent := `#!/bin/bash
#SBATCH --partition=batch-gpu
#SBATCH --gres=gpu:1
#SBATCH --mem=10G
#SBATCH --time=00:20:00
echo "running qlora"
`
	if err := os.WriteFile(scriptPath, []byte(scriptContent), 0644); err != nil {
		t.Fatalf("failed to write slurm script: %v", err)
	}

	var capturedBody map[string]interface{}
	var mu sync.Mutex
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		switch {
		case r.Method == http.MethodPost && r.URL.Path == "/slurm/v0.0.42/job/submit":
			var body map[string]interface{}
			if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
				http.Error(w, err.Error(), http.StatusBadRequest)
				return
			}
			mu.Lock()
			capturedBody = body
			mu.Unlock()
			_, _ = w.Write([]byte(`{"job_id": 101}`))
		case r.Method == http.MethodGet && r.URL.Path == "/slurm/v0.0.42/job/101":
			_, _ = w.Write([]byte(`{"jobs": [{"job_id": 101}]}`))
		default:
			http.NotFound(w, r)
		}
	}))
	defer srv.Close()

	origSlurmURL := slurmRestURL
	origIdentityMgr := identityManager
	slurmRestURL = srv.URL
	identityManager = nil
	defer func() {
		slurmRestURL = origSlurmURL
		identityManager = origIdentityMgr
	}()

	e := echo.New()
	payload := `{"script_path": "my_labs/submit_qlora_gpu.slurm"}`
	req := httptest.NewRequest(http.MethodPost, "/jobs/submit", strings.NewReader(payload))
	req.Header.Set("Content-Type", "application/json")
	rec := httptest.NewRecorder()
	c := e.NewContext(req, rec)
	c.Set("user", &jwt.Token{
		Raw: "mock-slurm-jwt",
		Claims: jwt.MapClaims{
			"sun": "student1",
			"prj": project,
		},
	})

	if err := submitJob(c); err != nil {
		t.Fatalf("submitJob returned error: %v", err)
	}
	if rec.Code != http.StatusOK {
		t.Fatalf("expected HTTP 200, got %d: %s", rec.Code, rec.Body.String())
	}

	var resp map[string]interface{}
	if err := json.Unmarshal(rec.Body.Bytes(), &resp); err != nil {
		t.Fatalf("failed to parse response JSON: %v", err)
	}
	if resp["job_id"] != float64(101) && fmt.Sprint(resp["job_id"]) != "101" {
		t.Errorf("expected job_id=101, got %v", resp["job_id"])
	}

	mu.Lock()
	jobRaw, _ := capturedBody["job"].(map[string]interface{})
	mu.Unlock()
	if jobRaw == nil {
		t.Fatalf("expected captured slurmrestd payload to contain 'job', got %+v", capturedBody)
	}
	if jobRaw["partition"] != "batch-gpu" {
		t.Errorf("expected Partition='batch-gpu', got %v", jobRaw["partition"])
	}
	if jobRaw["tres_per_node"] != "gres/gpu:1" {
		t.Errorf("expected TresPerNode='gres/gpu:1', got %v", jobRaw["tres_per_node"])
	}

	resolvedDir, err := filepath.EvalSymlinks(scriptDir)
	if err != nil {
		resolvedDir = scriptDir
	}
	if jobRaw["current_working_directory"] != resolvedDir {
		t.Errorf("expected CurrentWorkingDirectory=%q, got %v", resolvedDir, jobRaw["current_working_directory"])
	}
}

func TestWP14C_SubmitSlurmScript_Rejections(t *testing.T) {
	projectsDir := t.TempDir()
	t.Setenv("PROJECTS_DIR", projectsDir)

	project := "project1"
	labsDir := filepath.Join(projectsDir, project, "my_labs")
	if err := os.MkdirAll(labsDir, 0755); err != nil {
		t.Fatalf("failed to create labs dir: %v", err)
	}

	// Create a valid .sh file (bad extension) and an outside file for symlink escape.
	if err := os.WriteFile(filepath.Join(labsDir, "run.sh"), []byte("#!/bin/bash\necho hi\n"), 0644); err != nil {
		t.Fatalf("failed to write run.sh: %v", err)
	}
	outsideFile := filepath.Join(t.TempDir(), "secret.slurm")
	if err := os.WriteFile(outsideFile, []byte("#!/bin/bash\necho secret\n"), 0644); err != nil {
		t.Fatalf("failed to write outside file: %v", err)
	}
	symlinkPath := filepath.Join(labsDir, "escape.slurm")
	if err := os.Symlink(outsideFile, symlinkPath); err != nil {
		t.Fatalf("failed to create symlink: %v", err)
	}

	var slurmCalls atomic.Int32
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		slurmCalls.Add(1)
		w.WriteHeader(http.StatusOK)
	}))
	defer srv.Close()

	origSlurmURL := slurmRestURL
	origIdentityMgr := identityManager
	slurmRestURL = srv.URL
	identityManager = nil
	defer func() {
		slurmRestURL = origSlurmURL
		identityManager = origIdentityMgr
	}()

	tests := []struct {
		name         string
		body         string
		expectedCode int
	}{
		{
			name:         "path traversal",
			body:         `{"script_path": "../../etc/passwd"}`,
			expectedCode: http.StatusForbidden,
		},
		{
			name:         "symlink escaping workspace",
			body:         `{"script_path": "my_labs/escape.slurm"}`,
			expectedCode: http.StatusForbidden,
		},
		{
			name:         "bad extension",
			body:         `{"script_path": "my_labs/run.sh"}`,
			expectedCode: http.StatusBadRequest,
		},
		{
			name:         "missing app_id and script_path",
			body:         `{}`,
			expectedCode: http.StatusBadRequest,
		},
		{
			name:         "both app_id and script_path",
			body:         `{"app_id": "jupyter", "script_path": "my_labs/submit.slurm"}`,
			expectedCode: http.StatusBadRequest,
		},
	}

	e := echo.New()
	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			req := httptest.NewRequest(http.MethodPost, "/jobs/submit", strings.NewReader(tc.body))
			req.Header.Set("Content-Type", "application/json")
			rec := httptest.NewRecorder()
			c := e.NewContext(req, rec)
			c.Set("user", &jwt.Token{
				Raw: "mock-slurm-jwt",
				Claims: jwt.MapClaims{
					"sun": "student1",
					"prj": project,
				},
			})

			_ = submitJob(c)
			if rec.Code != tc.expectedCode {
				t.Errorf("%s: expected HTTP %d, got %d (%s)", tc.name, tc.expectedCode, rec.Code, rec.Body.String())
			}
		})
	}

	if calls := slurmCalls.Load(); calls != 0 {
		t.Errorf("expected 0 slurmrestd calls on rejected requests, got %d", calls)
	}
}

func TestWP14C_AllocatePort_Validation(t *testing.T) {
	tmpDir := t.TempDir()
	pm := NewPortManager(filepath.Join(tmpDir, "leases.db"), 30000, 30100, filepath.Join(tmpDir, "traefik"))
	origPM := portManager
	portManager = pm
	defer func() { portManager = origPM }()

	tests := []struct {
		name string
		body string
	}{
		{
			name: "non-numeric job_id",
			body: `{"job_id":"abc","username":"student1","node_hostname":"gpu02","node_ip":"10.42.1.5"}`,
		},
		{
			name: "zero job_id",
			body: `{"job_id":"0","username":"student1","node_hostname":"gpu02","node_ip":"10.42.1.5"}`,
		},
		{
			name: "invalid username",
			body: `{"job_id":"42","username":"../bad user","node_hostname":"gpu02","node_ip":"10.42.1.5"}`,
		},
		{
			name: "invalid node_ip",
			body: `{"job_id":"42","username":"student1","node_hostname":"gpu02","node_ip":"not-an-ip"}`,
		},
	}

	e := echo.New()
	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			req := httptest.NewRequest(http.MethodPost, "/api/internal/allocate-port", strings.NewReader(tc.body))
			req.Header.Set("Content-Type", "application/json")
			rec := httptest.NewRecorder()
			c := e.NewContext(req, rec)

			_ = handleAllocatePort(c)
			if rec.Code != http.StatusBadRequest {
				t.Errorf("%s: expected HTTP 400, got %d (%s)", tc.name, rec.Code, rec.Body.String())
			}
		})
	}
}

func TestWP14C_InferenceTokenInjectionAndVllmProxyAuth(t *testing.T) {
	keyFile := filepath.Join(t.TempDir(), "jwt_hs256.key")
	if err := os.WriteFile(keyFile, []byte("super-secret-wp14c-test-key-32bytes!"), 0600); err != nil {
		t.Fatalf("failed to write temp key file: %v", err)
	}

	origKeyPath := jwtKeyPath
	jwtKeyPath = keyFile
	defer func() { jwtKeyPath = origKeyPath }()

	fakeClient := fake.NewSimpleClientset()
	sm := &SessionManager{
		client:     fakeClient,
		namespace:  "workload",
		traefikDir: "",
	}
	manifest := &AppManifest{
		ID:        "jupyterlab",
		Type:      "interactive",
		Image:     "interactive-jupyter:latest",
		SlurmArgs: map[string]string{"cpus-per-task": "2", "mem": "4G"},
	}

	sessionID := "1700000000042"
	if _, err := sm.CreateSession(context.Background(), manifest, nil, "student1", "project1", sessionID, "student"); err != nil {
		t.Fatalf("CreateSession failed: %v", err)
	}

	pod, err := fakeClient.CoreV1().Pods("workload").Get(context.Background(), "session-"+sessionID, metav1.GetOptions{})
	if err != nil {
		t.Fatalf("failed to get created pod: %v", err)
	}

	var inferenceToken string
	for _, env := range pod.Spec.Containers[0].Env {
		if env.Name == "SANDBOX_INFERENCE_TOKEN" {
			inferenceToken = env.Value
			break
		}
	}
	if inferenceToken == "" {
		t.Fatal("expected SANDBOX_INFERENCE_TOKEN to be injected into pod Env")
	}

	verifiedUser, err := verifyInferenceToken(inferenceToken)
	if err != nil {
		t.Fatalf("verifyInferenceToken failed: %v", err)
	}
	if verifiedUser != "student1" {
		t.Errorf("expected verified subject 'student1', got %q", verifiedUser)
	}

	e := echo.New()
	proxyGroup := e.Group("/:user/:app", UnifiedJWTMiddleware(nil), TenantIsolationMiddleware())
	proxyGroup.Any("/*", func(c echo.Context) error {
		return c.String(http.StatusOK, "proxied")
	})

	req1 := httptest.NewRequest(http.MethodGet, "/student1/vllm/42/v1/models", nil)
	req1.Header.Set("Authorization", "Bearer "+inferenceToken)
	rec1 := httptest.NewRecorder()
	e.ServeHTTP(rec1, req1)
	if rec1.Code != http.StatusOK {
		t.Errorf("expected HTTP 200 for /student1/vllm/42/v1/models, got %d (%s)", rec1.Code, rec1.Body.String())
	}

	req2 := httptest.NewRequest(http.MethodGet, "/student2/vllm/42/v1/models", nil)
	req2.Header.Set("Authorization", "Bearer "+inferenceToken)
	rec2 := httptest.NewRecorder()
	e.ServeHTTP(rec2, req2)
	if rec2.Code != http.StatusForbidden {
		t.Errorf("expected HTTP 403 for cross-tenant /student2/vllm/42/v1/models, got %d (%s)", rec2.Code, rec2.Body.String())
	}
}

func TestWP14C_PortManager_VllmMigrationAndConcurrency(t *testing.T) {
	tmpDir := t.TempDir()
	dbPath := filepath.Join(tmpDir, "leases.db")
	traefikDir := filepath.Join(tmpDir, "traefik")

	// Pre-create SQLite DB with pre-WP14-C schema (no app_type column) + existing jupyter lease.
	db, err := sql.Open("sqlite3", dbPath)
	if err != nil {
		t.Fatalf("failed to open pre-migration db: %v", err)
	}
	_, err = db.Exec(`
		CREATE TABLE port_leases (
			port INTEGER PRIMARY KEY,
			job_id INTEGER,
			username TEXT,
			node_hostname TEXT,
			node_ip TEXT,
			leased_at TIMESTAMP,
			released_at TIMESTAMP,
			status TEXT DEFAULT 'active'
		);
		CREATE TABLE port_queue (
			id INTEGER PRIMARY KEY AUTOINCREMENT,
			last_allocated_port INTEGER DEFAULT 29999
		);
		INSERT INTO port_queue (last_allocated_port) VALUES (30000);
		INSERT INTO port_leases (port, job_id, username, node_hostname, node_ip, leased_at, status)
		VALUES (30000, 10, 'student1', 'node1', '10.42.1.2', '2026-12-01T00:00:00Z', 'active');
	`)
	if err != nil {
		t.Fatalf("failed to seed pre-migration db: %v", err)
	}
	_ = db.Close()

	pm := NewPortManager(dbPath, 30000, 30100, traefikDir)

	var wg sync.WaitGroup
	var vllmPort int
	var vllmErr error
	var mu sync.Mutex

	wg.Add(1)
	go func() {
		defer wg.Done()
		p, err := pm.AllocatePortForApp(42, "student1", "slurm-worker-slurmd-gpu-0", "10.42.1.5", "vllm")
		mu.Lock()
		vllmPort = p
		vllmErr = err
		mu.Unlock()
	}()

	for i := 0; i < 5; i++ {
		jobID := 100 + i
		wg.Add(1)
		go func(id int) {
			defer wg.Done()
			if _, err := pm.AllocatePortForApp(id, "student1", "node1", "10.42.1.3", "jupyter"); err != nil {
				t.Errorf("concurrent AllocatePortForApp(%d) failed: %v", id, err)
			}
		}(jobID)
	}
	wg.Wait()

	if vllmErr != nil {
		t.Fatalf("AllocatePortForApp(42, vllm) failed: %v", vllmErr)
	}
	if vllmPort == 0 {
		t.Fatal("expected non-zero vllm port")
	}

	rawYAML, err := os.ReadFile(filepath.Join(traefikDir, "dynamic-routes.yml"))
	if err != nil {
		t.Fatalf("failed to read dynamic-routes.yml: %v", err)
	}

	var cfg TraefikConfig
	if err := yaml.Unmarshal(rawYAML, &cfg); err != nil {
		t.Fatalf("failed to unmarshal dynamic-routes.yml: %v", err)
	}

	// Verify vllm router, middleware, and service.
	vllmRouter, ok := cfg.HTTP.Routers["vllm-job-42"]
	if !ok {
		t.Fatalf("expected router vllm-job-42 in dynamic-routes.yml, got:\n%s", string(rawYAML))
	}
	if vllmRouter["rule"] != "PathPrefix(`/student1/vllm/42`)" {
		t.Errorf("expected vllm-job-42 rule PathPrefix(`/student1/vllm/42`), got %v", vllmRouter["rule"])
	}

	var parsedMap map[string]interface{}
	if err := yaml.NewDecoder(bytes.NewReader(rawYAML)).Decode(&parsedMap); err != nil {
		t.Fatalf("failed to decode generic YAML: %v", err)
	}

	entryPoints, _ := vllmRouter["entryPoints"].([]interface{})
	if len(entryPoints) != 1 || entryPoints[0] != "web" {
		t.Errorf("expected vllm-job-42 entryPoints=['web'], got %v", vllmRouter["entryPoints"])
	}
	middlewares, _ := vllmRouter["middlewares"].([]interface{})
	if len(middlewares) != 1 || middlewares[0] != "vllm-strip-42" {
		t.Errorf("expected vllm-job-42 middlewares=['vllm-strip-42'], got %v", vllmRouter["middlewares"])
	}

	svcName, _ := vllmRouter["service"].(string)
	svc, ok := cfg.HTTP.Services[svcName]
	if !ok {
		t.Fatalf("expected service %q in dynamic-routes.yml", svcName)
	}
	lb, _ := svc["loadBalancer"].(map[string]interface{})
	servers, _ := lb["servers"].([]interface{})
	expectedURL := fmt.Sprintf("http://10.42.1.5:%d", vllmPort)
	if len(servers) != 1 {
		t.Fatalf("expected 1 server in %s, got %v", svcName, servers)
	}
	srvMap, _ := servers[0].(map[string]interface{})
	if srvMap["url"] != expectedURL {
		t.Errorf("expected service URL %q, got %v", expectedURL, srvMap["url"])
	}

	// Verify vllm-strip-42 middleware.
	httpSection, _ := parsedMap["http"].(map[string]interface{})
	mwSection, _ := httpSection["middlewares"].(map[string]interface{})
	stripMW, ok := mwSection["vllm-strip-42"].(map[string]interface{})
	if !ok {
		t.Fatalf("expected middleware vllm-strip-42 in dynamic-routes.yml, got:\n%s", string(rawYAML))
	}
	stripPrefix, _ := stripMW["stripPrefix"].(map[string]interface{})
	prefixes, _ := stripPrefix["prefixes"].([]interface{})
	if len(prefixes) != 1 || prefixes[0] != "/student1/vllm/42" {
		t.Errorf("expected vllm-strip-42 stripPrefix.prefixes=['/student1/vllm/42'], got %v", stripPrefix["prefixes"])
	}

	// Verify existing pre-migration jupyter router is untouched.
	jupRouter, ok := cfg.HTTP.Routers["jupyter-job-10"]
	if !ok {
		t.Fatalf("expected existing jupyter-job-10 router to remain in dynamic-routes.yml")
	}
	if jupRouter["rule"] != "PathPrefix(`/student1/jupyter/10`)" {
		t.Errorf("expected jupyter-job-10 rule PathPrefix(`/student1/jupyter/10`), got %v", jupRouter["rule"])
	}
}
