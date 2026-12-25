# syntax=docker/dockerfile:1

# --- Stage 1: Build static Go binary ---
FROM golang:1.26.12-alpine AS builder

WORKDIR /src

# Cache module downloads separately from source edits.
COPY go.mod go.sum ./
RUN go mod download && go mod verify

COPY . .

# CGO_ENABLED=0: fully static binary (no libc dependency; sqlite is test-only)
# -trimpath: reproducible build without leaking host paths
# -ldflags="-s -w": strip symbol table and DWARF debug info
RUN CGO_ENABLED=0 GOOS=linux go build -trimpath -ldflags="-s -w" -o /out/server .

# --- Stage 2: Minimal distroless runtime ---
# Includes CA certificates, tzdata, and nonroot user (UID/GID 65532).
# No shell, package manager, or extra utilities.
FROM gcr.io/distroless/static-debian12:nonroot AS runtime

ENV ENV=PROD \
    SERVER_PORT=8082

COPY --from=builder --chown=nonroot:nonroot /out/server /server

USER nonroot:nonroot

EXPOSE 8082

ENTRYPOINT ["/server"]
