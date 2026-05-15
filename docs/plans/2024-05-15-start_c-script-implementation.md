# start_c.sh Implementation Plan

> **For Claude:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task.

**Goal:** Create an all-in-one container build script that builds and runs PostgreSQL, Neo4j, MinIO, FastAPI backend, and Vite frontend in a unified development environment.

**Architecture:** Bash script that orchestrates Docker Compose to build and start all services, performs comprehensive health checks, supports CLI flags (--debug, --skip-build), and provides detailed logging.

**Tech Stack:** Bash, Docker, Docker Compose, PostgreSQL, Neo4j, MinIO, FastAPI, Vite

---

### Task 1: Create start_c.sh Script Structure

**Files:**
- Create: `start_c.sh`

**Step 1: Write the script structure with basic functions**

```bash
#!/bin/bash
set -euo pipefail

# Colors for output
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
BLUE='\033[0;34m'
NC='\033[0m' # No Color

ROOT_DIR="$(pwd)"
LOG_DIR="$ROOT_DIR/logs"
LOG_FILE="$LOG_DIR/startup_$(date '+%Y%m%d_%H%M%S').log"
ERROR_LOG="$LOG_DIR/error_$(date '+%Y%m%d_%H%M%S').log"
mkdir -p "$LOG_DIR"

# Global variables
DEBUG=false
SKIP_BUILD=false

# Logging functions
log_info()   { echo -e "${GREEN}[INFO]${NC} $1" | tee -a "$LOG_FILE"; }
log_warning(){ echo -e "${YELLOW}[WARN]${NC} $1" | tee -a "$LOG_FILE"; }
log_error()  { echo -e "${RED}[ERROR]${NC} $1" | tee -a "$LOG_FILE" | tee -a "$ERROR_LOG"; }
log_debug()  { [ "$DEBUG" = true ] && echo -e "${BLUE}[DEBUG]${NC} $1" | tee -a "$LOG_FILE"; }

# Utility functions
command_exists() { command -v "$1" >/dev/null 2>&1; }
check_port() { lsof -Pi :$1 -sTCP:LISTEN -t >/dev/null 2>&1; }

# Parse command line arguments
parse_arguments() {
    while [[ $# -gt 0 ]]; do
        case $1 in
            --debug)
                DEBUG=true
                log_info "Debug mode enabled"
                shift
                ;;
            --skip-build)
                SKIP_BUILD=true
                log_info "Build step will be skipped"
                shift
                ;;
            --help|-h)
                show_help
                exit 0
                ;;
            *)
                log_error "Unknown option: $1"
                show_help
                exit 1
                ;;
        esac
    done
}

show_help() {
    echo "Usage: $0 [OPTIONS]"
    echo ""
    echo "Options:"
    echo "  --debug       Enable verbose debugging output"
    echo "  --skip-build  Skip Docker build step, use existing images"
    echo "  --help, -h    Show this help message"
}

# Main function
main() {
    log_info "🚀 Starting Metamorph All-in-One Container Setup"
    parse_arguments "$@"
    
    # TODO: Add implementation for other functions
    log_info "Script structure created successfully"
}

# Run main function with all arguments
main "$@"
```

**Step 2: Make the script executable**

Run: `chmod +x start_c.sh`
Expected: No output, script becomes executable

**Step 3: Test basic script execution**

Run: `./start_c.sh --help`
Expected: Help message displayed

**Step 4: Commit**

```bash
git add start_c.sh
git commit -m "feat: add start_c.sh script structure"
```

---

### Task 2: Add Environment Variable Handling

**Files:**
- Modify: `start_c.sh` (add environment functions)

**Step 1: Add environment variable functions**

Add these functions before the `main()` function:

```bash
# Environment variable handling
source_env_files() {
    log_info "🔎 Sourcing environment variables..."
    
    # Source main .env file if exists
    if [ -f ".env" ]; then
        log_debug "Sourcing .env"
        export $(grep -v '^#' .env | xargs)
    fi
    
    # Source production .env if exists
    if [ -f ".env.production" ]; then
        log_debug "Sourcing .env.production"
        export $(grep -v '^#' .env.production | xargs)
    fi
    
    # Source backend .env if exists
    if [ -f "backend/.env" ]; then
        log_debug "Sourcing backend/.env"
        export $(grep -v '^#' backend/.env | xargs)
    fi
}

validate_env_vars() {
    log_info "🔍 Validating environment variables..."
    
    local missing_vars=()
    local required_vars=(
        "POSTGRES_DB"
        "POSTGRES_USER" 
        "POSTGRES_PASSWORD"
        "NEO4J_URI"
        "NEO4J_USER"
        "NEO4J_PASSWORD"
        "REDIS_URL"
        "S3_ACCESS_KEY"
        "S3_SECRET_KEY"
        "S3_BUCKET"
        "SECRET_KEY"
    )
    
    for var in "${required_vars[@]}"; do
        if [ -z "${!var:-}" ]; then
            missing_vars+=("$var")
            log_warning "Missing environment variable: $var"
        else
            log_debug "$var is set"
        fi
    done
    
    if [ ${#missing_vars[@]} -gt 0 ]; then
        log_error "Missing required environment variables: ${missing_vars[*]}"
        return 1
    fi
    
    log_info "✅ All required environment variables are set"
    return 0
}
```

