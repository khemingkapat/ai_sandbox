package main

import (
	"errors"
	"net/http"
	"strconv"
	"time"

	"github.com/labstack/echo/v4"
	"github.com/prometheus/client_golang/prometheus"
	"github.com/prometheus/client_golang/prometheus/collectors"
	"github.com/prometheus/client_golang/prometheus/promhttp"
)

// PortalMetrics holds the Prometheus registry and HTTP/telemetry collectors for hpc-portal.
type PortalMetrics struct {
	registry        *prometheus.Registry
	httpRequests    *prometheus.CounterVec
	httpDurationSec *prometheus.HistogramVec
}

// NewPortalMetrics constructs an isolated Prometheus registry with Go runtime,
// process, HTTP request, and active Slurm incident metrics.
func NewPortalMetrics(scraper *TelemetryScraper) *PortalMetrics {
	reg := prometheus.NewRegistry()
	reg.MustRegister(
		collectors.NewGoCollector(),
		collectors.NewProcessCollector(collectors.ProcessCollectorOpts{}),
	)

	httpRequests := prometheus.NewCounterVec(
		prometheus.CounterOpts{
			Name: "portal_http_requests_total",
			Help: "Total number of HTTP requests handled by hpc-portal.",
		},
		[]string{"method", "path", "status"},
	)

	httpDurationSec := prometheus.NewHistogramVec(
		prometheus.HistogramOpts{
			Name:    "portal_http_request_duration_seconds",
			Help:    "Histogram of HTTP request latencies in seconds for hpc-portal.",
			Buckets: prometheus.DefBuckets,
		},
		[]string{"method", "path", "status"},
	)

	incidentsActive := prometheus.NewGaugeFunc(
		prometheus.GaugeOpts{
			Name: "portal_slurm_incidents_active",
			Help: "Current number of active Slurm job failure incidents in the portal ring buffer.",
		},
		func() float64 {
			if scraper == nil {
				return 0
			}
			return float64(scraper.IncidentCount())
		},
	)

	reg.MustRegister(httpRequests, httpDurationSec, incidentsActive)

	return &PortalMetrics{
		registry:        reg,
		httpRequests:    httpRequests,
		httpDurationSec: httpDurationSec,
	}
}

// Middleware records HTTP request counts and latencies keyed by Echo's route template
// (c.Path()) to prevent label cardinality explosions, excluding /metrics and /healthz.
func (m *PortalMetrics) Middleware() echo.MiddlewareFunc {
	return func(next echo.HandlerFunc) echo.HandlerFunc {
		return func(c echo.Context) error {
			rawPath := c.Request().URL.Path
			if rawPath == "/metrics" || rawPath == "/healthz" {
				return next(c)
			}

			start := time.Now()
			err := next(c)
			elapsed := time.Since(start).Seconds()

			routePath := c.Path()
			if routePath == "/metrics" || routePath == "/healthz" {
				return err
			}
			if routePath == "" {
				routePath = "unmatched"
			}

			status := c.Response().Status
			if err != nil {
				var httpErr *echo.HTTPError
				if errors.As(err, &httpErr) {
					status = httpErr.Code
				} else if !c.Response().Committed {
					status = http.StatusInternalServerError
				}
			}
			if status == 0 {
				status = http.StatusOK
			}

			method := c.Request().Method
			statusStr := strconv.Itoa(status)
			m.httpRequests.WithLabelValues(method, routePath, statusStr).Inc()
			m.httpDurationSec.WithLabelValues(method, routePath, statusStr).Observe(elapsed)

			return err
		}
	}
}

// Handler returns the Echo handler serving Prometheus text exposition on /metrics.
func (m *PortalMetrics) Handler() echo.HandlerFunc {
	return echo.WrapHandler(promhttp.HandlerFor(m.registry, promhttp.HandlerOpts{}))
}
