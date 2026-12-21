package main

import (
	"testing"
	"time"
)

// TestWP09B_Telemetry_DualVLLM_BothHealthy verifies that when both vllm-fast and vllm-smart
// are reachable (along with MLflow, Slurm, and Storage), all vLLM service entries and root
// status report "healthy".
func TestWP09B_Telemetry_DualVLLM_BothHealthy(t *testing.T) {
	scraper := NewTelemetryScraper(30*time.Second, "test-token")

	probes := SubsystemProbes{
		VLLMReachable:      true,
		VLLMSmartReachable: true,
		MLflowReachable:    true,
		SlurmReachable:     true,
		StorageOK:          true,
		BatchGPURunning:    false,
	}

	data := scraper.computeTelemetry(probes)

	if data.Services["vllm_fast"] != "healthy" {
		t.Fatalf("expected services[vllm_fast] == %q, got %q", "healthy", data.Services["vllm_fast"])
	}
	if data.Services["vllm_smart"] != "healthy" {
		t.Fatalf("expected services[vllm_smart] == %q, got %q", "healthy", data.Services["vllm_smart"])
	}
	if data.Services["vllm"] != "healthy" {
		t.Fatalf("expected services[vllm] == %q, got %q", "healthy", data.Services["vllm"])
	}
	if data.Status != "healthy" {
		t.Fatalf("expected root status == %q, got %q", "healthy", data.Status)
	}
}

// TestWP09B_Telemetry_DualVLLM_SmartDownDegraded verifies partial outage visibility when
// vllm-fast is reachable and vllm-smart is unreachable (with no batch GPU job running).
func TestWP09B_Telemetry_DualVLLM_SmartDownDegraded(t *testing.T) {
	scraper := NewTelemetryScraper(30*time.Second, "test-token")

	probes := SubsystemProbes{
		VLLMReachable:      true,
		VLLMSmartReachable: false,
		MLflowReachable:    true,
		SlurmReachable:     true,
		StorageOK:          true,
		BatchGPURunning:    false,
	}

	data := scraper.computeTelemetry(probes)

	if data.Services["vllm_fast"] != "healthy" {
		t.Fatalf("expected services[vllm_fast] == %q, got %q", "healthy", data.Services["vllm_fast"])
	}
	if data.Services["vllm_smart"] != "error" {
		t.Fatalf("expected services[vllm_smart] == %q, got %q", "error", data.Services["vllm_smart"])
	}
	if data.Services["vllm"] != "error" {
		t.Fatalf("expected services[vllm] == %q, got %q", "error", data.Services["vllm"])
	}
	if data.Status != "degraded" {
		t.Fatalf("expected root status == %q, got %q", "degraded", data.Status)
	}
}

// TestWP09B_Telemetry_DualVLLM_FastDownDegraded verifies reverse partial outage visibility when
// vllm-fast is unreachable and vllm-smart is reachable (with no batch GPU job running).
func TestWP09B_Telemetry_DualVLLM_FastDownDegraded(t *testing.T) {
	scraper := NewTelemetryScraper(30*time.Second, "test-token")

	probes := SubsystemProbes{
		VLLMReachable:      false,
		VLLMSmartReachable: true,
		MLflowReachable:    true,
		SlurmReachable:     true,
		StorageOK:          true,
		BatchGPURunning:    false,
	}

	data := scraper.computeTelemetry(probes)

	if data.Services["vllm_fast"] != "error" {
		t.Fatalf("expected services[vllm_fast] == %q, got %q", "error", data.Services["vllm_fast"])
	}
	if data.Services["vllm_smart"] != "healthy" {
		t.Fatalf("expected services[vllm_smart] == %q, got %q", "healthy", data.Services["vllm_smart"])
	}
	if data.Services["vllm"] != "error" {
		t.Fatalf("expected services[vllm] == %q, got %q", "error", data.Services["vllm"])
	}
	if data.Status != "degraded" {
		t.Fatalf("expected root status == %q, got %q", "degraded", data.Status)
	}
}

// TestWP09B_NewTelemetryScraper_SmartHealthURL verifies default and env override behavior
// for VLLM_SMART_HEALTH_URL.
func TestWP09B_NewTelemetryScraper_SmartHealthURL(t *testing.T) {
	const defaultSmartURL = "http://vllm-smart-service.services.svc.cluster.local:8001/health"

	t.Run("default", func(t *testing.T) {
		t.Setenv("VLLM_SMART_HEALTH_URL", "")
		scraper := NewTelemetryScraper(30*time.Second, "test-token")
		if scraper.vllmSmartURL != defaultSmartURL {
			t.Fatalf("expected default vllmSmartURL %q, got %q", defaultSmartURL, scraper.vllmSmartURL)
		}
	})

	t.Run("env override", func(t *testing.T) {
		const customURL = "http://127.0.0.1:18001/health"
		t.Setenv("VLLM_SMART_HEALTH_URL", customURL)
		scraper := NewTelemetryScraper(30*time.Second, "test-token")
		if scraper.vllmSmartURL != customURL {
			t.Fatalf("expected overridden vllmSmartURL %q, got %q", customURL, scraper.vllmSmartURL)
		}
	})
}