**Step 2: Update main function to call environment functions**

Update the `main()` function:

```bash
main() {
    log_info "🚀 Starting Metamorph All-in-One Container Setup"
    parse_arguments "$@"
    
    # Source environment variables
    source_env_files
    
    # Validate environment variables
    if ! validate_env_vars; then
        log_error "Environment validation failed. Please check your .env files."
        exit 1
    fi
    
    log_info "Script structure created successfully"
}
```

**Step 3: Test environment variable handling**

Run: `./start_c.sh`
Expected: Script runs and reports missing environment variables

**Step 4: Commit**

```bash
git add start_c.sh
git commit -m "feat: add environment variable handling to start_c.sh"
```

---

### Task 3: Add Prerequisite Checks

**Files:**
- Modify: `start_c.sh` (add prerequisite functions)

**Step 1: Add prerequisite check functions**

Add these functions before the `main()` function:

```bash
# Prerequisite checks
check_prerequisites() {
    log_info "🧰 Checking system prerequisites..."
    
    local missing_tools=()
    
    # Check for Docker
    if ! command_exists docker; then
        missing_tools+=("docker")
        log_error "Docker is not installed"
    else
        log_info "✅ Docker is installed"
    fi
    
    # Check for docker-compose
    if ! command_exists docker-compose; then
        missing_tools+=("docker-compose")
        log_error "docker-compose is not installed"
    else
        log_info "✅ docker-compose is installed"
    fi
    
    if [ ${#missing_tools[@]} -gt 0 ]; then
        log_error "Please install the following tools: ${missing_tools[*]}"
        return 1
    fi
    
    log_info "✅ All prerequisites are satisfied"
    return 0
}
```

**Step 2: Update main function to call prerequisite checks**

Update the `main()` function:

```bash
main() {
    log_info "🚀 Starting Metamorph All-in-One Container Setup"
    parse_arguments "$@"
    
    # Check prerequisites
    if ! check_prerequisites; then
        log_error "Prerequisite check failed"
        exit 1
    fi
    
    # Source environment variables
    source_env_files
    
    # Validate environment variables
    if ! validate_env_vars; then
        log_error "Environment validation failed. Please check your .env files."
        exit 1
    fi
    
    log_info "Script structure created successfully"
}
```

**Step 3: Test prerequisite checks**

Run: `./start_c.sh`
Expected: Script checks for Docker and docker-compose

**Step 4: Commit**

```bash
git add start_c.sh
git commit -m "feat: add prerequisite checks to start_c.sh"
```

---

### Task 4: Add Docker Build and Compose Functions

**Files:**
- Modify: `start_c.sh` (add build and compose functions)

**Step 1: Add Docker build and compose functions**

Add these functions before the `main()` function:

```bash
# Docker build and compose functions
build_containers() {
    log_info "🔨 Building Docker containers..."
    
    if [ "$SKIP_BUILD" = true ]; then
        log_info "Skipping build step as requested"
        return 0
    fi
    
    log_info "Building services with docker-compose..."
    if ! docker-compose build; then
        log_error "Docker build failed"
        return 1
    fi
    
    log_info "✅ Docker containers built successfully"
    return 0
}

start_services() {
    log_info "🚀 Starting services with docker-compose..."
    
    # Start services in detached mode
    if ! docker-compose up -d; then
        log_error "Failed to start services"
        return 1
    fi
    
    log_info "✅ Services started successfully"
    return 0
}

stop_services() {
    log_info "⏹️  Stopping services..."
    docker-compose down || true
}
```

**Step 2: Update main function to call build and start functions**

Update the `main()` function:

```bash
main() {
    log_info "🚀 Starting Metamorph All-in-One Container Setup"
    parse_arguments "$@"
    
    # Check prerequisites
    if ! check_prerequisites; then
        log_error "Prerequisite check failed"
        exit 1
    fi
    
    # Source environment variables
    source_env_files
    
    # Validate environment variables
    if ! validate_env_vars; then
        log_error "Environment validation failed. Please check your .env files."
        exit 1
    fi
    
    # Build containers
    if ! build_containers; then
        log_error "Build failed"
        exit 1
    fi
    
    # Start services
    if ! start_services; then
        log_error "Failed to start services"
        exit 1
    fi
    
    log_info "🎉 All services are running!"
}
```

