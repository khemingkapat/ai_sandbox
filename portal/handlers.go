package main

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/url"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"time"

	api "github.com/SlinkyProject/slurm-client/api/v0042"
	"github.com/SlinkyProject/slurm-client/pkg/client"
	"github.com/SlinkyProject/slurm-client/pkg/types"
	"github.com/golang-jwt/jwt/v5"
	"github.com/labstack/echo/v4"
	"k8s.io/utils/ptr"
)

// loginPage renders the login view with the current access matrix.
func loginPage(c echo.Context) error {
	// If query param 'token' is present, process single-path JWT login directly
	if tokenStr := c.QueryParam("token"); tokenStr != "" {
		return loginAction(c)
	}

	accessMatrix := fetchAccessMatrix()
	matrixJSON, _ := json.Marshal(accessMatrix)

	// Generate demo JWTs for user1..user4 so demo buttons use the exact same JWT verification pipeline
	demoTokens := make(map[string]string)
	for _, u := range []string{"user1", "user2", "user3", "user4"} {
		tok, err := makeUniversityDemoToken(u)
		if err == nil {
			demoTokens[u] = tok
		}
	}

	return c.Render(http.StatusOK, "login.html", map[string]interface{}{
		"accessJSON": string(matrixJSON),
		"demoTokens": demoTokens,
	})
}

// makeUniversityDemoToken signs a test token using the configured university secret or slurm key
func makeUniversityDemoToken(studentID string) (string, error) {
	secret := getUniversitySecret()
	claims := jwt.MapClaims{
		"sub":        studentID,
		"student_id": studentID,
		"iss":        "university-sso",
		"iat":        time.Now().Unix(),
		"exp":        time.Now().Add(24 * time.Hour).Unix(),
	}
	tok := jwt.NewWithClaims(jwt.SigningMethodHS256, claims)
	return tok.SignedString(secret)
}

func getUniversitySecret() []byte {
	secretStr := os.Getenv("UNIVERSITY_JWT_SECRET")
	if secretStr != "" {
		return []byte(secretStr)
	}
	key, err := readSlurmKey()
	if err == nil && len(key) > 0 {
		return key
	}
	return []byte("default-sandbox-secret-key-32b")
}

// loginAction handles the login form submission and sets the session cookie.
func loginAction(c echo.Context) error {
	jwtToken := c.FormValue("jwt_token")
	if jwtToken == "" {
		jwtToken = c.QueryParam("token")
	}

	if jwtToken == "" {
		// If neither is passed, reject with 401 Unauthorized
		return c.String(http.StatusUnauthorized, "Missing jwt_token. External signed JWT required.")
	}

	// Verify JWT
	token, err := jwt.Parse(jwtToken, func(t *jwt.Token) (interface{}, error) {
		if _, ok := t.Method.(*jwt.SigningMethodHMAC); !ok {
			return nil, fmt.Errorf("unexpected signing method: %v", t.Header["alg"])
		}
		if identityHTTPHandlerSecret != nil {
			return identityHTTPHandlerSecret, nil
		}
		return getUniversitySecret(), nil
	})

	if err != nil || !token.Valid {
		return c.String(http.StatusUnauthorized, "Invalid JWT signature or expired token")
	}

	claims, ok := token.Claims.(jwt.MapClaims)
	if !ok {
		return c.String(http.StatusUnauthorized, "Invalid JWT claims")
	}

	studentID := ""
	if s, ok := claims["student_id"].(string); ok && s != "" {
		studentID = s
	} else if sub, ok := claims["sub"].(string); ok && sub != "" {
		studentID = sub
	}

	if err := ValidateStudentID(studentID); err != nil {
		return c.String(http.StatusBadRequest, fmt.Sprintf("Invalid student ID: %v", err))
	}

	var activeProject string
	if identityManager != nil {
		_, defProj, err := identityManager.EnsureStudentProvisioned(studentID)
		if err != nil {
			return c.String(http.StatusInternalServerError, fmt.Sprintf("Provisioning error: %v", err))
		}
		activeProject = defProj
		_ = identityManager.CompileExtrausers()
	} else {
		activeProject = "project1"
	}

	// Issue Slurm Session Token with 'sun' and 'prj'
	sessToken, err := makeSlurmToken(studentID, activeProject)
	if err != nil {
		return c.String(http.StatusInternalServerError, "Key error")
	}

	c.SetCookie(&http.Cookie{
		Name:     "session",
		Value:    sessToken,
		HttpOnly: true,
		Path:     "/",
		MaxAge:   tokenLifespan,
	})
	c.SetCookie(&http.Cookie{
		Name:     "sandbox_token",
		Value:    jwtToken,
		HttpOnly: true,
		SameSite: http.SameSiteLaxMode,
		Path:     "/",
		MaxAge:   tokenLifespan,
	})
	return c.Redirect(http.StatusSeeOther, "/")
}

// logoutAction clears session and sandbox_token cookies and redirects to the login page.
func logoutAction(c echo.Context) error {
	c.SetCookie(&http.Cookie{Name: "session", MaxAge: -1, Path: "/"})
	c.SetCookie(&http.Cookie{Name: "sandbox_token", MaxAge: -1, Path: "/"})
	return c.Redirect(http.StatusSeeOther, "/login")
}

