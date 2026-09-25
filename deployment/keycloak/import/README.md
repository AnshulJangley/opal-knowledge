# Keycloak realm import directory

Drop an exported realm JSON here to have it imported automatically on first
boot of the Keycloak container (`--import-realm` mounts this directory read-only
into `/opt/keycloak/data/import`).

Normal provisioning goes through `../provision.sh` (admin API: realm `opal`,
client `agentic-rag`, roles `agent_user` / `engineering` / `finance`, demo
users) rather than a hand-authored realm export — a JSON written by hand drifts
against the Keycloak import schema, so the trustworthy artifact comes from
*exporting a live realm*:

```sh
# once Keycloak is running:
docker exec agentic-rag-keycloak /opt/keycloak/bin/kc.sh \
  export --dir /opt/keycloak/data/import --realm opal
docker cp agentic-rag-keycloak:/opt/keycloak/data/import/opal-realm.json ./import/
```

Commit that export alongside `provision.sh` so the realm is reproducible
(roadmap item 7).
