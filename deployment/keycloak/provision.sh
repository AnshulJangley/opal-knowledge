#!/usr/bin/env bash
# Provision the opal realm, agentic-rag client, the three roles, and two demo
# users against a live (disposable) Keycloak.
#
#   ./provision.sh
#
# Configurable via env (defaults match deployment/compose.yaml):
#   KC_BASE             http://localhost:8080
#   KC_ADMIN_USER       admin
#   KC_ADMIN_PASSWORD   change-me
#   REALM               opal
#   CLIENT_ID           agentic-rag
#   DEMO_USER_PASSWORD  change-me
#
# Idempotent: existing realms/clients/roles/users are tolerated (409s are
# swallowed), and the client's redirectUris/webOrigins are PUT back so a
# re-run that adds an origin actually takes effect. Intended for the
# air-gapped dev stack only — never point this at a shared/production Keycloak.
#
# Requires: curl, python3 (for JSON extraction; no jq needed).

set -euo pipefail

KC_BASE="${KC_BASE:-http://localhost:8080}"
KC_ADMIN_USER="${KC_ADMIN_USER:-admin}"
KC_ADMIN_PASSWORD="${KC_ADMIN_PASSWORD:-change-me}"
REALM="${REALM:-opal}"
CLIENT_ID="${CLIENT_ID:-agentic-rag}"
DEMO_USER_PASSWORD="${DEMO_USER_PASSWORD:-change-me}"

ROLES=(agent_user engineering finance)
# 3001 is the opal UI's Vite dev server — without it Keycloak refuses the
# sign-in redirect from the UI with an opaque "Invalid parameter" error page.
REDIRECT_URIS='["http://localhost:8058/*","http://localhost:8000/*","http://localhost:3001/*"]'
WEB_ORIGINS='["http://localhost:8058","http://localhost:8000","http://localhost:3001"]'

json() { python3 -c 'import json,sys; print(json.load(sys.stdin).get(sys.argv[1], ""))' "$1"; }

admin_token() {
  curl -sf -X POST "$KC_BASE/realms/master/protocol/openid-connect/token" \
    -d "grant_type=password" \
    -d "client_id=admin-cli" \
    -d "username=$KC_ADMIN_USER" \
    -d "password=$KC_ADMIN_PASSWORD" \
    | json access_token
}

call() { # call METHOD PATH [DATA]  — 409 conflicts are ignored
  local method="$1" path="$2" data="${3:-}"
  if [ -n "$data" ]; then
    curl -sf -X "$method" "$KC_BASE$path" \
      -H "Authorization: Bearer $TOKEN" \
      -H "Content-Type: application/json" \
      -d "$data" || true
  else
    curl -sf -X "$method" "$KC_BASE$path" \
      -H "Authorization: Bearer $TOKEN" || true
  fi
}

role_id() { # role_id <name> -> realm-role id
  curl -sf "$KC_BASE/admin/realms/$REALM/roles/$1" \
    -H "Authorization: Bearer $TOKEN" | json id
}

user_id() { # user_id <username> -> user id ("" if absent)
  curl -sf "$KC_BASE/admin/realms/$REALM/users?username=$1&exact=true" \
    -H "Authorization: Bearer $TOKEN" \
    | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d[0]["id"] if d else "")'
}

client_uuid() { # client_uuid <clientId> -> internal client id ("" if absent)
  curl -sf "$KC_BASE/admin/realms/$REALM/clients?clientId=$1" \
    -H "Authorization: Bearer $TOKEN" \
    | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d[0]["id"] if d else "")'
}

echo "==> admin token"
TOKEN="$(admin_token)"
[ -n "$TOKEN" ] || { echo "failed to obtain admin token (bad KC_BASE/creds?)" >&2; exit 1; }

echo "==> realm $REALM"
call POST "/admin/realms" "{\"realm\":\"$REALM\",\"enabled\":true}"

echo "==> realm roles: ${ROLES[*]}"
for role in "${ROLES[@]}"; do
  call POST "/admin/realms/$REALM/roles" "{\"name\":\"$role\"}"
done