// SanitizeRedirect ensures redirect targets are strictly relative paths starting with /
// and prevents open-redirect vulnerabilities (//evil.com, https://..., backslashes, schemes).
func SanitizeRedirect(redirect string) string {
	if redirect == "" {
		return "/"
	}
	if unescaped, err := url.QueryUnescape(redirect); err == nil {
		redirect = unescaped
	}
	redirect = strings.TrimSpace(redirect)
	if !strings.HasPrefix(redirect, "/") {
		return "/"
	}
	if strings.HasPrefix(redirect, "//") {
		return "/"
	}
	if strings.Contains(redirect, "\\") {
		return "/"
	}
	if strings.Contains(redirect, ":") {
		return "/"
	}
	return redirect
}

func (app *AppServer) handleSSO(c echo.Context) error {
	tokenStr := c.QueryParam("token")
	if tokenStr == "" {
		tokenStr = c.FormValue("token")
		if tokenStr == "" {
			tokenStr = c.FormValue("jwt_token")
		}
	}
	if tokenStr == "" && strings.HasPrefix(c.Request().Header.Get("Authorization"), "Bearer ") {
		tokenStr = strings.TrimPrefix(c.Request().Header.Get("Authorization"), "Bearer ")
	}
	if tokenStr == "" && c.Request().Body != nil {
		var body struct {
			Token string `json:"token"`
		}
		_ = json.NewDecoder(c.Request().Body).Decode(&body)
		if body.Token != "" {
			tokenStr = body.Token
		}
	}

	if tokenStr == "" {
		return c.String(http.StatusUnauthorized, "Missing token")
	}

	if app.jwtVerifier == nil {
		return c.String(http.StatusInternalServerError, "JWT verifier not initialized")
	}

	userCtx, err := app.jwtVerifier.VerifyUnifiedToken(tokenStr)
	if err != nil {
		return c.String(http.StatusUnauthorized, fmt.Sprintf("Invalid token: %v", err))
	}

	var activeProject string
	if identityManager != nil {
		_, defProj, pErr := identityManager.EnsureStudentProvisioned(userCtx.StudentID)
		if pErr != nil {
			return c.String(http.StatusInternalServerError, fmt.Sprintf("Provisioning error: %v", pErr))
		}
		activeProject = defProj
		_ = identityManager.CompileExtrausers()
	} else {
		activeProject = "project1"
	}

	cookieDomain := os.Getenv("COOKIE_DOMAIN")
	cookieSecure := os.Getenv("COOKIE_SECURE") == "true"

	c.SetCookie(&http.Cookie{
		Name:     "sandbox_token",
		Value:    tokenStr,
		HttpOnly: true,
		SameSite: http.SameSiteLaxMode,
		Path:     "/",
		Domain:   cookieDomain,
		Secure:   cookieSecure,
		MaxAge:   tokenLifespan,
	})

	sessToken, err := makeSlurmToken(userCtx.StudentID, activeProject)
	if err == nil {
		c.SetCookie(&http.Cookie{
			Name:     "session",
			Value:    sessToken,
			HttpOnly: true,
			SameSite: http.SameSiteLaxMode,
			Path:     "/",
			Domain:   cookieDomain,
			Secure:   cookieSecure,
			MaxAge:   tokenLifespan,
		})
	}

	redirectPath := SanitizeRedirect(c.QueryParam("redirect"))
	return c.Redirect(http.StatusFound, redirectPath)
}

func (app *AppServer) handleAuthVerify(c echo.Context) error {
	tokenStr := ""
	if ck, err := c.Cookie("sandbox_token"); err == nil && ck.Value != "" {
		tokenStr = ck.Value
	}
	if tokenStr == "" {
		authHdr := c.Request().Header.Get("Authorization")
		if strings.HasPrefix(authHdr, "Bearer ") {
			tokenStr = strings.TrimPrefix(authHdr, "Bearer ")
		}
	}
	if tokenStr == "" {
		if ck, err := c.Cookie("session"); err == nil && ck.Value != "" {
			tokenStr = ck.Value
		}
	}

	if tokenStr == "" {
		return app.handleUnauthenticatedVerify(c)
	}

	if app.jwtVerifier == nil {
		return c.String(http.StatusInternalServerError, "JWT verifier uninitialized")
	}

	userCtx, err := app.jwtVerifier.VerifyUnifiedToken(tokenStr)
	if err != nil {
		// Fallback check for Slurm session token
		if slurmKey, kErr := readSlurmKey(); kErr == nil && len(slurmKey) > 0 {
			stk, pErr := jwt.Parse(tokenStr, func(t *jwt.Token) (interface{}, error) {
				return slurmKey, nil
			})
			if pErr == nil && stk.Valid {
				if clm, ok := stk.Claims.(jwt.MapClaims); ok {
					sun, _ := clm["sun"].(string)
					if sun != "" {
						userCtx = &UnifiedUserContext{
							StudentID: sun,
							TenantID:  sun,
							Role:      "student",
						}
					}
				}
			}
		}
	}

	if userCtx == nil {
		return app.handleUnauthenticatedVerify(c)
	}

	c.Response().Header().Set("X-User-Id", userCtx.StudentID)
	c.Response().Header().Set("X-User-Role", userCtx.Role)
	return c.NoContent(http.StatusOK)
}