**Step 3: Test Docker build and start functions**

Run: `./start_c.sh --skip-build` (to test without building)
Expected: Script starts services using existing images

**Step 4: Commit**

```bash
git add start_c.sh
git commit -m "feat: add Docker build and compose functions to start_c.sh"
```

---

### Task 5: Add Health Check Functions

**Files:**
- Modify: `start_c.sh` (add health check functions)

**Step 1: Add comprehensive health check functions**

Add these functions before the `main()` function:

```bash
# Health check functions
wait_for_postgres() {
    local max_attempts=30
    local attempt=1
    local delay=2
    
    log_info "🏥 Waiting for PostgreSQL to be ready..."
    
    while [ $attempt -le $max_attempts ]; do
        if check_port 5433; then  # Using 5433 as per docker-compose.yml
            log_info "✅ PostgreSQL is ready"
            return 0
        fi
        log_debug "Attempt $attempt/$max_attempts: PostgreSQL not ready yet"
        sleep $delay
        attempt=$((attempt + 1))
    done
    
    log_error "❌ PostgreSQL failed to start"
    return 1
}

wait_for_neo4j() {
    local max_attempts=30
    local attempt=1
    local delay=2
    
    log_info "🏥 Waiting for Neo4j to be ready..."
    
    while [ $attempt -le $max_attempts ]; do
        if check_port 7687; then
            log_info "✅ Neo4j is ready"
            return 0
        fi
        log_debug "Attempt $attempt/$max_attempts: Neo4j not ready yet"
        sleep $delay
        attempt=$((attempt + 1))
    done
    
    log_error "❌ Neo4j failed to start"
    return 1
}

wait_for_minio() {
    local max_attempts=30
    local attempt=1
    local delay=2
    
    log_info "🏥 Waiting for MinIO to be ready..."
    
    while [ $attempt -le $max_attempts ]; do
        if check_port 9000; then
            log_info "✅ MinIO is ready"
            return 0
        fi
        log_debug "Attempt $attempt/$max_attempts: MinIO not ready yet"
        sleep $delay
        attempt=$((attempt + 1))
    done
    
    log_error "❌ MinIO failed to start"
    return 1
}

wait_for_redis() {
    local max_attempts=30
    local attempt=1
    local delay=2
    
    log_info "🏥 Waiting for Redis to be ready..."
    
    while [ $attempt -le $max_attempts ]; do
        if check_port 6379; then
            log_info "✅ Redis is ready"
            return 0
        fi
        log_debug "Attempt $attempt/$max_attempts: Redis not ready yet"
        sleep $delay
        attempt=$((attempt + 1))
    done
    
    log_error "❌ Redis failed to start"
    return 1
}

wait_for_backend() {
    local max_attempts=30
    local attempt=1
    local delay=3
    
    log_info "🏥 Waiting for FastAPI backend to be ready..."
    
    while [ $attempt -le $max_attempts ]; do
        if check_port 8000; then
            # Additional check for /docs endpoint
            if curl -s http://localhost:8000/docs >/dev/null 2>&1; then
                log_info "✅ FastAPI backend is ready"
                return 0
            fi
        fi
        log_debug "Attempt $attempt/$max_attempts: FastAPI backend not ready yet"
        sleep $delay
        attempt=$((attempt + 1))
    done
    
    log_error "❌ FastAPI backend failed to start"
    return 1
}

wait_for_frontend() {
    local max_attempts=30
    local attempt=1
    local delay=3
    
    log_info "🏥 Waiting for Vite frontend to be ready..."
    
    while [ $attempt -le $max_attempts ]; do
        if check_port 3000; then
            # Additional check for root endpoint
            if curl -s http://localhost:3000 >/dev/null 2>&1; then
                log_info "✅ Vite frontend is ready"
                return 0
            fi
        fi
        log_debug "Attempt $attempt/$max_attempts: Vite frontend not ready yet"
        sleep $delay
        attempt=$((attempt + 1))
    done
    
    log_error "❌ Vite frontend failed to start"
    return 1
}

perform_health_checks() {
    log_info "🩺 Performing comprehensive health checks..."
    
    if ! wait_for_postgres; then
        return 1
    fi
    
    if ! wait_for_neo4j; then
        return 1
    fi
    
    if ! wait_for_minio; then
        return 1
    fi
    
    if ! wait_for_redis; then
        return 1
    fi
    
    if ! wait_for_backend; then
        return 1
    fi
    
    if ! wait_for_frontend; then
        return 1
    fi
    
    log_info "🎉 All health checks passed!"
    return 0
}
```