echo "==> client $CLIENT_ID"
call POST "/admin/realms/$REALM/clients" "{
  \"clientId\": \"$CLIENT_ID\",
  \"protocol\": \"openid-connect\",
  \"publicClient\": true,
  \"standardFlowEnabled\": true,
  \"directAccessGrantsEnabled\": true,
  \"redirectUris\": $REDIRECT_URIS,
  \"webOrigins\": $WEB_ORIGINS
}"

# Idempotent convergence. The client POST above 409s on a re-run and call()
# swallows it, which leaves an EXISTING client on its old redirectUris /
# webOrigins. Re-running is exactly when an operator adds an origin (a new
# dev-server port, a new host), so converge the two fields this script owns
# instead of silently keeping the stale list. A PUT needs the whole client
# representation, so read it back and rewrite only those two keys.
echo "==> converge $CLIENT_ID redirect URIs / web origins"
CLIENT_UUID="$(client_uuid "$CLIENT_ID")"
[ -n "$CLIENT_UUID" ] || { echo "client $CLIENT_ID not found (create failed?)" >&2; exit 1; }
CLIENT_REP="$(curl -sf "$KC_BASE/admin/realms/$REALM/clients/$CLIENT_UUID" \
  -H "Authorization: Bearer $TOKEN")"
CONVERGED="$(printf '%s' "$CLIENT_REP" | python3 -c '
import json, sys
rep = json.load(sys.stdin)
rep["redirectUris"] = json.loads(sys.argv[1])
rep["webOrigins"] = json.loads(sys.argv[2])
json.dump(rep, sys.stdout)
' "$REDIRECT_URIS" "$WEB_ORIGINS")"
[ -n "$CONVERGED" ] && call PUT "/admin/realms/$REALM/clients/$CLIENT_UUID" "$CONVERGED"

# Keycloak does not put the client id in the access token's `aud` by default —
# a public client gets `aud: ["account"]` — but agent/auth.py decodes with
# audience=$CLIENT_ID, so without this mapper every authenticated request 401s
# on an audience mismatch. The 409 on re-run is swallowed by call(), as above.
echo "==> audience mapper for $CLIENT_ID"
call POST "/admin/realms/$REALM/clients/$CLIENT_UUID/protocol-mappers/models" "{
  \"name\": \"$CLIENT_ID-audience\",
  \"protocol\": \"openid-connect\",
  \"protocolMapper\": \"oidc-audience-mapper\",
  \"config\": {
    \"included.client.audience\": \"$CLIENT_ID\",
    \"access.token.claim\": \"true\",
    \"id.token.claim\": \"false\"
  }
}"

create_user_with_role() { # create_user_with_role <username> <role>
  local username="$1" role="$2"
  local uid
  uid="$(user_id "$username")"
  if [ -z "$uid" ]; then
    echo "==> user $username (role: $role)"
    call POST "/admin/realms/$REALM/users" "{
      \"username\": \"$username\",
      \"email\": \"$username@corp.test\",
      \"enabled\": true,
      \"emailVerified\": true,
      \"credentials\": [{\"type\":\"password\",\"value\":\"$DEMO_USER_PASSWORD\",\"temporary\":false}]
    }"
    uid="$(user_id "$username")"
  fi
  local rid
  rid="$(role_id "$role")"
  call POST "/admin/realms/$REALM/users/$uid/role-mappings/realm" \
    "[{\"id\":\"$rid\",\"name\":\"$role\"}]"
}

create_user_with_role alice engineering
create_user_with_role bob finance

echo
echo "==> done. Smoke-test:"
echo "    TOKEN=\$(curl -sf -X POST $KC_BASE/realms/$REALM/protocol/openid-connect/token \\"
echo "        -d client_id=$CLIENT_ID -d grant_type=password \\"
echo "        -d username=alice -d password=$DEMO_USER_PASSWORD \\"
echo "        | python3 -c 'import json,sys; print(json.load(sys.stdin)[\"access_token\"])')"
echo "    # then: curl -H \"Authorization: Bearer \$TOKEN\" http://localhost:8058/health"