func (app *AppServer) handleUnauthenticatedVerify(c echo.Context) error {
	accept := c.Request().Header.Get("Accept")
	if strings.Contains(accept, "text/html") {
		loginURL := os.Getenv("SSO_LOGIN_URL")
		if loginURL == "" {
			loginURL = "/login"
		}
		return c.Redirect(http.StatusFound, loginURL)
	}
	return c.String(http.StatusUnauthorized, "Unauthorized")
}

func handleSSO(c echo.Context) error {
	if globalAppServer != nil {
		return globalAppServer.handleSSO(c)
	}
	return c.String(http.StatusInternalServerError, "Server not initialized")
}

func handleAuthVerify(c echo.Context) error {
	if globalAppServer != nil {
		return globalAppServer.handleAuthVerify(c)
	}
	return c.String(http.StatusInternalServerError, "Server not initialized")
}

func handleAdminStatus(c echo.Context) error {
	status := map[string]interface{}{
		"status":    "ok",
		"timestamp": time.Now().Format(time.RFC3339),
		"cluster":   "slurm_slurm",
	}
	if telemetryScraper != nil {
		ctx, cancel := context.WithTimeout(c.Request().Context(), 2*time.Second)
		defer cancel()
		status["telemetry"] = telemetryScraper.GetTelemetry(ctx)
	}
	return c.JSON(http.StatusOK, status)
}

// Project Self-Service Handlers

func handleListProjectsUI(c echo.Context) error {
	userToken, ok := c.Get("user").(*jwt.Token)
	if !ok || userToken == nil {
		return c.JSON(http.StatusUnauthorized, map[string]string{"error": "Unauthorized"})
	}
	claims, ok := userToken.Claims.(jwt.MapClaims)
	if !ok {
		return c.JSON(http.StatusUnauthorized, map[string]string{"error": "Invalid session"})
	}
	username, _ := claims["sun"].(string)
	activePrj, _ := claims["prj"].(string)

	if identityManager == nil {
		return c.JSON(http.StatusOK, []ProjectInfo{})
	}

	projects, err := identityManager.ListUserProjects(username)
	if err != nil {
		return c.JSON(http.StatusInternalServerError, map[string]string{"error": err.Error()})
	}

	for i := range projects {
		if projects[i].ProjectID == activePrj {
			projects[i].IsActive = true
		}
	}

	return c.JSON(http.StatusOK, projects)
}

func handleCreateProjectUI(c echo.Context) error {
	userToken, ok := c.Get("user").(*jwt.Token)
	if !ok || userToken == nil {
		return c.JSON(http.StatusUnauthorized, map[string]string{"error": "Unauthorized"})
	}
	claims, ok := userToken.Claims.(jwt.MapClaims)
	if !ok {
		return c.JSON(http.StatusUnauthorized, map[string]string{"error": "Invalid session"})
	}
	username, _ := claims["sun"].(string)

	var req struct {
		DisplayName string `json:"display_name"`
	}
	if err := c.Bind(&req); err != nil {
		return c.JSON(http.StatusBadRequest, map[string]string{"error": "Invalid JSON"})
	}

	if identityManager == nil {
		return c.JSON(http.StatusInternalServerError, map[string]string{"error": "Identity manager not configured"})
	}

	slug, gid, err := identityManager.CreateProject(username, req.DisplayName)
	if err != nil {
		if strings.Contains(err.Error(), "quota exceeded") {
			return c.JSON(http.StatusTooManyRequests, map[string]string{"error": err.Error()})
		}
		return c.JSON(http.StatusBadRequest, map[string]string{"error": err.Error()})
	}

	_ = identityManager.CompileExtrausers()
	go func() {
		ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
		defer cancel()
		_ = identityManager.ReconcileSlurm(ctx)
	}()

	return c.JSON(http.StatusCreated, map[string]interface{}{
		"project_id":   slug,
		"display_name": req.DisplayName,
		"gid":          gid,
		"owner":        username,
	})
}

func handleInviteMemberUI(c echo.Context) error {
	userToken, ok := c.Get("user").(*jwt.Token)
	if !ok || userToken == nil {
		return c.JSON(http.StatusUnauthorized, map[string]string{"error": "Unauthorized"})
	}
	claims, ok := userToken.Claims.(jwt.MapClaims)
	if !ok {
		return c.JSON(http.StatusUnauthorized, map[string]string{"error": "Invalid session"})
	}
	username, _ := claims["sun"].(string)
	projectID := c.Param("id")

	var req struct {
		StudentID string `json:"student_id"`
	}
	if err := c.Bind(&req); err != nil {
		return c.JSON(http.StatusBadRequest, map[string]string{"error": "Invalid JSON"})
	}

	if identityManager == nil {
		return c.JSON(http.StatusInternalServerError, map[string]string{"error": "Identity manager not configured"})
	}

	err := identityManager.InviteMember(username, projectID, req.StudentID)
	if err != nil {
		if strings.Contains(err.Error(), "not a member") {
			return c.JSON(http.StatusForbidden, map[string]string{"error": err.Error()})
		}
		return c.JSON(http.StatusBadRequest, map[string]string{"error": err.Error()})
	}

	_ = identityManager.CompileExtrausers()
	go func() {
		ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
		defer cancel()
		_ = identityManager.ReconcileSlurm(ctx)
	}()

	return c.JSON(http.StatusOK, map[string]string{"status": "invited", "student_id": req.StudentID, "project_id": projectID})
}

