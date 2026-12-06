package main

import (
	"database/sql"
	"fmt"
	"log"
	"net"
	"os"
	"path/filepath"
	"strconv"
	"sync"
	"time"

	// Import the SQLite driver.
	_ "github.com/mattn/go-sqlite3"
	"gopkg.in/yaml.v3"
)

const (
	defaultAppType = "jupyter"
	vllmAppType    = "vllm"
)

// PortLease represents a single port allocation for a user job.
type PortLease struct {
	// Port is the allocated port number.
	Port int
	// JobID is the Slurm job ID associated with this lease.
	JobID int
	// Username is the owner of the job.
	Username string
	// NodeHostname is the hostname of the compute node where the job is running.
	NodeHostname string
	// NodeIP is the IP address of the compute node.
	NodeIP string
	// LeasedAt is the timestamp when the port was allocated.
	LeasedAt string
	// Status is the current state of the lease ("active" or "released").
	Status string
	// AppType is the proxied application type ("jupyter" or "vllm").
	AppType string
}

// PortManager handles the lifecycle of proxy ports for interactive applications.
// It persists leases in a SQLite database and generates dynamic Traefik configurations.
type PortManager struct {
	// mu serializes SQLite operations and dynamic-routes.yml writes.
	mu sync.Mutex
	// db is the handle to the SQLite database.
	db *sql.DB
	// dbPath is the filesystem path to the SQLite database.
	dbPath string
	// portMin is the lower bound of the port range to manage.
	portMin int
	// portMax is the upper bound of the port range to manage.
	portMax int
	// traefikConfigDir is the directory where dynamic Traefik YAML files are written.
	traefikConfigDir string
}

// TraefikConfig represents the structure of Traefik's dynamic configuration.
type TraefikConfig struct {
	// HTTP defines the HTTP-specific configuration.
	HTTP struct {
		// Routers maps router names to their configurations.
		Routers map[string]map[string]interface{} `yaml:"routers"`
		// Middlewares maps middleware names to their configurations.
		Middlewares map[string]map[string]interface{} `yaml:"middlewares,omitempty"`
		// Services maps service names to their configurations.
		Services map[string]map[string]interface{} `yaml:"services"`
	} `yaml:"http"`
}

// NewPortManager initializes a new PortManager instance.
// It creates the database and Traefik config directories if they do not exist.
func NewPortManager(dbPath string, portMin, portMax int, traefikDir string) *PortManager {
	if err := os.MkdirAll(filepath.Dir(dbPath), 0755); err != nil {
		log.Printf("Warning: failed to create DB directory: %v", err)
	}
	if err := os.MkdirAll(traefikDir, 0755); err != nil {
		log.Printf("Warning: failed to create Traefik directory: %v", err)
	}

	db, err := sql.Open("sqlite3", dbPath)
	if err != nil {
		log.Fatalf("Failed to open database: %v", err)
	}

	pm := &PortManager{
		db:               db,
		dbPath:           dbPath,
		portMin:          portMin,
		portMax:          portMax,
		traefikConfigDir: traefikDir,
	}
	pm.initDB()
	return pm
}

// initDB creates the necessary tables for lease management if they do not exist.
func (pm *PortManager) initDB() {
	query1 := `CREATE TABLE IF NOT EXISTS port_leases (
		port INTEGER PRIMARY KEY,
		job_id INTEGER,
		username TEXT,
		node_hostname TEXT,
		node_ip TEXT,
		leased_at TIMESTAMP,
		released_at TIMESTAMP,
		status TEXT DEFAULT 'active',
		app_type TEXT DEFAULT 'jupyter'
	);`
	query2 := `CREATE TABLE IF NOT EXISTS port_queue (
		id INTEGER PRIMARY KEY AUTOINCREMENT,
		last_allocated_port INTEGER DEFAULT 29999
	);`

	if _, err := pm.db.Exec(query1); err != nil {
		log.Fatalf("Failed to create port_leases table: %v", err)
	}
	if _, err := pm.db.Exec(query2); err != nil {
		log.Fatalf("Failed to create port_queue table: %v", err)
	}

	if err := pm.ensureAppTypeColumn(); err != nil {
		log.Fatalf("Failed to migrate port_leases app_type column: %v", err)
	}

	var count int
	err := pm.db.QueryRow("SELECT COUNT(*) FROM port_queue").Scan(&count)
	if err != nil {
		log.Fatalf("Failed to query port_queue: %v", err)
	}
	if count == 0 {
		if _, err := pm.db.Exec("INSERT INTO port_queue (last_allocated_port) VALUES (?)", pm.portMin-1); err != nil {
			log.Fatalf("Failed to initialize port_queue: %v", err)
		}
	}
}

