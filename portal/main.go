package main

import (
	"context"
	"fmt"
	"html/template"
	"net/url"
	"os"
	"strconv"
	"strings"
	"time"

	"github.com/labstack/echo/v4"
	"github.com/labstack/echo/v4/middleware"
	echoSwagger "github.com/swaggo/echo-swagger"

	_ "portal/docs"
)

// @title AI Sandbox Portal API
// @version 1.0
// @description AI Sandbox student workloads and cluster telemetry API.
// @securityDefinitions.apikey BearerAuth
// @in header
// @name Authorization

var (
	// slurmRestURL is the URL of the Slurm REST API.
	slurmRestURL string
	// jwtKeyPath is the file path to the JWT shared secret key.
	jwtKeyPath string
	// tokenLifespan is the duration in seconds for which a JWT is valid.
	tokenLifespan int
	// portManager manages the allocation and release of ports for interactive jobs.
	portManager *PortManager
	// sessionManager manages interactive OCI sessions.
	sessionManager *SessionManager
	// telemetryScraper manages telemetry cache and background probes.
	telemetryScraper *TelemetryScraper
	// identityManager manages dynamic identity, project allocation and extrausers sync.
	identityManager *IdentityManager
	// litellmClient provisions and caches per-user LiteLLM virtual API keys.
	litellmClient *LiteLLMClient
)