func handleSwitchProjectUI(c echo.Context) error {
	userToken, ok := c.Get("user").(*jwt.Token)
	if !ok || userToken == nil {
		return c.JSON(http.StatusUnauthorized, map[string]string{"error": "Unauthorized"})
	}
	claims, ok := userToken.Claims.(jwt.MapClaims)
	if !ok {
		return c.JSON(http.StatusUnauthorized, map[string]string{"error": "Invalid session"})
	}
	username, _ := claims["sun"].(string)

	var req struct {
		ProjectID string `json:"project_id"`
	}
	if err := c.Bind(&req); err != nil {
		return c.JSON(http.StatusBadRequest, map[string]string{"error": "Invalid JSON"})
	}

	// Verify membership
	if identityManager != nil {
		projects, err := identityManager.ListUserProjects(username)
		if err != nil {
			return c.JSON(http.StatusInternalServerError, map[string]string{"error": err.Error()})
		}
		allowed := false
		for _, p := range projects {
			if p.ProjectID == req.ProjectID {
				allowed = true
				break
			}
		}
		if !allowed {
			return c.JSON(http.StatusForbidden, map[string]string{"error": "Not a member of targeted project"})
		}
	}

	newToken, err := makeSlurmToken(username, req.ProjectID)
	if err != nil {
		return c.JSON(http.StatusInternalServerError, map[string]string{"error": "Failed to issue session token"})
	}

	c.SetCookie(&http.Cookie{
		Name:     "session",
		Value:    newToken,
		HttpOnly: true,
		Path:     "/",
		MaxAge:   tokenLifespan,
	})

	return c.JSON(http.StatusOK, map[string]string{"status": "switched", "project_id": req.ProjectID})
}

// handleVLLMAuth handles Traefik ForwardAuth subrequests for central LLM inference.
// It verifies the HMAC Bearer token in CPU memory (<0.1ms) and responds with
// X-User-Id header if valid, or 401 Unauthorized if invalid or missing.
func handleVLLMAuth(c echo.Context) error {
	authHeader := c.Request().Header.Get("Authorization")
	if authHeader == "" {
		return c.JSON(http.StatusUnauthorized, map[string]string{
			"error": "Missing Authorization header",
		})
	}

	parts := strings.SplitN(authHeader, " ", 2)
	if len(parts) != 2 || !strings.EqualFold(parts[0], "Bearer") {
		return c.JSON(http.StatusUnauthorized, map[string]string{
			"error": "Invalid Authorization header format. Expected 'Bearer <token>'",
		})
	}

	tokenStr := strings.TrimSpace(parts[1])
	uid, err := verifyInferenceToken(tokenStr)
	if err != nil {
		return c.JSON(http.StatusUnauthorized, map[string]string{
			"error": fmt.Sprintf("Authentication failed: %v", err),
		})
	}

	// Set verified user ID in response header for Traefik to inject into downstream request
	c.Response().Header().Set("X-User-Id", uid)
	return c.NoContent(http.StatusOK)
}

// handleGetInferenceToken generates or returns a 30-day inference API token for the logged-in user.
// @Summary Get inference API token
// @Description Generates or returns an HMAC-SHA256 signed Bearer token for central vLLM inference API access.
// @Tags student
// @Produce json
// @Success 200 {object} map[string]string
// @Failure 401 {object} map[string]string
// @Router /api/tokens/inference [get]
func handleGetInferenceToken(c echo.Context) error {
	userToken, ok := c.Get("user").(*jwt.Token)
	if !ok || userToken == nil {
		return c.JSON(http.StatusUnauthorized, map[string]string{"error": "Unauthorized"})
	}
	claims, ok := userToken.Claims.(jwt.MapClaims)
	if !ok {
		return c.JSON(http.StatusUnauthorized, map[string]string{"error": "Invalid session"})
	}
	username, ok := claims["sun"].(string)
	if !ok || username == "" {
		username, _ = claims["sub"].(string)
	}
	if username == "" {
		return c.JSON(http.StatusBadRequest, map[string]string{"error": "Missing user in session"})
	}

	token, err := makeInferenceToken(username)
	if err != nil {
		return c.JSON(http.StatusInternalServerError, map[string]string{"error": "Failed to generate token"})
	}

	return c.JSON(http.StatusOK, map[string]interface{}{
		"user":       username,
		"token":      token,
		"expires_in": 30 * 86400,
		"type":       "Bearer",
	})
}

