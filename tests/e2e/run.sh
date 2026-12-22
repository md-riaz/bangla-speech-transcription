#!/usr/bin/env bash
# End-to-end run of the whole Compose stack against a fake PBX, a fake Gemini and Mailpit.
# Needs Docker with Compose, python3 and ssh-keygen. No real credentials, only synthetic data.
#
#   tests/e2e/run.sh          build, run the scenario and remove everything it created
#   KEEP=1 tests/e2e/run.sh   leave the stack running for inspection
#
# E2E_COMPOSE_EXTRA may name one more Compose file, for example for local build settings.
set -euo pipefail

cd "$(dirname "$0")/../.."
ROOT=$PWD
rand() { python3 -c "import secrets; print(secrets.token_hex($1))"; }

export E2E_PROJECT="cm-e2e-$(rand 4)"
E2E_DIR=$(mktemp -d)
export E2E_DIR SSH_DIR="$E2E_DIR/ssh" CALLMONITOR_ENV_FILE="$E2E_DIR/env"

files=(-f "$ROOT/docker-compose.yml" -f "$ROOT/docker-compose.test.yml")
if [ -n "${E2E_COMPOSE_EXTRA:-}" ]; then files+=(-f "$E2E_COMPOSE_EXTRA"); fi
compose=(docker compose -p "$E2E_PROJECT" --env-file "$E2E_DIR/env" "${files[@]}")
# scenario.py runs the same command.
export E2E_COMPOSE="${compose[*]}"

cleanup() {
    status=$?
    set +e
    if [ "$status" -ne 0 ] && [ -f "$E2E_DIR/env" ]; then
        echo "--- failed (exit $status): service state and logs ---"
        "${compose[@]}" ps -a
        "${compose[@]}" logs --no-color --tail 80
    fi
    if [ -n "${KEEP:-}" ]; then
        echo "Kept: project $E2E_PROJECT, files $E2E_DIR"
    else
        [ -f "$E2E_DIR/env" ] && "${compose[@]}" down -v --remove-orphans >/dev/null 2>&1
        rm -rf "$E2E_DIR"
    fi
    exit "$status"
}
trap cleanup EXIT
trap 'exit 130' INT TERM

chmod 755 "$E2E_DIR"
mkdir -p "$E2E_DIR/pbx" "$E2E_DIR/ssh" "$E2E_DIR/recordings/e2e.test/archive"

ssh-keygen -q -t ed25519 -N '' -C e2e-host -f "$E2E_DIR/pbx/ssh_host_ed25519_key"
ssh-keygen -q -t ed25519 -N '' -C e2e-client -f "$E2E_DIR/ssh/id_ed25519"
cp "$E2E_DIR/ssh/id_ed25519.pub" "$E2E_DIR/pbx/authorized_keys"
echo "fakepbx $(cut -d' ' -f1,2 "$E2E_DIR/pbx/ssh_host_ed25519_key.pub")" \
    > "$E2E_DIR/ssh/known_hosts"
chmod 755 "$E2E_DIR/ssh"
chmod 644 "$E2E_DIR/ssh/known_hosts"

web_port=$(python3 -c 'import socket
s = socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1])')
(
    umask 077
    cat > "$E2E_DIR/env" <<ENV
SECRET_KEY=$(rand 32)
ADMIN_EMAIL=admin@e2e.test
ADMIN_PASSWORD=$(rand 16)
PUBLIC_URL=http://127.0.0.1:$web_port
BIND_ADDR=127.0.0.1
WEB_PORT=$web_port
TZ=Asia/Dhaka
POSTGRES_PASSWORD=$(rand 16)
PBX_ADMIN_PASSWORD=$(rand 16)
PBX_SSH_HOST=fakepbx
PBX_DB_PASSWORD=$(rand 16)
POLL_INTERVAL_SECONDS=10
GOOGLE_API_KEY=e2e-fake-$(rand 16)
GEMINI_BASE_URL=http://fakegemini:8000
SMTP_HOST=mailpit
SMTP_PORT=1025
SMTP_SECURITY=none
SMTP_FROM=monitor@e2e.test
REPORT_RECIPIENTS=boss@e2e.test
ALERT_RECIPIENTS=qa@e2e.test
DAILY_REPORT_TIME=00:00
ENV
)

echo "Building images"
"${compose[@]}" build --quiet

echo "Generating synthetic recordings"
# A tone with a syllable-like tremolo on each channel; nothing is a real voice.
docker run --rm --user "$(id -u):$(id -g)" -v "$E2E_DIR/recordings/e2e.test/archive:/out" \
    --entrypoint ffmpeg callmonitor:local -loglevel error \
    -f lavfi -i "sine=frequency=220:duration=20" \
    -f lavfi -i "sine=frequency=330:duration=20" \
    -filter_complex "[0]tremolo=f=4:d=0.9[a];[1]tremolo=f=5:d=0.9[b];[a][b]amerge=inputs=2" \
    -ar 8000 /out/call.wav
for name in queue outbound invalid-json rate-limit; do
    cp "$E2E_DIR/recordings/e2e.test/archive/call.wav" \
        "$E2E_DIR/recordings/e2e.test/archive/$name.wav"
done
chmod -R a+rX "$E2E_DIR/recordings"

# As in docs/DEPLOY.md: the private key belongs to the container user and is mode 600.
chmod 600 "$E2E_DIR/ssh/id_ed25519"
docker run --rm --user 0 -v "$E2E_DIR/ssh:/s" --entrypoint chown callmonitor:local \
    10001:10001 /s/id_ed25519

echo "Starting stack $E2E_PROJECT"
"${compose[@]}" up -d --quiet-pull

python3 -I "$ROOT/tests/e2e/scenario.py"