func main() {
	slurmRestURL = getEnv("SLURMRESTD_URL", "http://slurmrestd:6820")
	jwtKeyPath = getEnv("JWT_KEY_PATH", "/etc/slurm/jwt_hs256.key")
	tokenLifespan, _ = strconv.Atoi(getEnv("TOKEN_LIFESPAN", "1800"))

	dbPath := getEnv("PORT_DB_PATH", "/var/lib/portal/leases.db")
	traefikDir := getEnv("TRAEFIK_CONFIG_DIR", "/etc/traefik/dynamic")

	portManager = NewPortManager(dbPath, 30000, 31000, traefikDir)

	sm, err := NewSessionManager("workload", traefikDir)
	if err == nil {
		sessionManager = sm
	} else {
		fmt.Printf("Warning: Failed to initialize session manager: %v\n", err)
	}

	telemetryTTL, _ := strconv.Atoi(getEnv("TELEMETRY_CACHE_TTL_SEC", "30"))
	telemetryToken := getEnv("TELEMETRY_TOKEN", "")
	telemetryScraper = NewTelemetryScraper(time.Duration(telemetryTTL)*time.Second, telemetryToken)

	litellmURL := getEnv("LITELLM_URL", "")
	litellmMasterKey := getEnv("LITELLM_MASTER_KEY", "")
	litellmClient = NewLiteLLMClient(litellmURL, litellmMasterKey, 2*time.Second)

	// Initialize IdentityManager backed by Postgres 16 (or local fallback)
	dbDriver := getEnv("IDENTITY_DB_DRIVER", "")
	dbURL := getEnv("DATABASE_URL", "")
	extrausersDir := getEnv("EXTRAUSERS_DIR", "/mnt/storage/common/etc")
	projectsDir := getEnv("PROJECTS_DIR", "/mnt/storage/projects")

	if dbURL != "" {
		if strings.HasPrefix(dbURL, "postgres://") || strings.HasPrefix(dbURL, "postgresql://") {
			dbDriver = "postgres"
		}
	} else {
		dbDriver = "sqlite3"
		dbURL = "/var/lib/portal/identity.db"
	}

	// Retry connecting to DB on boot (e.g. CNI netpol sync latency)
	var im *IdentityManager
	for attempts := 1; attempts <= 10; attempts++ {
		im, err = NewIdentityManager(dbDriver, dbURL, extrausersDir, projectsDir, slurmRestURL)
		if err == nil {
			break
		}
		fmt.Printf("Attempt %d: failed to initialize IdentityManager: %v (retrying in 2s)\n", attempts, err)
		time.Sleep(2 * time.Second)
	}

	if err != nil {
		fmt.Printf("Warning: failed to initialize IdentityManager after retries: %v\n", err)
	} else {
		identityManager = im
		if im.db != nil {
			if dbErr := litellmClient.SetDB(im.db); dbErr != nil {
				fmt.Printf("Warning: failed to initialize portal_litellm_keys table: %v\n", dbErr)
			}
		}
		// Initial compile to ensure extrausers exists
		_ = identityManager.CompileExtrausers()
		// Start background reconciler ticker (every 60s)
		go func() {
			ticker := time.NewTicker(60 * time.Second)
			for range ticker.C {
				ctx, cancel := context.WithTimeout(context.Background(), 15*time.Second)
				_ = identityManager.ReconcileSlurm(ctx)
				cancel()
			}
		}()
	}

	// Initialize Unified JWT Verifier (RS256 JWKS/PEM + HS256 Dev fallback)
	jwksURL := getEnv("JWT_JWKS_URL", "")
	jwksTTLSec, _ := strconv.Atoi(getEnv("JWT_JWKS_CACHE_TTL_SEC", "3600"))
	pubKeyPEM := getEnv("JWT_PUBLIC_KEY", "")
	if pubKeyPath := getEnv("JWT_PUBLIC_KEY_PATH", ""); pubKeyPath != "" {
		if b, err := os.ReadFile(pubKeyPath); err == nil {
			pubKeyPEM = string(b)
		}
	}
	devSecret := []byte(getEnv("JWT_SECRET", ""))
	if len(devSecret) == 0 {
		devSecret = getUniversitySecret()
	}

	authCfg := UnifiedAuthConfig{
		JWKSURL:      jwksURL,
		JWKSCacheTTL: time.Duration(jwksTTLSec) * time.Second,
		PublicKeyPEM: pubKeyPEM,
		DevSecret:    devSecret,
		AllowedAud:   []string{"cpe-ai-sandbox", "cpe-sandbox"},
	}
	jwtVerifier := NewUnifiedJWTVerifier(authCfg)
	globalAppServer = &AppServer{jwtVerifier: jwtVerifier}

	portalMetrics := NewPortalMetrics(telemetryScraper)

	e := echo.New()
	e.Use(AuditMiddleware(nil))
	e.Use(middleware.Recover())
	e.Use(portalMetrics.Middleware())

	tmplGlob := "templates/*.html"
	if _, err := os.Stat("/mnt/storage/common/templates/index.html"); err == nil {
		tmplGlob = "/mnt/storage/common/templates/*.html"
	}
	e.Renderer = &TemplateRenderer{
		templates: template.Must(template.New("").Funcs(template.FuncMap{
			"upper": strings.ToUpper,
		}).ParseGlob(tmplGlob)),
	}

	e.GET("/healthz", handleHealthz)
	e.GET("/metrics", portalMetrics.Handler())
	e.GET("/api/v1/telemetry", telemetryScraper.HandleTelemetry)
	e.GET("/api/v1/telemetry/incidents", telemetryScraper.HandleTelemetryIncidents)
	e.GET("/swagger/*", echoSwagger.WrapHandler)

	e.POST("/api/internal/allocate-port", handleAllocatePort)
	e.POST("/api/internal/release-port", handleReleasePort)
	e.POST("/api/internal/webhook/slurm", telemetryScraper.HandleSlurmWebhook)
	e.GET("/api/auth/vllm", handleVLLMAuth)
	e.POST("/api/auth/vllm", handleVLLMAuth)

	e.GET("/login", loginPage)
	e.POST("/login", loginAction)
	e.GET("/logout", logoutAction)

	e.GET("/api/auth/sso", handleSSO)
	e.POST("/api/auth/sso", handleSSO)
	e.GET("/api/auth/verify", handleAuthVerify)

	ui := e.Group("")
	ui.Use(UnifiedJWTMiddleware(jwtVerifier))

	ui.GET("/", indexPage)
	ui.GET("/api/labs", handleListLabs)
	ui.GET("/launch", handleLaunchLab)
	ui.POST("/api/labs/clone", handleCloneLab)
	ui.GET("/api/projects", handleListProjectsUI)
	ui.POST("/api/projects", handleCreateProjectUI)
	ui.POST("/api/projects/:id/members", handleInviteMemberUI)
	ui.POST("/api/projects/switch", handleSwitchProjectUI)
	ui.GET("/api/tokens/inference", handleGetInferenceToken)
	ui.POST("/api/tokens/inference", handleGetInferenceToken)
	ui.GET("/api/tokens/litellm", handleGetLiteLLMKey)
	ui.POST("/api/tokens/litellm", handleCreateLiteLLMKey)
	ui.POST("/jobs/submit", submitJob)
	ui.GET("/jobs/:job_id", jobStatus)
	ui.GET("/jobs/:job_id/log", jobLog)
	ui.DELETE("/jobs/:job_id", cancelJob)

	ui.GET("/api/jobs", apiUserJobs)
	ui.GET("/api/cluster/status", apiClusterStatus)

	adminGroup := e.Group("/api/admin")
	adminGroup.Use(UnifiedJWTMiddleware(jwtVerifier))
	adminGroup.Use(RequireRole("admin"))
	adminGroup.GET("/status", handleAdminStatus)

	// Proxy interactive session requests to the internal Traefik proxy on port 80 with tenant isolation
	url1, err := url.Parse("http://localhost:80")
	if err != nil {
		e.Logger.Fatal(err)
	}
	proxyTarget := middleware.ProxyTarget{
		URL: url1,
	}
	proxyGroup := e.Group("/:user/:app")
	proxyGroup.Use(UnifiedJWTMiddleware(jwtVerifier))
	proxyGroup.Use(TenantIsolationMiddleware())
	proxyGroup.Use(middleware.Proxy(middleware.NewRoundRobinBalancer([]*middleware.ProxyTarget{&proxyTarget})))

	e.Logger.Fatal(e.Start(":8080"))
}