// indexPage renders the main dashboard for the logged-in user.
func indexPage(c echo.Context) error {
	userToken := c.Get("user").(*jwt.Token)
	claims := userToken.Claims.(jwt.MapClaims)
	username := claims["sun"].(string)
	project := claims["prj"].(string)
	exp := int64(claims["exp"].(float64))
	expiresIn := exp - time.Now().Unix()

	// Dynamically scan for apps
	apps := scanApps(project)

	// Generate 30-day inference token for student API access
	inferenceToken, _ := makeInferenceToken(username)

	role := "student"
	if uCtx, ok := c.Get("unified_user").(*UnifiedUserContext); ok && uCtx != nil {
		role = NormalizeRole(uCtx.Role)
	}

	return c.Render(http.StatusOK, "index.html", map[string]interface{}{
		"username":        username,
		"project":         project,
		"role":            role,
		"is_staff":        RoleLevel(role) >= 2,
		"apps":            apps,
		"expires_in":      expiresIn,
		"inference_token": inferenceToken,
	})
}

// apiUserJobs returns a list of Slurm jobs belonging to the current user.
// @Summary List current user's batch jobs
// @Description Returns a list of all Slurm batch jobs submitted by the authenticated user.
// @Tags student
// @Produce json
// @Success 200 {array} map[string]interface{}
// @Failure 401 {string} string "Unauthorized"
// @Failure 500 {string} string "Slurm API Error"
// @Router /api/jobs [get]
func apiUserJobs(c echo.Context) error {
	userToken := c.Get("user").(*jwt.Token)
	claims := userToken.Claims.(jwt.MapClaims)
	username := claims["sun"].(string)
	tokenString := userToken.Raw

	slurmClient, err := client.NewClient(&client.Config{Server: slurmRestURL, AuthToken: tokenString})
	if err != nil {
		return c.String(http.StatusInternalServerError, "Slurm Client Error")
	}

	jobList := &types.V0042JobInfoList{}
	if err := slurmClient.List(context.Background(), jobList); err != nil {
		return c.String(http.StatusInternalServerError, "Slurm API Error")
	}

	userJobs := []types.V0042JobInfo{}
	for _, job := range jobList.Items {
		if ptr.Deref(job.UserName, "") == username {
			userJobs = append(userJobs, job)
		}
	}

	return c.JSON(http.StatusOK, userJobs)
}

// apiClusterStatus returns global cluster metrics and resource availability.
// @Summary Cluster job and node status
// @Description Returns active Slurm jobs, pending queue depth, and available CPU nodes.
// @Tags student
// @Produce json
// @Success 200 {object} map[string]interface{}
// @Failure 401 {string} string "Unauthorized"
// @Failure 500 {string} string "Slurm Client Error"
// @Router /api/cluster/status [get]
func apiClusterStatus(c echo.Context) error {
	userToken := c.Get("user").(*jwt.Token)
	tokenString := userToken.Raw

	slurmClient, err := client.NewClient(&client.Config{Server: slurmRestURL, AuthToken: tokenString})
	if err != nil {
		return c.String(http.StatusInternalServerError, "Slurm Client Error")
	}

	// 1. Fetch Jobs for Active & Queue Depth
	activeJobs := 0
	queueDepth := 0
	jobList := &types.V0042JobInfoList{}
	if err := slurmClient.List(context.Background(), jobList); err == nil {
		for _, j := range jobList.Items {
			stateSet := j.GetStateAsSet()
			if stateSet.Has(api.V0042JobInfoJobStateRUNNING) {
				activeJobs++
			} else if stateSet.Has(api.V0042JobInfoJobStatePENDING) {
				queueDepth++
			}
		}
	}

	// 2. Fetch Nodes for Resource counts (split schedulable CPU vs GPU nodes; skip unpartitioned EXTERNAL nodes)
	cpuNodesTotal := 0
	cpuNodesFree := 0
	gpuNodesTotal := 0
	gpuNodesFree := 0
	nodeList := &types.V0042NodeList{}
	if err := slurmClient.List(context.Background(), nodeList); err == nil {
		for _, n := range nodeList.Items {
			if n.Partitions == nil || len(*n.Partitions) == 0 {
				continue
			}
			isIdle := n.GetStateAsSet().Has(api.V0042NodeStateIDLE)
			gres := strings.ToLower(ptr.Deref(n.Gres, ""))
			if strings.Contains(gres, "gpu") {
				gpuNodesTotal++
				if isIdle {
					gpuNodesFree++
				}
			} else {
				cpuNodesTotal++
				if isIdle {
					cpuNodesFree++
				}
			}
		}
	}

	return c.JSON(http.StatusOK, map[string]interface{}{
		"active_jobs":     activeJobs,
		"cpu_nodes_total": cpuNodesTotal,
		"cpu_nodes_free":  cpuNodesFree,
		"gpu_nodes_total": gpuNodesTotal,
		"gpu_nodes_free":  gpuNodesFree,
		"queue_depth":     queueDepth,
	})
}

