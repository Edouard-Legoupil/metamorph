# start_c.sh Build Script Design

## Overview
Design document for the all-in-one container build script that builds and runs PostgreSQL, Neo4j, MinIO, FastAPI backend, and Vite frontend in a unified development environment.

## Requirements

### Functional Requirements
1. **All-in-One Container**: Build and run all services (PostgreSQL, Neo4j, MinIO, FastAPI, Vite) in containers
2. **Environment Variables**: Source from existing .env files automatically
3. **Health Checks**: Comprehensive service health validation before starting application
4. **Command Line Flags**: Support --debug and --skip-build flags
5. **Error Handling**: Robust error detection and user-friendly messages
6. **Logging**: Detailed logging with color-coded console output

### Non-Functional Requirements
1. **Portability**: Work on Linux systems with Docker and docker-compose installed
2. **Idempotency**: Safe to run multiple times
3. **Performance**: Parallel service startup where possible
4. **Maintainability**: Clear code structure with comments

## Architecture

### Component Diagram
```
start_c.sh
├── Parse CLI arguments
├── Source environment variables
├── Validate prerequisites
├── Build containers (optional)
├── Start services via docker-compose
└── Health checks & monitoring
```

### Data Flow
1. User runs `./start_c.sh [--debug] [--skip-build]`
2. Script parses arguments and sets flags
3. Script sources .env files and validates variables
4. Script checks Docker/docker-compose availability
5. If not --skip-build: builds containers using existing Dockerfiles
6. Script starts services using docker-compose up
7. Script performs comprehensive health checks
8. Script monitors services and provides status

## Implementation Details

### Environment Variables
- **Sources**: `.env`, `.env.production`, `backend/.env`
- **Required Variables**:
  - `POSTGRES_DB`, `POSTGRES_USER`, `POSTGRES_PASSWORD`
  - `NEO4J_URI`, `NEO4J_USER`, `NEO4J_PASSWORD`
  - `REDIS_URL`
  - `S3_ACCESS_KEY`, `S3_SECRET_KEY`, `S3_BUCKET`
  - `SECRET_KEY`
- **Validation**: Script checks for presence and warns about missing variables

### Health Checks
- **PostgreSQL**: Port 5432 + connection test
- **Neo4j**: Port 7687 + Cypher query test
- **MinIO**: Port 9000 + S3 endpoint test
- **Redis**: Port 6379 + PING command
- **FastAPI**: Port 8000 + /docs endpoint test
- **Vite Frontend**: Port 3000 + root endpoint test

### Build Process
- **Multi-stage Docker builds** using existing Dockerfiles
- **Frontend**: Node 18 → Nginx with built assets
- **Backend**: Python 3.11 with FastAPI and dependencies
- **Services**: PostgreSQL (pgvector), Neo4j, MinIO, Redis

### Command Line Interface
```bash
Usage: ./start_c.sh [OPTIONS]

Options:
  --debug       Enable verbose debugging output
  --skip-build  Skip Docker build step, use existing images
  --help        Show this help message
```

### Error Handling
- **Exit Codes**:
  - 0: Success
  - 1: Missing prerequisites
  - 2: Service startup failure
  - 3: Health check failure
- **Error Recovery**: Graceful cleanup on failure
- **User Feedback**: Clear, actionable error messages

### Logging
- **Console Output**: Color-coded (green=info, yellow=warning, red=error)
- **Log Files**: `logs/startup_YYYYMMDD_HHMMSS.log`
- **Error Logs**: `logs/error_YYYYMMDD_HHMMSS.log`
- **Debug Mode**: Additional verbose output when --debug flag used

## Security Considerations
- **Environment Variables**: No hardcoded secrets, all sourced from .env files
- **Port Exposure**: Follows existing docker-compose.yml port mappings
- **Container Security**: Uses official images with regular updates
- **Cleanup**: Proper signal handling for graceful shutdown

## Testing Strategy
1. **Unit Testing**: Individual function testing (bash unit test framework)
2. **Integration Testing**: Full script execution in test environment
3. **Health Check Testing**: Verify all service checks work correctly
4. **Error Path Testing**: Test various failure scenarios
5. **Performance Testing**: Measure startup time and resource usage

## Deployment Strategy
1. **File Location**: `start_c.sh` in project root
2. **Permissions**: `chmod +x start_c.sh`
3. **Documentation**: Update README.md with usage instructions
4. **Version Control**: Commit to git repository

## Future Enhancements
1. **Additional CLI flags**: --detach, --no-health-checks
2. **Service scaling**: Support for multiple instances
3. **Configuration profiles**: dev/staging/prod configurations
4. **Automatic updates**: Check for newer service images
5. **Monitoring integration**: Prometheus/Grafana support

## Approval
**Status**: Approved
**Date**: 2024-05-15
**Approver**: User

## Implementation Plan
1. Create start_c.sh script based on this design
2. Test with existing docker-compose.yml and Dockerfiles
3. Validate health checks work correctly
4. Document usage and error handling
5. Commit to repository