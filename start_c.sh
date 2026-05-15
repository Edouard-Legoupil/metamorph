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
mkdir -p "$LOG_DIR"

# Set our logging variables before sourcing env files
LOG_FILE="$LOG_DIR/startup_$(date '+%Y%m%d_%H%M%S').log"
ERROR_LOG="$LOG_DIR/error_$(date '+%Y%m%d_%H%M%S').log"

# Global variables
DEBUG=false
SKIP_BUILD=false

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

# Logging functions
log_info()   { echo -e "${GREEN}[INFO]${NC} $1"; echo "[INFO] $1" >> "${LOG_FILE}"; }
log_warning(){ echo -e "${YELLOW}[WARN]${NC} $1"; echo "[WARN] $1" >> "${LOG_FILE}"; }
log_error()  { echo -e "${RED}[ERROR]${NC} $1"; echo "[ERROR] $1" >> "${LOG_FILE}"; echo "[ERROR] $1" >> "${ERROR_LOG}"; }
log_debug()  { [ "$DEBUG" = true ] && echo -e "${BLUE}[DEBUG]${NC} $1" && [ "$DEBUG" = true ] && echo "[DEBUG] $1" >> "${LOG_FILE}"; }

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

# Environment variable handling
source_env_files() {
    log_info "🔎 Sourcing environment variables..."
    
    # Temporarily save our log file paths
    local original_log_file="$LOG_FILE"
    local original_error_log="$ERROR_LOG"
    
    # Source main .env file if exists
    if [ -f ".env" ]; then
        log_debug "Sourcing .env"
        while IFS= read -r line || [[ -n "$line" ]]; do
            # Skip comments and empty lines
            [[ "$line" =~ ^[[:space:]]*#.*$ || -z "$(echo -n "$line" | tr -d '[:space:]')" ]] && continue
            # Export the variable
            export "$line"
done < .env
    fi
    
    # Source production .env if exists
    if [ -f ".env.production" ]; then
        log_debug "Sourcing .env.production"
        while IFS= read -r line || [[ -n "$line" ]]; do
            # Skip comments and empty lines
            [[ "$line" =~ ^[[:space:]]*#.*$ || -z "$(echo -n "$line" | tr -d '[:space:]')" ]] && continue
            # Skip LOG_FILE to avoid conflicts with our logging
            [[ "$line" =~ ^[[:space:]]*LOG_FILE[[:space:]]*=.+ ]] && continue
            # Export the variable
            export "$line"
done < .env.production
    fi
    
    # Source backend .env if exists
    if [ -f "backend/.env" ]; then
        log_debug "Sourcing backend/.env"
        while IFS= read -r line || [[ -n "$line" ]]; do
            # Skip comments and empty lines
            [[ "$line" =~ ^[[:space:]]*#.*$ || -z "$(echo -n "$line" | tr -d '[:space:]')" ]] && continue
            # Export the variable
            export "$line"
done < backend/.env
    fi
    
    # Restore our log file paths
    LOG_FILE="$original_log_file"
    ERROR_LOG="$original_error_log"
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

# Main function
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

# Run main function with all arguments
main "$@"