// checkQuota provides an application-layer soft quota pre-flight check when STUDENT_QUOTA_GB is configured.
// Note: In production HPC clusters, quota enforcement is offloaded to kernel-level Layer 2 storage
// (e.g., XFS project quotas / CephFS directory quotas as simulated in scripts/demo-xfs-quota.sh),
// which rejects writes with EDQUOT at the syscall level without userspace traversal overhead.
func checkQuota(workspace string) error {
	quotaStr := os.Getenv("STUDENT_QUOTA_GB")
	if quotaStr == "" {
		return nil
	}
	quotaGB, err := strconv.ParseFloat(quotaStr, 64)
	if err != nil || quotaGB <= 0 {
		return nil
	}

	// Verify workspace exists and is accessible before walking
	if _, err := os.Stat(workspace); err != nil {
		// If workspace is not readable (e.g., mode 700 owned by another UID), fail open
		return nil
	}

	var size int64
	var fileCount int
	const maxFilesToScan = 20000 // Guardrail against runaway traversal latency

	err = filepath.WalkDir(workspace, func(_ string, d os.DirEntry, err error) error {
		if err != nil {
			return nil // Skip unreadable entries gracefully
		}
		if !d.IsDir() {
			fileCount++
			if fileCount > maxFilesToScan {
				return filepath.SkipAll // Abort walk early to avoid locking HTTP handler
			}
			if info, err := d.Info(); err == nil {
				size += info.Size()
			}
		}
		return nil
	})
	if err != nil {
		fmt.Printf("Warning: soft quota check aborted: %v\n", err)
		return nil // Fail open on traversal errors
	}

	limit := int64(quotaGB * 1024 * 1024 * 1024)
	if size > limit {
		return fmt.Errorf("Storage Quota Exceeded: Workspace %s has used %.2f GB (Limit: %.2f GB)", workspace, float64(size)/(1024*1024*1024), quotaGB)
	}
	return nil
}

