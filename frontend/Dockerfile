# syntax=podman/podman-docker:3.4
# Compatible with both docker and podman build

# Stage 1: Build the frontend
FROM node:18 as builder
WORKDIR /app

# Copy package files first for better caching
COPY ./frontend/package*.json ./
RUN npm install

# Copy source files
COPY ./frontend .

# Build the application
RUN npm run build

# Stage 2: Serve the application
FROM docker.io/library/nginx:1.25-alpine
WORKDIR /usr/share/nginx/html

# Copy built files from builder
COPY --from=builder /app/dist .

# Copy nginx configuration
COPY infra/nginx/frontend.conf /etc/nginx/conf.d/default.conf

# Expose port
EXPOSE 3000

# Start nginx
CMD ["nginx", "-g", "daemon off;"]