**Step 2: Update main function to call health checks**

Update the `main()` function:

```bash
main() {
    log_info "🚀 Starting Metamorph All-in-One Container Setup"
    parse_arguments "$@"
    
    # Check prerequisites
    if ! check_prerequisites; then
        log_error "Prerequisite check failed"
        exit 1
    fi
    
    # Source environment variables
    source_env_files
    
    # Validate environment variables
    if ! validate_env_vars; then
        log_error "Environment validation failed. Please check your .env files."
        exit 1
    fi
    
    # Build containers
    if ! build_containers; then
        log_error "Build failed"
        exit 1
    fi
    
    # Start services
    if ! start_services; then
        log_error "Failed to start services"
        exit 1
    fi
    
    # Perform health checks
    if ! perform_health_checks; then
        log_error "Health checks failed"
        stop_services
        exit 1
    fi
    
    log_info "🎉 All services are running and healthy!"
    log_info ""
    log_info "Services available at:"
    log_info "  - FastAPI Backend: http://localhost:8000"
    log_info "  - Vite Frontend:  http://localhost:3000"
    log_info "  - MinIO Console:  http://localhost:9001"
    log_info "  - PostgreSQL:     localhost:5433"
    log_info "  - Neo4j:          localhost:7687"
    log_info "  - Redis:          localhost:6379"
}
```

**Step 3: Test health check functions**

Run: `./start_c.sh --skip-build` and observe health checks
Expected: Script performs comprehensive health checks on all services

**Step 4: Commit**

```bash
git add start_c.sh
git commit -m "feat: add comprehensive health checks to start_c.sh"
```

---

### Task 6: Add Cleanup and Signal Handling

**Files:**
- Modify: `start_c.sh` (add cleanup and signal handling)

**Step 1: Add cleanup and signal handling functions**

Add these at the beginning of the script, after the color definitions:

```bash
# Cleanup and signal handling
cleanup() {
    log_info ""
    log_info "🧹 Received termination signal, cleaning up..."
    stop_services
    log_info "✅ Cleanup complete"
    exit 0
}

# Trap signals for graceful shutdown
trap cleanup SIGTERM SIGINT
```

**Step 2: Test signal handling**

Run: `./start_c.sh --skip-build` then press Ctrl+C
Expected: Script catches signal and performs cleanup

**Step 3: Commit**

```bash
git add start_c.sh
git commit -m "feat: add cleanup and signal handling to start_c.sh"
```

---

### Task 7: Final Testing and Documentation

**Files:**
- Modify: `README.md` (add usage documentation)

**Step 1: Test complete script functionality**

Run: `./start_c.sh --help`
Expected: Help message displayed

Run: `./start_c.sh --debug --skip-build`
Expected: Script runs with debug output using existing images

**Step 2: Add documentation to README.md**

Add this section to the README.md:

```markdown
## Quick Start with start_c.sh

The project includes a convenient `start_c.sh` script that builds and runs all services in containers:

```bash
# Show help
./start_c.sh --help

# Start all services (builds containers)
./start_c.sh

# Start with existing containers (skip build)
./start_c.sh --skip-build

# Start with debug output
./start_c.sh --debug

# Combine flags
./start_c.sh --debug --skip-build
```

The script:
- Builds Docker containers for all services
- Starts PostgreSQL, Neo4j, MinIO, Redis, FastAPI, and Vite frontend
- Performs comprehensive health checks
- Provides color-coded logging
- Handles graceful shutdown on Ctrl+C

**Prerequisites:**
- Docker and docker-compose installed
- Environment variables configured in .env files
```

**Step 3: Final commit**

```bash
git add start_c.sh README.md
git commit -m "feat: complete start_c.sh implementation with documentation"
```

---

## Implementation Complete

The `start_c.sh` script provides a comprehensive all-in-one container solution for the Metamorph project, handling:
- Environment variable management
- Prerequisite validation
- Docker container building
- Service orchestration via docker-compose
- Comprehensive health checking
- Graceful cleanup and signal handling
- Debug and skip-build options

**Plan complete and saved to `docs/plans/2024-05-15-start_c-script-implementation.md`. Two execution options:**

**1. Subagent-Driven (this session)** - I dispatch fresh subagent per task, review between tasks, fast iteration

**2. Parallel Session (separate)** - Open new session with executing-plans, batch execution with checkpoints

**Which approach?**