// submitJob handles the submission of both batch and interactive applications.
func submitJob(c echo.Context) error {
	userToken := c.Get("user").(*jwt.Token)
	claims := userToken.Claims.(jwt.MapClaims)
	username := claims["sun"].(string)
	project := claims["prj"].(string)
	tokenString := userToken.Raw

	appID := c.FormValue("app_id")

	// Find the targeted AppManifest
	apps := scanApps(project)
	var targetApp *AppManifest
	for _, app := range apps {
		if app.ID == appID {
			targetApp = &app
			break
		}
	}

	if targetApp == nil {
		return c.String(http.StatusBadRequest, "Application not found")
	}

	workspace := "/mnt/storage/projects/" + project
	if username == "root" {
		workspace = "/root"
	}

	// 1. Perform Soft Quota Pre-Flight Check
	if err := checkQuota(workspace); err != nil {
		return c.String(http.StatusTooManyRequests, err.Error())
	}

	// 1. Prepare Slurm arguments (Override defaults with Form data)
	finalSlurmArgs := make(map[string]string)
	for k, v := range targetApp.SlurmArgs {
		finalSlurmArgs[k] = v // copy defaults
	}

	formParams, _ := c.FormParams()
	for key, values := range formParams {
		if strings.HasPrefix(key, "slurm_") && len(values) > 0 && values[0] != "" {
			argName := strings.TrimPrefix(key, "slurm_")
			finalSlurmArgs[argName] = values[0]
		}
	}

	if targetApp.Type == "interactive" && sessionManager != nil {
		role := "student"
		if uCtx, ok := c.Get("unified_user").(*UnifiedUserContext); ok && uCtx != nil && uCtx.Role != "" {
			role = uCtx.Role
		}
		sessionID := fmt.Sprintf("%d", time.Now().UnixMilli())
		proxyURL, err := sessionManager.CreateSession(context.Background(), targetApp, finalSlurmArgs, username, project, sessionID, role)
		if err != nil {
			return c.String(http.StatusInternalServerError, "Failed to create interactive session: "+err.Error())
		}
		return c.JSON(http.StatusOK, map[string]interface{}{"job_id": sessionID, "proxy_url": proxyURL})
	}

	// 2. Build the #SBATCH header block
	sbatchHeader := "#!/bin/bash\n"
	sbatchHeader += fmt.Sprintf("#SBATCH --job-name=%s\n", targetApp.ID)
	sbatchHeader += fmt.Sprintf("#SBATCH --output=%s/logs/%s_%%j.out\n", workspace, targetApp.ID)
	sbatchHeader += fmt.Sprintf("#SBATCH --error=%s/logs/%s_%%j.err\n", workspace, targetApp.ID)

	for key, value := range finalSlurmArgs {
		sbatchHeader += fmt.Sprintf("#SBATCH --%s=%s\n", key, value)
	}

	// 3. Build the bash logic dynamically
	var sb strings.Builder
	sb.WriteString(fmt.Sprintf("mkdir -p %s/logs\n", workspace))
	sb.WriteString(fmt.Sprintf("export WORKSPACE=\"%s\"\n", workspace))
	sb.WriteString(fmt.Sprintf("export USER=\"%s\"\n", username))
	sb.WriteString(fmt.Sprintf("export HOME=\"%s\"\n", workspace))
	sb.WriteString(fmt.Sprintf("export HF_HOME=\"%s/.cache/huggingface\"\n", workspace))
	sb.WriteString("export HF_HUB_CACHE=\"/mnt/storage/models/huggingface/hub\"\n")
	sb.WriteString("export TORCH_HOME=\"/mnt/storage/models/torch\"\n")
	sb.WriteString("export TRANSFORMERS_OFFLINE=\"0\"\n")
	sb.WriteString(fmt.Sprintf("export KAGGLE_CONFIG_DIR=\"%s/.kaggle\"\n", workspace))
	sb.WriteString(fmt.Sprintf("export KAGGLEHUB_CACHE=\"%s/.cache/kagglehub\"\n", workspace))
	sb.WriteString(fmt.Sprintf("export TMPDIR=\"/mnt/storage/scratch/%s\"\n", username))
	sb.WriteString("mkdir -p \"$TMPDIR\" \"$HF_HOME\" \"$KAGGLEHUB_CACHE\" \"$KAGGLE_CONFIG_DIR\"\n")

	needsPort := strings.Contains(targetApp.ExecCommand, "$ALLOCATED_PORT")

	// Conditionally allocate port only if the app needs it
	if needsPort {
		sb.WriteString(fmt.Sprintf(`
NODE_IP=$(hostname -I | awk '{print $1}')
NODE_HOSTNAME=$(hostname)

echo "Requesting port from Portal..."
RESPONSE=$(curl -s -X POST http://portal:8080/api/internal/allocate-port \
    -H "Content-Type: application/json" \
    -d '{"job_id": "'$SLURM_JOB_ID'", "username": "%[1]s", "node_hostname": "'$NODE_HOSTNAME'", "node_ip": "'$NODE_IP'"}')

ALLOCATED_PORT=$(python3 -c "import sys, json; print(json.loads(sys.stdin.read()).get('port', ''))" <<< "$RESPONSE")

if [ -z "$ALLOCATED_PORT" ]; then
    echo "ERROR: Failed to allocate port. $RESPONSE"
    exit 1
fi

echo "Allocated port: $ALLOCATED_PORT"
export ALLOCATED_PORT=$ALLOCATED_PORT
export BASE_URL="/%[1]s/jupyter/$SLURM_JOB_ID"
`, username))
	}

	// Conditionally run in Apptainer or directly on the host
	if targetApp.ImageFile != "" {
		sb.WriteString(fmt.Sprintf(`
srun apptainer exec --bind /mnt/storage:/mnt/storage \
    %[2]s/%[3]s \
    bash -c "%[4]s"
`, workspace, targetApp.SourcePath, targetApp.ImageFile, targetApp.ExecCommand))
	} else {
		sb.WriteString(fmt.Sprintf(`
bash -c "%s"
`, targetApp.ExecCommand))
	}

	// Conditionally release the port
	if needsPort {
		sb.WriteString(`
echo "Releasing port..."
curl -s -X POST http://portal:8080/api/internal/release-port \
    -H "Content-Type: application/json" \
    -d '{"job_id": "'$SLURM_JOB_ID'"}'
`)
	}

	scriptTemplate := sbatchHeader + "\n" + sb.String()

	jobDesc := &api.V0042JobDescMsg{
		CurrentWorkingDirectory: ptr.To(workspace),
		Environment: &api.V0042StringArray{
			"PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
			"HOME=" + workspace,
			"USER=" + username,
			"WORKSPACE=" + workspace,
			"HF_HOME=" + workspace + "/.cache/huggingface",
			"HF_HUB_CACHE=/mnt/storage/models/huggingface/hub",
			"TORCH_HOME=/mnt/storage/models/torch",
			"TRANSFORMERS_OFFLINE=0",
			"KAGGLE_CONFIG_DIR=" + workspace + "/.kaggle",
			"KAGGLEHUB_CACHE=" + workspace + "/.cache/kagglehub",
			"TMPDIR=/mnt/storage/scratch/" + username,
		},
		Name: ptr.To(targetApp.ID),
		StandardOutput: ptr.To(fmt.Sprintf("%s/logs/%s_%%j.out", workspace, targetApp.ID)),
		StandardError:  ptr.To(fmt.Sprintf("%s/logs/%s_%%j.err", workspace, targetApp.ID)),
	}

	// Map common Slurm arguments directly to the REST API fields
	if val, ok := finalSlurmArgs["ntasks"]; ok {
		if v, err := strconv.Atoi(val); err == nil {
			jobDesc.Tasks = ptr.To(int32(v))
		}
	}
	if val, ok := finalSlurmArgs["nodes"]; ok {
		if v, err := strconv.Atoi(val); err == nil {
			jobDesc.MinimumNodes = ptr.To(int32(v))
		}
	}
	if val, ok := finalSlurmArgs["cpus-per-task"]; ok {
		if v, err := strconv.Atoi(val); err == nil {
			jobDesc.CpusPerTask = ptr.To(int32(v))
		}
	}
	if val, ok := finalSlurmArgs["partition"]; ok {
		jobDesc.Partition = ptr.To(val)
	}
	if val, ok := finalSlurmArgs["constraint"]; ok {
		jobDesc.Constraints = ptr.To(val)
	}

	submitReq := api.V0042JobSubmitReq{
		Job:    jobDesc,
		Script: ptr.To(scriptTemplate),
	}

	slurmClient, err := client.NewClient(&client.Config{Server: slurmRestURL, AuthToken: tokenString})
	if err != nil {
		return c.String(http.StatusInternalServerError, "Slurm Client Error")
	}

	job := &types.V0042JobInfo{}
	err = slurmClient.Create(context.Background(), job, submitReq)
	if err != nil {
		return c.String(http.StatusInternalServerError, "Slurm API Error: "+err.Error())
	}

	return c.JSON(http.StatusOK, map[string]interface{}{"job_id": ptr.Deref(job.JobId, 0)})
}

