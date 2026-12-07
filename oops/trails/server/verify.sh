#!/usr/bin/env -S bash -e
source "$(bro-shell-dir)/prelude.sh"

source "$HERE/deployment_config.sh"
load_trails_deployment_config

"$(bro-oops-dir)/monitor_ecs.sh" "$TRAILS_REGION" "$TRAILS_CLUSTER" "$TRAILS_SERVICE"
health="$(curl --fail --silent --show-error "$TRAILS_URL/health")"
log INFO "health: $health"

read_token="$(
  aws ssm get-parameter --region "$TRAILS_REGION" --name /trails/tokens \
    --with-decryption --query 'Parameter.Value' --output text |
    jq -er '.tokens | first(.[] | select(.permissions | index("read"))) | .token'
)"
curl --silent --show-error --fail -H @- -H 'Content-Type: application/json' \
  --data '{"limit":1}' "$TRAILS_URL/v2/list" >/dev/null \
  <<<"Authorization: Bearer $read_token"
log INFO 'v2 list route is ready'
