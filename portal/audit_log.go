package main

import (
	"io"
	"log/slog"
	"net/http"
	"os"
	"strings"
	"time"

	"github.com/golang-jwt/jwt/v5"
	"github.com/labstack/echo/v4"
)

const auditMetaContextKey = "audit_meta"

// AuditMeta holds per-request semantic audit attributes populated by handlers
// and middleware and emitted once by AuditMiddleware at request completion.
type AuditMeta struct {
	Action string
	Target string
	User   string
	Role   string
}

func getOrInitAuditMeta(c echo.Context) *AuditMeta {
	if c == nil {
		return nil
	}
	if existing, ok := c.Get(auditMetaContextKey).(*AuditMeta); ok && existing != nil {
		return existing
	}
	meta := &AuditMeta{}
	c.Set(auditMetaContextKey, meta)
	return meta
}

func sanitizeAuditTarget(target string) string {
	target = strings.TrimSpace(target)
	if idx := strings.IndexByte(target, '?'); idx != -1 {
		target = target[:idx]
	}
	return target
}

// SetAuditEvent enriches the current request's audit metadata with a canonical
// action name and sanitized target resource.
func SetAuditEvent(c echo.Context, action, target string) {
	meta := getOrInitAuditMeta(c)
	if meta == nil {
		return
	}
	if action != "" {
		meta.Action = action
	}
	if cleanTarget := sanitizeAuditTarget(target); cleanTarget != "" {
		meta.Target = cleanTarget
	}
}

// SetAuditIdentity enriches the current request's audit metadata with the
// authenticated user and role.
func SetAuditIdentity(c echo.Context, user, role string) {
	meta := getOrInitAuditMeta(c)
	if meta == nil {
		return
	}
	if user != "" {
		meta.User = user
	}
	if role != "" {
		meta.Role = role
	}
}

func isSuppressedAuditPath(path string) bool {
	switch path {
	case "/healthz", "/metrics", "/api/auth/verify":
		return true
	default:
		return false
	}
}

// AuditMiddleware emits exactly one structured JSON audit log line per HTTP
// request using Go stdlib log/slog. Passing w == nil defaults to os.Stdout.
// Successful (< 400) requests to /healthz, /metrics, and /api/auth/verify are
// suppressed to prevent log volume noise while preserving >= 400 denials.
func AuditMiddleware(w io.Writer) echo.MiddlewareFunc {
	if w == nil {
		w = os.Stdout
	}
	handler := slog.NewJSONHandler(w, &slog.HandlerOptions{
		ReplaceAttr: func(groups []string, a slog.Attr) slog.Attr {
			if len(groups) == 0 && a.Key == slog.TimeKey {
				return slog.Attr{}
			}
			return a
		},
	})
	logger := slog.New(handler)

	return func(next echo.HandlerFunc) echo.HandlerFunc {
		return func(c echo.Context) error {
			start := time.Now()
			meta := &AuditMeta{}
			c.Set(auditMetaContextKey, meta)

			if err := next(c); err != nil {
				c.Error(err)
			}

			status := c.Response().Status
			if status == 0 {
				status = http.StatusOK
			}

			req := c.Request()
			path := "/"
			if req != nil && req.URL != nil && req.URL.Path != "" {
				path = req.URL.Path
			}

			if status < http.StatusBadRequest && isSuppressedAuditPath(path) {
				return nil
			}

			user := meta.User
			role := meta.Role
			if uCtx, ok := c.Get("unified_user").(*UnifiedUserContext); ok && uCtx != nil {
				if user == "" && uCtx.StudentID != "" {
					user = uCtx.StudentID
				}
				if role == "" && uCtx.Role != "" {
					role = NormalizeRole(uCtx.Role)
				}
			}
			if user == "" {
				if tok, ok := c.Get("user").(*jwt.Token); ok && tok != nil {
					if claims, ok := tok.Claims.(jwt.MapClaims); ok {
						if sun, _ := claims["sun"].(string); sun != "" {
							user = sun
						} else if sub, _ := claims["sub"].(string); sub != "" {
							user = sub
						}
					}
				}
			}
			if user == "" {
				user = "anonymous"
			}
			if role == "" {
				role = "anonymous"
			}

			action := meta.Action
			if action == "" {
				action = "http_request"
			}

			target := sanitizeAuditTarget(meta.Target)
			if target == "" {
				target = path
			}

			sourceIP := c.RealIP()
			if sourceIP == "" {
				sourceIP = "unknown"
			}

			latencyMS := time.Since(start).Milliseconds()
			if latencyMS < 0 {
				latencyMS = 0
			}

			logger.Info("audit",
				slog.String("timestamp", time.Now().UTC().Format(time.RFC3339Nano)),
				slog.String("user", user),
				slog.String("role", role),
				slog.String("source_ip", sourceIP),
				slog.String("action", action),
				slog.String("target", target),
				slog.Int("status", status),
				slog.Int64("latency_ms", latencyMS),
			)
			return nil
		}
	}
}