// jobStatus returns the current state and proxy URL for a specific job.
func jobStatus(c echo.Context) error {
	jobIDStr := c.Param("job_id")
	userToken := c.Get("user").(*jwt.Token)
	tokenString := userToken.Raw

	if sessionManager != nil {
		status, proxyPath, err := sessionManager.GetSessionInfo(context.Background(), jobIDStr)
		if err == nil && status != "UNKNOWN" {
			proxyURL := fmt.Sprintf("http://localhost:8080%s", proxyPath)
			return c.JSON(http.StatusOK, map[string]interface{}{
				"job_id":    jobIDStr,
				"state":     status,
				"proxy_url": proxyURL,
			})
		}
	}

	slurmClient, err := client.NewClient(&client.Config{Server: slurmRestURL, AuthToken: tokenString})
	if err != nil {
		return c.String(http.StatusInternalServerError, "Slurm Client Error")
	}

	job := &types.V0042JobInfo{}
	err = slurmClient.Get(context.Background(), client.ObjectKey(jobIDStr), job)
	if err != nil {
		return c.String(http.StatusNotFound, "Job not found")
	}

	stateSet := job.GetStateAsSet()
	stateStr := "UNKNOWN"
	if len(ptr.Deref(job.JobState, []api.V0042JobInfoJobState{})) > 0 {
		stateStr = string((*job.JobState)[0])
	}

	var proxyURL *string
	if stateSet.Has(api.V0042JobInfoJobStateRUNNING) {
		jID, err := strconv.Atoi(jobIDStr)
		if err == nil {
			lease, _ := portManager.GetLeaseByJob(jID)
			if lease != nil {
				url := fmt.Sprintf("http://localhost:8080/%s/jupyter/%d", lease.Username, lease.JobID)
				proxyURL = &url
			}
		}
	}

	return c.JSON(http.StatusOK, map[string]interface{}{
		"job_id":    jobIDStr,
		"state":     stateStr,
		"proxy_url": proxyURL,
	})
}

// jobLog reads and returns the log content for a given job.
func jobLog(c echo.Context) error {
	jobID := c.Param("job_id")
	appID := c.QueryParam("app_id") // Pass app id to locate the log file
	if appID == "" {
		appID = "jupyterlab" // fallback
	}

	userToken := c.Get("user").(*jwt.Token)
	project := userToken.Claims.(jwt.MapClaims)["prj"].(string)

	logPath := fmt.Sprintf("/mnt/storage/projects/%s/logs/%s_%s.out", project, appID, jobID)
	content, err := os.ReadFile(logPath)
	if err != nil {
		return c.JSON(http.StatusOK, map[string]interface{}{"log": "Log not yet available."})
	}
	return c.JSON(http.StatusOK, map[string]interface{}{"log": string(content)})
}

// handleAllocatePort handles internal requests from compute nodes to allocate a proxy port.
func handleAllocatePort(c echo.Context) error {
	var req struct {
		JobID        string `json:"job_id"`
		Username     string `json:"username"`
		NodeHostname string `json:"node_hostname"`
		NodeIP       string `json:"node_ip"`
	}
	if err := c.Bind(&req); err != nil {
		return err
	}
	jID, _ := strconv.Atoi(req.JobID)
	port, _ := portManager.AllocatePort(jID, req.Username, req.NodeHostname, req.NodeIP)
	return c.JSON(http.StatusOK, map[string]int{"port": port})
}

// handleReleasePort handles internal requests from compute nodes to release a proxy port.
func handleReleasePort(c echo.Context) error {
	var req struct {
		JobID string `json:"job_id"`
	}
	if err := c.Bind(&req); err != nil {
		return err
	}
	jID, _ := strconv.Atoi(req.JobID)
	if err := portManager.ReleasePort(jID); err != nil {
		c.Logger().Warnf("failed to release port for job %d: %v", jID, err)
	}
	return c.JSON(http.StatusOK, map[string]string{"status": "released"})
}

// cancelJob terminates a running job (either an interactive session or a Slurm job).
func cancelJob(c echo.Context) error {
	jobIDStr := c.Param("job_id")
	userToken := c.Get("user").(*jwt.Token)
	tokenString := userToken.Raw

	if sessionManager != nil {
		err := sessionManager.DeleteSession(context.Background(), jobIDStr)
		if err == nil {
			return c.JSON(http.StatusOK, map[string]string{"status": "cancelled"})
		}
	}

	slurmClient, err := client.NewClient(&client.Config{Server: slurmRestURL, AuthToken: tokenString})
	if err != nil {
		return c.String(http.StatusInternalServerError, "Slurm Client Error")
	}

	jobID, _ := strconv.Atoi(jobIDStr)
	job := &types.V0042JobInfo{
		V0042JobInfo: api.V0042JobInfo{
			JobId: ptr.To(int32(jobID)),
		},
	}
	err = slurmClient.Delete(context.Background(), job)
	if err != nil {
		return c.String(http.StatusInternalServerError, "Failed to cancel job: "+err.Error())
	}

	return c.JSON(http.StatusOK, map[string]string{"status": "cancelled"})
}