func (pm *PortManager) ensureAppTypeColumn() error {
	rows, err := pm.db.Query("PRAGMA table_info(port_leases)")
	if err != nil {
		return err
	}
	defer func() { _ = rows.Close() }()

	hasAppType := false
	for rows.Next() {
		var cid int
		var name, colType string
		var notNull, pk int
		var dfltValue sql.NullString
		if err := rows.Scan(&cid, &name, &colType, &notNull, &dfltValue, &pk); err != nil {
			return err
		}
		if name == "app_type" {
			hasAppType = true
			break
		}
	}
	if err := rows.Err(); err != nil {
		return err
	}
	if !hasAppType {
		_, err := pm.db.Exec("ALTER TABLE port_leases ADD COLUMN app_type TEXT DEFAULT 'jupyter'")
		return err
	}
	return nil
}

// getNextPortCircular finds the next available port using a circular allocation strategy.
func (pm *PortManager) getNextPortCircular() (int, error) {
	var lastPort int
	err := pm.db.QueryRow("SELECT last_allocated_port FROM port_queue WHERE id = 1").Scan(&lastPort)
	if err != nil {
		return 0, fmt.Errorf("failed to get last allocated port: %w", err)
	}

	nextPort := lastPort + 1
	if nextPort > pm.portMax {
		nextPort = pm.portMin
	}

	maxAttempts := pm.portMax - pm.portMin + 1
	for attempts := 0; attempts < maxAttempts; attempts++ {
		var existingPort int
		err := pm.db.QueryRow("SELECT port FROM port_leases WHERE port = ? AND status = 'active'", nextPort).Scan(&existingPort)
		if err == sql.ErrNoRows {
			if _, err := pm.db.Exec("UPDATE port_queue SET last_allocated_port = ? WHERE id = 1", nextPort); err != nil {
				return 0, fmt.Errorf("failed to update last allocated port: %w", err)
			}
			return nextPort, nil
		}
		nextPort++
		if nextPort > pm.portMax {
			nextPort = pm.portMin
		}
	}
	return 0, fmt.Errorf("no available ports")
}

// AllocatePort finds and reserves a port for a given Jupyter job.
func (pm *PortManager) AllocatePort(jobID int, username, nodeHostname, nodeIP string) (int, error) {
	return pm.AllocatePortForApp(jobID, username, nodeHostname, nodeIP, defaultAppType)
}

// AllocatePortForApp finds and reserves a port for a given job and application type ("jupyter" or "vllm").
func (pm *PortManager) AllocatePortForApp(jobID int, username, nodeHostname, nodeIP, appType string) (int, error) {
	if appType == "" {
		appType = defaultAppType
	}

	pm.mu.Lock()
	defer pm.mu.Unlock()

	port, err := pm.getNextPortCircular()
	if err != nil {
		return 0, err
	}

	_, err = pm.db.Exec(`INSERT OR REPLACE INTO port_leases 
		(port, job_id, username, node_hostname, node_ip, leased_at, status, app_type) 
		VALUES (?, ?, ?, ?, ?, ?, 'active', ?)`,
		port, jobID, username, nodeHostname, nodeIP, time.Now().Format(time.RFC3339), appType)

	if err != nil {
		return 0, fmt.Errorf("failed to insert lease: %w", err)
	}

	pm.updateTraefikRoutes()
	return port, nil
}

// ReleasePort marks a port lease as released and updates proxy configuration.
func (pm *PortManager) ReleasePort(jobID int) error {
	pm.mu.Lock()
	defer pm.mu.Unlock()

	_, err := pm.db.Exec(`UPDATE port_leases SET status = 'released', released_at = ? WHERE job_id = ? AND status = 'active'`,
		time.Now().Format(time.RFC3339), jobID)
	if err == nil {
		pm.updateTraefikRoutes()
	}
	return err
}

// GetLeaseByJob retrieves the active port lease for a specific Slurm job ID.
func (pm *PortManager) GetLeaseByJob(jobID int) (*PortLease, error) {
	pm.mu.Lock()
	defer pm.mu.Unlock()

	var lease PortLease
	err := pm.db.QueryRow(`SELECT port, job_id, username, node_hostname, node_ip, leased_at, status, COALESCE(app_type, 'jupyter') 
		FROM port_leases WHERE job_id = ? AND status = 'active'`, jobID).Scan(
		&lease.Port, &lease.JobID, &lease.Username, &lease.NodeHostname, &lease.NodeIP, &lease.LeasedAt, &lease.Status, &lease.AppType)

	if err != nil {
		return nil, err
	}
	return &lease, nil
}

// updateTraefikRoutes regenerates the dynamic Traefik routing configuration from active leases.
// Callers must hold pm.mu.
func (pm *PortManager) updateTraefikRoutes() {
	rows, err := pm.db.Query("SELECT port, job_id, username, node_ip, COALESCE(app_type, 'jupyter') FROM port_leases WHERE status = 'active'")
	if err != nil {
		log.Println("Error reading active leases:", err)
		return
	}
	defer func() { _ = rows.Close() }()

	config := TraefikConfig{}
	config.HTTP.Routers = make(map[string]map[string]interface{})
	config.HTTP.Middlewares = make(map[string]map[string]interface{})
	config.HTTP.Services = make(map[string]map[string]interface{})

	for rows.Next() {
		var port, jobID int
		var username, nodeIP, appType string
		if err := rows.Scan(&port, &jobID, &username, &nodeIP, &appType); err != nil {
			log.Printf("Error scanning lease row: %v", err)
			continue
		}
		if appType == "" {
			appType = defaultAppType
		}

		routerName := fmt.Sprintf("%s-job-%d", appType, jobID)
		serviceName := fmt.Sprintf("%s-service-%d", appType, jobID)
		prefix := fmt.Sprintf("/%s/%s/%d", username, appType, jobID)

		routerCfg := map[string]interface{}{
			"rule":        fmt.Sprintf("PathPrefix(`%s`)", prefix),
			"service":     serviceName,
			"entryPoints": []string{"web"},
		}
		if appType == vllmAppType {
			mwName := fmt.Sprintf("vllm-strip-%d", jobID)
			config.HTTP.Middlewares[mwName] = map[string]interface{}{
				"stripPrefix": map[string]interface{}{
					"prefixes": []string{prefix},
				},
			}
			routerCfg["middlewares"] = []string{mwName}
		}

		config.HTTP.Routers[routerName] = routerCfg
		config.HTTP.Services[serviceName] = map[string]interface{}{
			"loadBalancer": map[string]interface{}{
				"servers": []map[string]string{{"url": fmt.Sprintf("http://%s", net.JoinHostPort(nodeIP, strconv.Itoa(port)))}},
			},
		}
	}

	yamlData, err := yaml.Marshal(&config)
	if err != nil {
		log.Printf("Error marshaling Traefik config: %v", err)
		return
	}
	if err := writeFileAtomic(filepath.Join(pm.traefikConfigDir, "dynamic-routes.yml"), yamlData, 0644); err != nil {
		log.Printf("Error writing Traefik config: %v", err)
	}
}

func writeFileAtomic(targetPath string, data []byte, perm os.FileMode) error {
	dir := filepath.Dir(targetPath)
	tmpFile, err := os.CreateTemp(dir, ".dynamic-routes-*.yml.tmp")
	if err != nil {
		return err
	}
	tmpPath := tmpFile.Name()
	cleanup := func() { _ = os.Remove(tmpPath) }

	if _, err := tmpFile.Write(data); err != nil {
		_ = tmpFile.Close()
		cleanup()
		return err
	}
	if err := tmpFile.Chmod(perm); err != nil {
		_ = tmpFile.Close()
		cleanup()
		return err
	}
	if err := tmpFile.Close(); err != nil {
		cleanup()
		return err
	}
	if err := os.Rename(tmpPath, targetPath); err != nil {
		cleanup()
		return err
	}
	return nil
}
